"""Client for the ntcapi.iett.istanbul private API.

All service calls go to POST /service with an {"alias": ..., "data": ...}
body, authenticated with a Bearer token obtained via OAuth2 client_credentials.

Token is cached in-process and refreshed automatically when within 60 s of
expiry.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from typing import TYPE_CHECKING, Any

import aiohttp

from app.config import settings
from app.services.normalizers.plate import normalize_plate
from app.utils.http import read_bounded_text
from app.utils.lock import LazyLock

if TYPE_CHECKING:
    from app.models.bus import BusPosition

logger = logging.getLogger(__name__)

_NTC_BASE = "https://ntcapi.iett.istanbul"
_TOKEN_URL = f"{_NTC_BASE}/oauth2/v2/auth"
_SERVICE_URL = f"{_NTC_BASE}/service"

# ── in-process token cache ─────────────────────────────────────────────────
_token: str | None = None
_token_expiry: float = 0.0  # unix timestamp
_token_lock = LazyLock()


def _ntcapi_user_agent() -> str:
    """Resolve User-Agent for ntcapi calls (standardized default with optional override)."""
    custom = (settings.ntcapi_user_agent or "").strip()
    return custom if custom else settings.user_agent(via_proxy=False)


def _normalize_kapino(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    k = raw.strip()
    if not k:
        return ""
    m = re.match(r"^([A-Za-z]{1,2})(\d+)$", k)
    if m:
        return f"{m.group(1).upper()}-{m.group(2)}"
    return k.upper()


async def _ensure_token(session: aiohttp.ClientSession) -> str:
    """Return a valid Bearer token, refreshing if needed."""
    global _token, _token_expiry
    # Fast path: token valid for at least another 60 s
    if _token and time.monotonic() < _token_expiry - 60:
        return _token

    async with _token_lock:
        # Re-check inside the lock (another coroutine may have refreshed)
        if _token and time.monotonic() < _token_expiry - 60:
            return _token

        payload = {
            "client_id": settings.ntcapi_client_id,
            "client_secret": settings.ntcapi_client_secret,
            "grant_type": "client_credentials",
            "scope": settings.ntcapi_scope,
        }
        try:
            async with session.post(
                _TOKEN_URL,
                json=payload,
                headers={"User-Agent": _ntcapi_user_agent()},
                timeout=aiohttp.ClientTimeout(total=8.0, connect=3.0, sock_connect=3.0),
            ) as resp:
                if resp.status != 200:
                    text = await read_bounded_text(resp, max_bytes=64 * 1024)
                    raise NtcApiError(f"Token fetch failed {resp.status}: {text[:200]}")
                from app.utils.http import read_bounded_json

                data = await read_bounded_json(resp, max_bytes=256 * 1024)
                if not isinstance(data, dict):
                    raise NtcApiError(f"Token response is not a JSON object: {type(data).__name__}")
                access_token = data.get("access_token")
                if not isinstance(access_token, str) or not access_token:
                    keys_summary = sorted(str(k) for k in data.keys())[:10]
                    raise NtcApiError(
                        f"Token response missing access_token (keys={keys_summary})"
                    )

                raw_expires_in = data.get("expires_in")
                raw_expire_date = data.get("expire_date")
                expires_in_sec = 3600.0
                if isinstance(raw_expires_in, (int, float)) and not isinstance(
                    raw_expires_in, bool
                ):
                    if 0 < raw_expires_in <= 86400:
                        expires_in_sec = float(raw_expires_in)
                elif isinstance(raw_expires_in, str):
                    try:
                        parsed_exp = float(raw_expires_in.strip())
                        if 0 < parsed_exp <= 86400:
                            expires_in_sec = parsed_exp
                    except ValueError:
                        pass
                elif isinstance(raw_expire_date, (int, float)) and not isinstance(
                    raw_expire_date, bool
                ):
                    candidate = (float(raw_expire_date) / 1000.0) - time.time()
                    if 60 <= candidate <= 86400:
                        expires_in_sec = candidate

                _token = access_token
                _token_expiry = time.monotonic() + expires_in_sec
        except NtcApiError:
            raise
        except Exception as exc:
            raise NtcApiError(f"Token request failed: {exc}") from exc
        logger.debug("ntcapi: new token obtained, expires at monotonic %s", _token_expiry)
        return str(_token)


async def _invalidate_token() -> None:
    """Clear the cached Bearer token so the next request fetches a fresh one."""
    global _token, _token_expiry
    async with _token_lock:
        _token = None
        _token_expiry = 0.0


async def _call_service(
    session: aiohttp.ClientSession,
    alias: str,
    data: dict[str, Any],
    *,
    _retried: bool = False,
) -> Any:
    """POST /service with the given alias and data, returning parsed JSON."""
    token = await _ensure_token(session)
    body = {"alias": alias, "data": data}
    retry_401 = False
    try:
        async with session.post(
            _SERVICE_URL,
            json=body,
            headers={
                "Authorization": f"Bearer {token}",
                "User-Agent": _ntcapi_user_agent(),
            },
            timeout=aiohttp.ClientTimeout(total=8.0, connect=3.0, sock_connect=3.0),
        ) as resp:
            if resp.status == 401 and not _retried:
                retry_401 = True
            elif resp.status != 200:
                text = await read_bounded_text(resp, max_bytes=64 * 1024)
                raise NtcApiError(f"Service call '{alias}' failed {resp.status}: {text[:200]}")
            else:
                from app.utils.http import read_bounded_json

                return await read_bounded_json(resp)
    except NtcApiError:
        raise
    except Exception as exc:
        raise NtcApiError(f"Service call '{alias}' request failed: {exc}") from exc

    if retry_401:
        await _invalidate_token()
        return await _call_service(session, alias, data, _retried=True)


# ── public helpers ─────────────────────────────────────────────────────────


class NtcApiError(Exception):
    """Raised when an ntcapi call fails."""


async def get_stop_arrivals(
    dcode: str,
    session: aiohttp.ClientSession,
) -> list[dict[str, Any]]:
    """Fetch real-time arrivals at stop *dcode* via the ybs alias.

    Returns raw list of dicts with ybs field names (hatkodu, dakika, saat,
    kapino, son_konum, son_hiz, usb, wifi, klima, engelli …).
    Callers should pass each item through ``normalizers.arrivals.from_ntcapi_ybs``.
    """
    payload = {
        "data": {
            "password": settings.ntcapi_ybs_password,
            "username": settings.ntcapi_ybs_username,
        },
        "method": "POST",
        "path": ["real-time-information", "stop-arrivals", dcode],
    }
    raw: Any = await _call_service(session, "ybs", payload)
    if not isinstance(raw, list):
        raise NtcApiError(
            f"ntcapi stop-arrivals returned invalid payload type ({type(raw).__name__}) for {dcode}"
        )

    from app.services.iett_parser import (  # noqa: PLC0415
        has_upstream_error_indicator,
        is_utf8_encodable,
    )

    def _dict_strings_utf8_clean(obj: Any) -> bool:
        stack: list[Any] = [obj]
        while stack:
            cur = stack.pop()
            if isinstance(cur, str):
                if not is_utf8_encodable(cur):
                    return False
            elif isinstance(cur, dict):
                for k, v in cur.items():
                    if isinstance(k, str) and not is_utf8_encodable(k):
                        return False
                    stack.append(v)
            elif isinstance(cur, list):
                stack.extend(cur)
        return True

    def _validate_arrival_scalar(val: Any) -> tuple[bool, str]:
        """Validate one arrival route/time scalar without overflowing on huge integers.

        Returns (is_valid_type_and_bounds, usable_text). Numeric 0 and whitespace-only
        strings are valid-but-empty so at least one usable route or time value is required.
        """
        if val is None:
            return (True, "")
        if isinstance(val, bool):
            return (False, "")
        if isinstance(val, str):
            return (True, val.strip())
        if isinstance(val, int):
            if not (-10_000_000 <= val <= 10_000_000):
                return (False, "")
            return (True, "" if val == 0 else str(val))
        if isinstance(val, float):
            if not math.isfinite(val) or not (-10_000_000 <= val <= 10_000_000):
                return (False, "")
            if val == 0.0:
                return (True, "")
            return (True, str(int(val)) if val.is_integer() else str(val))
        return (False, "")

    valid: list[dict[str, Any]] = []
    saw_corrupt = False
    for item in raw:
        if not isinstance(item, dict):
            saw_corrupt = True
            continue
        if has_upstream_error_indicator(item):
            saw_corrupt = True
            logger.warning("ntcapi: rejecting arrival error object for stop %s", dcode)
            continue
        if not _dict_strings_utf8_clean(item):
            saw_corrupt = True
            logger.warning("ntcapi: rejecting arrival item with invalid UTF-8 for stop %s", dcode)
            continue
        hk_ok, hk_str = _validate_arrival_scalar(item.get("hatkodu"))
        saat_ok, saat_str = _validate_arrival_scalar(item.get("saat"))
        if not hk_ok or not saat_ok:
            saw_corrupt = True
            logger.warning(
                "ntcapi: skipping arrival item for stop %s with malformed route/time scalar "
                "(keys=%d, hatkodu_type=%s, saat_type=%s)",
                dcode,
                len(item),
                type(item.get("hatkodu")).__name__,
                type(item.get("saat")).__name__,
            )
            continue
        if not (hk_str or saat_str):
            saw_corrupt = True
            logger.warning(
                "ntcapi: skipping arrival item for stop %s with no usable route/time (keys=%d)",
                dcode,
                len(item),
            )
            continue
        valid.append(item)
    if raw and not valid and saw_corrupt:
        raise NtcApiError(f"ntcapi stop-arrivals returned only corrupt records for {dcode}")
    return valid


async def get_bus_location(
    kapino: str,
    session: aiohttp.ClientSession,
) -> dict[str, Any] | None:
    """Fetch live position + plate for a single bus by kapino.

    Returns a dict with keys: kapino, plate, lat, lon, speed, ts
    or None if the bus is not found or the upstream payload is invalid/mismatched.
    """
    from app.services.iett_parser import (  # noqa: PLC0415
        has_upstream_error_indicator,
        is_utf8_encodable,
    )

    payload = {"AKYOLBILYENI.K_ARAC.KAPINUMARASI": kapino}
    raw: list[dict] = await _call_service(session, "mainGetBusLocation_basic", payload)
    if not isinstance(raw, list) or not raw:
        return None
    item = raw[0]
    if not isinstance(item, dict) or has_upstream_error_indicator(item):
        return None

    clean_req = re.sub(r"[^A-Z0-9]", "", str(kapino or "").upper())
    raw_kapino = item.get("K_ARAC_KAPINUMARASI")
    # Require a non-empty, UTF-8 valid returned vehicle identity that matches the requested kapino.
    if not isinstance(raw_kapino, str) or not is_utf8_encodable(raw_kapino):
        return None
    clean_ret = re.sub(r"[^A-Z0-9]", "", raw_kapino.upper())
    if not clean_req or not clean_ret or clean_ret != clean_req:
        return None

    raw_plate = item.get("K_ARAC_PLAKA")
    plate: str | None = None
    if raw_plate is not None:
        if isinstance(raw_plate, str) and is_utf8_encodable(raw_plate):
            norm_p = normalize_plate(raw_plate)
            if norm_p and is_utf8_encodable(norm_p):
                plate = norm_p

    raw_ts = item.get("H_OTOBUSKONUM_KAYITZAMANI")
    ts = raw_ts if (isinstance(raw_ts, str) and is_utf8_encodable(raw_ts)) else None

    return {
        "kapino": raw_kapino,
        "plate": plate,
        "lat": item.get("H_OTOBUSKONUM_ENLEM"),
        "lon": item.get("H_OTOBUSKONUM_BOYLAM"),
        "speed": item.get("H_OTOBUSKONUM_HIZ"),
        "ts": ts,
    }


def _parse_bounded_integral(
    raw: Any,
    *,
    min_value: int = -10_000_000,
    max_value: int = 10_000_000,
    default_on_empty: int | None = None,
) -> int | None:
    """Parse an exact integral sequence number within [min_value, max_value].

    Accepts ints, finite integral floats (e.g. 2.0), and ASCII integral strings (e.g. "2", "2.0").
    Rejects booleans, fractional values (e.g. "4.9", -0.5, "100000.9"), non-finite floats, and
    overflowing integers without silently truncating.
    """
    if raw is None:
        return default_on_empty
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if min_value <= raw <= max_value else None
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            return None
        val = int(raw)
        return val if min_value <= val <= max_value else None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return default_on_empty
        if len(s) > 18 or not s.isascii():
            return None
        if re.fullmatch(r"[+-]?\d+", s):
            try:
                val = int(s)
                return val if min_value <= val <= max_value else None
            except ValueError:
                return None
        if re.fullmatch(r"[+-]?\d+\.0+", s):
            try:
                val = int(s.split(".", 1)[0])
                return val if min_value <= val <= max_value else None
            except ValueError:
                return None
        return None
    return None


def _parse_strict_sequence(raw: Any) -> int | None:
    """Parse a bounded finite integral route-stop sequence, rejecting inf/nan/oversized values."""
    return _parse_bounded_integral(raw, default_on_empty=0)


def _parse_valid_stop_coord(raw_lat: Any, raw_lon: Any) -> tuple[float | None, float | None]:
    """Validate optional WGS-84 coordinates, rejecting (0, 0), NaN, inf, and out-of-range values."""
    if raw_lat is None or raw_lon is None:
        return None, None
    if isinstance(raw_lat, bool) or isinstance(raw_lon, bool):
        return None, None
    try:
        lat = float(raw_lat)
        lon = float(raw_lon)
    except (TypeError, ValueError, OverflowError):
        return None, None
    if (
        not math.isfinite(lat)
        or not math.isfinite(lon)
        or not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0)
        or (lat == 0.0 and lon == 0.0)
    ):
        return None, None
    return lat, lon


async def get_route_stops(
    hat_kodu: str,
    direction: str,
    session: aiohttp.ClientSession,
) -> list[dict[str, Any]]:
    """Ordered stop list for a route via mainGetRoute.

    `direction` maps to GUZERGAH_YON: pass the numeric value as a string
    (e.g. "119" for outbound, "120" for return) OR a letter ("G"/"D") which
    we translate to the canonical defaults (119/120 respectively).

    Returns list of dicts with keys:
      route_code, stop_code, stop_name, sequence, lat, lon, district, direction_letter
    """
    from collections import defaultdict  # noqa: PLC0415

    from app.services.iett_parser import (  # noqa: PLC0415
        has_upstream_error_indicator,
        is_utf8_encodable,
    )

    yon_map = {"G": "119", "D": "120"}
    yon = yon_map.get(direction.upper(), direction)
    payload = {
        "HATYONETIM.GUZERGAH.YON": yon,
        "HATYONETIM.HAT.HAT_KODU": hat_kodu,
    }
    raw: Any = await _call_service(session, "mainGetRoute", payload)
    if not isinstance(raw, list):
        raise NtcApiError(
            f"ntcapi mainGetRoute returned invalid payload type ({type(raw).__name__}) for {hat_kodu}"
        )
    if not raw:
        return []

    # Group all stops by their route variant code (e.g. "14M_G_D0", "14M_G_D1991", …).
    variants: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_keys: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        if has_upstream_error_indicator(item):
            raise NtcApiError(f"ntcapi mainGetRoute returned upstream error object for {hat_kodu}")

        raw_dcode = item.get("DURAK_DURAK_KODU")
        if isinstance(raw_dcode, bool) or raw_dcode is None:
            continue
        if isinstance(raw_dcode, int):
            dcode = str(raw_dcode)
        elif isinstance(raw_dcode, str):
            if not is_utf8_encodable(raw_dcode):
                raise NtcApiError(f"ntcapi mainGetRoute returned invalid UTF-8 stop code for {hat_kodu}")
            dcode = raw_dcode.strip()
        else:
            continue
        if not dcode:
            continue

        raw_rc = item.get("GUZERGAH_GUZERGAH_KODU")
        if raw_rc is None or raw_rc == "":
            rc = f"{hat_kodu}_{direction}_D0"
        elif isinstance(raw_rc, str):
            if not is_utf8_encodable(raw_rc):
                raise NtcApiError(f"ntcapi mainGetRoute returned invalid UTF-8 route code for {hat_kodu}")
            rc = raw_rc.strip() or f"{hat_kodu}_{direction}_D0"
        else:
            raise NtcApiError(f"ntcapi mainGetRoute returned invalid route code type for {hat_kodu}")

        raw_name = item.get("DURAK_ADI")
        if raw_name is None:
            stop_name = ""
        elif isinstance(raw_name, str):
            if not is_utf8_encodable(raw_name):
                raise NtcApiError(f"ntcapi mainGetRoute returned invalid UTF-8 stop name for {hat_kodu}")
            stop_name = raw_name
        else:
            raise NtcApiError(f"ntcapi mainGetRoute returned invalid stop name type for {hat_kodu}")

        raw_district = item.get("ILCELER_ILCEADI")
        if raw_district is None:
            district: str | None = None
        elif isinstance(raw_district, str):
            if not is_utf8_encodable(raw_district):
                raise NtcApiError(f"ntcapi mainGetRoute returned invalid UTF-8 district for {hat_kodu}")
            district = raw_district
        else:
            raise NtcApiError(f"ntcapi mainGetRoute returned invalid district type for {hat_kodu}")

        raw_seq = item.get("GUZERGAH_SEGMENT_SIRA")
        seq = _parse_strict_sequence(raw_seq)
        if seq is None:
            raise NtcApiError(
                f"ntcapi mainGetRoute returned invalid stop sequence for {hat_kodu}"
            )

        geoloc = item.get("DURAK_GEOLOC")
        if isinstance(geoloc, dict):
            lat, lon = _parse_valid_stop_coord(geoloc.get("y"), geoloc.get("x"))
        else:
            lat, lon = None, None

        key = f"{rc}:{dcode}:{seq}"
        if key in seen_keys:
            continue
        seen_keys.add(key)
        variants[rc].append(
            {
                "route_code": rc,
                "stop_code": dcode,
                "stop_name": stop_name,
                "sequence": seq,
                "lat": lat,
                "lon": lon,
                "district": district,
                "direction_letter": direction.upper(),
            }
        )

    if not variants:
        raise NtcApiError(
            f"ntcapi mainGetRoute returned nonempty list with no usable stops for {hat_kodu}"
        )

    all_stops = []
    for variant_stops in variants.values():
        sorted_variant = sorted(variant_stops, key=lambda s: s["sequence"])
        all_stops.extend(sorted_variant)
    return all_stops


async def get_route_metadata(
    hat_kodu: str,
    session: aiohttp.ClientSession,
) -> list[dict[str, Any]]:
    """Route variants list via mainGetLine_basic.

    Uses mainGetLine_basic (vs the older mainGetLine) so we also get HAT_ID,
    the numeric internal route identifier required for ybs point-passing calls.
    Returns list of dicts matching RouteMetadata shape.
    """
    payload_g = {
        "HATYONETIM.GUZERGAH.YON": "119",
        "HATYONETIM.HAT.HAT_KODU": hat_kodu,
    }
    payload_d = {
        "HATYONETIM.GUZERGAH.YON": "120",
        "HATYONETIM.HAT.HAT_KODU": hat_kodu,
    }
    raw_g, raw_d = await asyncio.gather(
        _call_service(session, "mainGetLine_basic", payload_g),
        _call_service(session, "mainGetLine_basic", payload_d),
        return_exceptions=True,
    )

    if isinstance(raw_g, Exception) and isinstance(raw_d, Exception):
        logger.error(f"ntcapi: Both route metadata calls failed: G={raw_g}, D={raw_d}")
        raise raw_g

    raw = []
    if isinstance(raw_g, list):
        raw.extend(raw_g)
    elif isinstance(raw_g, Exception):
        logger.warning(f"ntcapi: Outbound route metadata call failed: {raw_g}")

    if isinstance(raw_d, list):
        raw.extend(raw_d)
    elif isinstance(raw_d, Exception):
        logger.warning(f"ntcapi: Inbound route metadata call failed: {raw_d}")

    results = []
    seen: set[str] = set()
    for item in raw:
        code = item.get("GUZERGAH_GUZERGAH_KODU") or ""
        if code in seen:
            continue
        seen.add(code)
        yon = item.get("GUZERGAH_YON", 119)
        direction_letter = "D" if yon == 120 else "G"
        raw_direction = (item.get("GUZERGAH_GUZERGAH_ADI") or "").strip()
        direction_name = re.sub(r"\s+", " ", re.sub(r"\s*-\s*", " - ", raw_direction)).strip()
        results.append(
            {
                "direction_name": direction_name,
                "full_name": " ".join(
                    filter(
                        None,
                        [
                            str(item.get("GUZERGAH_DEPAR_NO") or ""),
                            direction_name,
                            "Gidiş" if direction_letter == "G" else "Dönüş",
                        ],
                    )
                ).strip(),
                "variant_code": code,
                "direction": 0 if direction_letter == "G" else 1,
                "depar_no": item.get("GUZERGAH_DEPAR_NO") or 0,
                "hat_id": item.get("HAT_ID"),
            }
        )
    return results


async def get_route_buses_ybs(
    hat_id: int | str,
    hat_kodu: str,
    session: aiohttp.ClientSession,
) -> list[BusPosition]:
    """Live bus positions for a route via ybs point-passing/{hat_id}.

    Uses the same ybs alias as stop arrivals but with the 'point-passing'
    path and the ntcapi internal HAT_ID (not the public hat_kodu string).
    Returns a list of BusPosition objects.
    """
    from app.models.bus import (
        BusPosition,  # noqa: PLC0415 — avoid circular at module level
    )

    payload = {
        "data": {
            "password": settings.ntcapi_ybs_password,
            "username": settings.ntcapi_ybs_username,
        },
        "method": "POST",
        "path": ["real-time-information", "point-passing", str(hat_id)],
    }
    raw: list[dict] = await _call_service(session, "ybs", payload)
    if not isinstance(raw, list):
        return []
    from app.services.iett_parser import is_valid_bus_position, is_valid_coordinates

    positions: list[BusPosition] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            kapino = _normalize_kapino(item.get("K_ARAC_KAPINUMARASI"))
            coords = is_valid_coordinates(item.get("ENLEM"), item.get("BOYLAM"))
            if not kapino or coords is None:
                continue
            lat, lon = coords
            guzergah_raw = item.get("K_GUZERGAH_GUZERGAHKODU")
            guzergah = guzergah_raw if isinstance(guzergah_raw, str) else ""
            direction_letter: str | None = None
            for p in guzergah.split("_"):
                if p in ("G", "D"):
                    direction_letter = p
                    break
            seq = item.get("H_GOREV_DURAK_GECIS_SIRANO")
            stop_seq = _parse_bounded_integral(
                seq, min_value=0, max_value=100_000, default_on_empty=None
            )
            last_seen_raw = item.get("SISTEMSAATI")
            bus = BusPosition(
                kapino=kapino,
                latitude=lat,
                longitude=lon,
                last_seen=last_seen_raw if isinstance(last_seen_raw, str) else "",
                route_code=hat_kodu or None,
                direction_letter=direction_letter,
                stop_sequence=stop_seq,
            )
            if is_valid_bus_position(bus):
                positions.append(bus)
        except (TypeError, ValueError, OverflowError):
            continue
    return positions


async def get_timetable(
    hat_kodu: str,
    session: aiohttp.ClientSession,
) -> list[dict[str, Any]]:
    """Scheduled departures via akyolbilGetTimeTable.

    Returns raw list — callers parse K_ORER_* fields.
    """
    payload = {"HATYONETIM.GUZERGAH.HAT_KODU": hat_kodu}
    res = await _call_service(session, "akyolbilGetTimeTable", payload)
    return res if isinstance(res, list) else []


async def get_nearby_stops(
    lat: float,
    lon: float,
    radius_km: float,
    session: aiohttp.ClientSession,
) -> list[dict[str, Any]]:
    """Stops within radius_km of (lat, lon) via mainGetBusStopNearby.

    Returns list of dicts with keys: stop_code, stop_name, lat, lon, direction.
    """
    payload = {
        "HATYONETIM.DURAK.GEOLOC": {
            "fromSRID": "7932",
            "lat": str(lat),
            "long": str(lon),
            "r": str(radius_km),
        }
    }
    raw: list[dict] = await _call_service(session, "mainGetBusStopNearby", payload)
    if not isinstance(raw, list):
        return []
    stops = []
    for item in raw:
        geoloc = item.get("DURAK_GEOLOC") or {}
        stops.append(
            {
                "stop_code": str(item.get("DURAK_DURAK_KODU") or ""),
                "stop_name": item.get("DURAK_ADI") or "",
                "lat": geoloc.get("y"),
                "lon": geoloc.get("x"),
                "direction": item.get("DURAK_YON_BILGISI"),
            }
        )
    return stops


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_son_konum(value: Any) -> tuple[float | None, float | None]:
    """Parse 'lon,lat' or 'lon;lat' son_konum field into (lat, lon)."""
    if not value:
        return None, None
    try:
        parts = re.split(r"[;,]", str(value).strip())
        lon = float(parts[0].strip())
        lat = float(parts[1].strip())
        return lat, lon
    except (IndexError, ValueError):
        return None, None


async def get_global_notices(session: aiohttp.ClientSession) -> list[dict[str, Any]]:
    """Fetch global notices from the NTC API using otnGetNotice alias."""
    now_ms = str(math.floor(time.time() * 1000))
    data = {"did090101.notice.endtime": now_ms, "did090101.notice.starttime": now_ms}

    try:
        res = await _call_service(session, "otnGetNotice", data)
        # NTC API usually returns the data array directly for this endpoint
        if isinstance(res, list):
            return res
        elif isinstance(res, dict) and "data" in res:
            items = res.get("data")
            return items if isinstance(items, list) else []
        return []
    except Exception as e:
        logger.warning(f"ntcapi: Failed to fetch global notices: {e}", exc_info=True)
        raise
