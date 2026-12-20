"""ARAC API client for the new arac.iett.gov.tr portal.

Uses ASP.NET session cookies and per-vehicle captcha verification.
Captcha images are solved automatically via ddddocr with manual fallback.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import threading
import uuid
from typing import Any

import aiohttp
from yarl import URL

from app.models.arac import AracMissionItem
from app.models.bus import BusPosition
from app.services.normalizers.plate import normalize_plate
from app.utils.coerce import _as_text, _to_bool, _to_float
from app.utils.http import ResponseTooLargeError, read_bounded_text

logger = logging.getLogger(__name__)

_ARAC_BASE = "https://arac.iett.gov.tr"


def _clip(text: str, limit: int = 500) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "...<truncated>"


def _normalize_kapino(raw: Any) -> str:
    k = str(raw or "").strip()
    m = re.match(r"^([A-Za-z]{1,2})(\d+)$", k)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return k


def _to_int(val: Any) -> int | None:
    if val is None:
        return None
    try:
        if isinstance(val, (int, float)):
            if abs(val) > 1e300:
                return None
            return int(val)
        s = str(val).strip()
        if not s:
            return None
        res = int(float(s))
        if abs(res) > 1e300:
            return None
        return res
    except (ValueError, TypeError, OverflowError):
        return None


def _is_html_text(text: str) -> bool:
    t = text.strip().lower()
    return t.startswith("<!doctype html") or "<html" in t or "<head" in t or "<body" in t


def _extract_error_message(payload: Any) -> str | None:
    if isinstance(payload, dict):
        for k in ("message", "Message", "error", "Error", "detail", "Detail"):
            v = payload.get(k)
            if isinstance(v, str) and v.strip() and not _is_html_text(v):
                return v.strip()
    elif isinstance(payload, str) and payload.strip() and not _is_html_text(payload):
        return payload.strip()[:200]
    return None


def _direction_letter_from_route_code(route_code: str | None) -> str | None:
    if not route_code:
        return None
    parts = route_code.split("_")
    if len(parts) >= 2 and parts[1].upper() in ("G", "D"):
        return parts[1].upper()
    return None


_BASE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Content-Type": "application/json",
    "Origin": "https://arac.iett.gov.tr",
    "Referer": "https://arac.iett.gov.tr/",
}


class AracApiError(Exception):
    """Raised when an ARAC API call fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        payload: Any | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


# ── OCR singleton ───────────────────────────────────────────────────────────

_ocr_instance = None
_ocr_lock = threading.Lock()


def _get_ocr():
    """Lazy-load ddddocr. Model is loaded once and reused."""
    global _ocr_instance
    if _ocr_instance is None:
        with _ocr_lock:
            if _ocr_instance is None:
                import ddddocr

                _ocr_instance = ddddocr.DdddOcr(show_ad=False)
    return _ocr_instance


def solve_captcha_image(image_base64: str) -> str | None:
    """Attempt to OCR a base64-encoded captcha image.

    Returns the recognized text, or None if OCR fails.
    """
    try:
        if "," in image_base64:
            image_base64 = image_base64.split(",", 1)[1]
        img_bytes = base64.b64decode(image_base64)
        res = _get_ocr().classification(img_bytes)
        return str(res) if res else None
    except Exception:  # noqa: BLE001
        logger.warning("ddddocr captcha solve failed", exc_info=True)
        return None


# ── Client ──────────────────────────────────────────────────────────────────


class AracClient:
    """Client for the new arac.iett.gov.tr API."""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def _post_json(self, path: str, body: dict | None = None) -> Any:
        """POST to arac.iett.gov.tr and return parsed JSON."""
        url = f"{_ARAC_BASE}{path}"
        kwargs: dict[str, Any] = {
            "headers": dict(_BASE_HEADERS),
            "timeout": aiohttp.ClientTimeout(total=30),
        }
        if body is not None:
            kwargs["json"] = body
        else:
            kwargs["data"] = ""

        try:
            async with self._session.post(url, **kwargs) as resp:
                try:
                    text = await read_bounded_text(
                        resp,
                        errors="replace" if resp.status >= 400 else "strict",
                    )
                except ResponseTooLargeError as exc:
                    raise AracApiError(
                        f"ARAC {path} response exceeded size limit",
                        status_code=502,
                    ) from exc
                except (UnicodeDecodeError, LookupError) as exc:
                    raise AracApiError(
                        f"ARAC {path} returned invalid/unsupported wire encoding",
                        status_code=502,
                    ) from exc
                if resp.status >= 400:
                    raise AracApiError(
                        f"ARAC {path} failed with status {resp.status}",
                        status_code=resp.status,
                        payload=text[:500],
                    )
                ctype = resp.headers.get("content-type", "")
                if "application/json" not in ctype:
                    import html as html_lib
                    import re as re_lib

                    stripped = re_lib.sub(r"<[^>]+>", " ", text).strip()
                    stripped = html_lib.unescape(stripped)
                    stripped = re_lib.sub(r"\s+", " ", stripped)
                    raise AracApiError(
                        f"ARAC {path} returned non-JSON (status {resp.status})",
                        status_code=503,
                        payload=stripped or f"HTTP {resp.status}",
                    )
                try:
                    return await asyncio.to_thread(json.loads, text)
                except (json.JSONDecodeError, ValueError, RecursionError) as exc:
                    raise AracApiError(
                        f"ARAC {path} returned malformed JSON",
                        status_code=502,
                    ) from exc
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise AracApiError(
                f"ARAC {path} request failed: {exc}",
                status_code=503,
            ) from exc

    async def get_vehicle_hash(self, kapino: str) -> str:
        """Fetch the dynamic encrypted hash for a door number or plate.

        Uses smart numeric extraction to query /Home/GetAllVehicleSelectList in a single call,
        then accurately matches the clean alphanumeric identifier (supporting both dashed
        and non-dashed registrations like M-2001 vs M2001, as well as license plates).
        This hash changes on every request. Do NOT cache it.
        """
        import re

        from app.services import vehicle_cache

        clean_target = re.sub(r"[^A-Z0-9]", "", kapino.upper())
        if not clean_target:
            raise AracApiError(f"Invalid kapino/plate: {kapino}", status_code=400)

        from app.deps import run_tracked_vehicle_read  # noqa: PLC0415

        async def _query_and_match(query_str: str) -> tuple[str | None, bool]:
            from app.deps import (  # noqa: PLC0415
                find_bus_in_fleet_async,
                get_historical_plate_revision,
                get_plate_mapping_revision,
                has_any_plate_owner,
                is_plate_owner_valid_for_lookup,
                persist_arac_vehicles_batch,
            )

            pre_plate_rev = get_plate_mapping_revision()
            pre_hist_rev = get_historical_plate_revision()

            payload = await self._post_json(
                "/Home/GetAllVehicleSelectList",
                {
                    "page": 1,
                    "pageSize": 50,
                    "search": query_str,
                },
            )
            if not isinstance(payload, dict) or payload.get("isSuccess") is not True:
                msg = f"GetAllVehicleSelectList failed for {query_str}"
                status_code = 502
                if isinstance(payload, dict):
                    raw_msg = payload.get("message")
                    if isinstance(raw_msg, str) and raw_msg.strip():
                        msg = raw_msg
                    if "çok fazla" in msg.lower():
                        status_code = 429
                raise AracApiError(msg, status_code=status_code, payload=payload)

            items = payload.get("data")
            if not isinstance(items, list):
                raise AracApiError(
                    f"GetAllVehicleSelectList returned invalid data for {query_str}",
                    status_code=502,
                    payload=payload,
                )

            # Populate / update persistent cache via coordinated ordered persister,
            # rejecting stale plate claims observed before intervening ownership changes
            # and returning shared pre-batch ambiguity/conflict decisions.
            batch_resolution = await persist_arac_vehicles_batch(
                items,
                expected_plate_rev=pre_plate_rev,
                expected_hist_rev=pre_hist_rev,
            )

            def _item_str(rec: dict[str, Any], key: str) -> str:
                raw = rec.get(key)
                return raw.strip() if isinstance(raw, str) else ""

            # 1. First priority: exact direct doorNumber match
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_door = re.sub(r"[^A-Z0-9]", "", _item_str(item, "doorNumber").upper())
                item_val = _item_str(item, "value")
                if item_door == clean_target and item_val:
                    return item_val, True

            # Pre-batch ambiguity rejection: if multiple distinct eligible doors claimed
            # clean_target in this ARAC batch (regardless of warm historical RAM mappings or
            # missing hashes on competing rows), reject the reverse plate lookup immediately.
            if clean_target in batch_resolution.ambiguous_plates:
                return None, len(items) > 0

            # 2. Second priority: exact direct plate match with doorNumber validated against
            # both current door-to-plate and plate-to-door ownership after persistence.
            # Track all distinct eligible claimant doors BEFORE filtering by hash availability so
            # a competing eligible door with a missing hash still triggers ambiguity rejection.
            eligible_plate_claimants: set[str] = set()
            eligible_plate_matches: dict[str, str] = {}
            ambiguous_same_door = False
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_plate = re.sub(r"[^A-Z0-9]", "", _item_str(item, "plate").upper())
                item_door = re.sub(r"[^A-Z0-9]", "", _item_str(item, "doorNumber").upper())
                item_val = _item_str(item, "value")
                if item_door and item_plate == clean_target:
                    if item_door in batch_resolution.self_conflicting_doors:
                        continue
                    if not is_plate_owner_valid_for_lookup(clean_target, item_door):
                        continue
                    eligible_plate_claimants.add(item_door)
                    if item_val:
                        prev_val = eligible_plate_matches.get(item_door)
                        if prev_val is not None and prev_val != item_val:
                            ambiguous_same_door = True
                        else:
                            eligible_plate_matches[item_door] = item_val

            ambiguous_plate_candidates = (
                ambiguous_same_door
                or len(eligible_plate_claimants) > 1
                or len(eligible_plate_matches) > 1
            )
            if not ambiguous_plate_candidates and len(eligible_plate_matches) == 1:
                return next(iter(eligible_plate_matches.values())), True

            # 3. Third priority: post-persistence revalidated alias fallback (live RAM first, then SQLite)
            # Never override an ambiguous multi-door live ARAC response with stale historical SQLite.
            revalidated_target_door: str | None = None
            if not ambiguous_plate_candidates:
                _, live_kapino = await find_bus_in_fleet_async(clean_target)
                if isinstance(live_kapino, str) and live_kapino:
                    revalidated_target_door = re.sub(r"[^A-Z0-9]", "", live_kapino.upper()) or None
                if not revalidated_target_door:
                    fresh_veh = await run_tracked_vehicle_read(
                        vehicle_cache.get_vehicle, clean_target
                    )
                    if fresh_veh:
                        ck = fresh_veh.get("clean_kapino")
                        if isinstance(ck, str) and ck:
                            # Apply bidirectional door-to-plate and plate-to-door validation to
                            # SQLite-derived plate aliases before selecting their hashes.
                            if ck == clean_target or is_plate_owner_valid_for_lookup(
                                clean_target, ck
                            ):
                                revalidated_target_door = ck

            if revalidated_target_door:
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    item_door = re.sub(r"[^A-Z0-9]", "", _item_str(item, "doorNumber").upper())
                    item_val = _item_str(item, "value")
                    if item_door == revalidated_target_door and item_val:
                        return item_val, True

            # 4. Last resort: plate-only item without doorNumber ONLY when no valid owner or
            # ambiguous multi-door candidates exist
            if (
                not ambiguous_plate_candidates
                and not revalidated_target_door
                and not has_any_plate_owner(clean_target)
            ):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    item_plate = re.sub(r"[^A-Z0-9]", "", _item_str(item, "plate").upper())
                    item_door = re.sub(r"[^A-Z0-9]", "", _item_str(item, "doorNumber").upper())
                    item_val = _item_str(item, "value")
                    if not item_door and item_plate == clean_target and item_val:
                        return item_val, True

            return None, len(items) > 0

        # Determine query term:
        # License plates (e.g. "34 TP 2001", "34TP2001", "41 BR 123") must query with the plate, never just province digits
        is_plate_pattern = bool(
            re.match(r"^\d{2}[A-Z]{1,3}\d{2,5}$", clean_target)
            or (re.match(r"^\d{2}[A-Z]", clean_target) and any(c.isalpha() for c in clean_target))
        )

        if is_plate_pattern:
            search_term = kapino.strip()
        else:
            # For door codes (e.g. "M-2001", "C1753"), extract numeric digits
            num_match = re.search(r"\d+", clean_target)
            if num_match and len(num_match.group(0)) >= 2:
                search_term = num_match.group(0)
            else:
                search_term = kapino.strip()

        # Primary single query
        val, had_results = await _query_and_match(search_term)
        if val:
            return val

        # Fallback query only if search_term was transformed, returned results from IETT, but none matched clean_target
        if had_results and search_term != kapino.strip():
            fallback_val, _ = await _query_and_match(kapino.strip())
            if fallback_val:
                return fallback_val

        raise AracApiError(
            f"Vehicle hash not found for {kapino}",
            status_code=404,
        )

    async def get_captcha(self) -> dict[str, str]:
        """Fetch a captcha image. Returns captchaId and base64 image.

        The session cookies (.AspNetCore.Session etc.) are stored in
        self._session.cookie_jar automatically by aiohttp.
        """
        payload = await self._post_json("/Home/Captcha")
        if not isinstance(payload, dict) or payload.get("isSuccess") is not True:
            raise AracApiError("Captcha fetch failed", payload=payload)

        captcha_image = payload.get("captchaImage", "")
        if not captcha_image:
            raise AracApiError("Captcha response missing captchaImage")

        # Generate a captchaId from the session cookie
        cookies = self._session.cookie_jar.filter_cookies(URL(_ARAC_BASE))
        captcha_session_key = ""
        for key, cookie in cookies.items():
            if key == "Captcha_Session_Key":
                captcha_session_key = cookie.value
                break

        captcha_id = captcha_session_key or uuid.uuid4().hex

        return {
            "captchaId": captcha_id,
            "captchaImage": captcha_image,
        }

    async def submit_captcha(self, vehicle_hash: str, captcha_text: str) -> bool:
        """Submit captcha answer with the vehicle hash to /Home/Control.

        Returns True if verification succeeded.
        """
        payload = await self._post_json(
            "/Home/Control",
            {
                "DoorNumber": vehicle_hash,
                "CaptchaText": captcha_text,
            },
        )
        if isinstance(payload, dict) and payload.get("isSuccess") is True:
            return True
        return False

    async def get_detail(self, vehicle_hash: str) -> dict:
        """Fetch vehicle details + missions via /Home/GetDetail.

        Must be called after a successful submit_captcha with the same
        session cookies. Requires a FRESH vehicle_hash (call
        get_vehicle_hash again — hashes are single-use/dynamic).
        """
        payload = await self._post_json(
            "/Home/GetDetail",
            {
                "DoorNumber": vehicle_hash,
            },
        )
        if not isinstance(payload, dict) or payload.get("isSuccess") is not True:
            msg = "GetDetail failed"
            if isinstance(payload, dict):
                msg = payload.get("message", msg)
            raise AracApiError(msg, status_code=401, payload=payload)
        return payload

    @staticmethod
    def normalize_bus_position(data_vehicle: dict) -> BusPosition:
        """Convert dataVehicle from GetDetail into a BusPosition."""
        kapino = _normalize_kapino(data_vehicle.get("vehicleDoorCode")) or "?"
        lat = _to_float(data_vehicle.get("latitude")) or 0.0
        lon = _to_float(data_vehicle.get("longitude")) or 0.0

        date_part = _as_text(data_vehicle.get("lastLocationDate")) or ""
        time_part = _as_text(data_vehicle.get("lastLocationTime")) or ""
        last_seen = f"{date_part} {time_part}".strip() or "unknown"

        return BusPosition(
            kapino=kapino,
            plate=normalize_plate(_as_text(data_vehicle.get("numberPlate"))),
            latitude=lat,
            longitude=lon,
            speed=None,
            operator=_as_text(data_vehicle.get("operatorType")),
            last_seen=last_seen,
            route_code=None,  # Handled in get_arac_bus_detail
            operator_name=_as_text(data_vehicle.get("operatorType")),
            accessible=_to_bool(data_vehicle.get("accessibility")),
            full_capacity=_to_int(data_vehicle.get("fullCapacity")),
            has_bicycle_rack=_to_bool(data_vehicle.get("hasBicycleRack")),
            has_usb=_to_bool(data_vehicle.get("hasUsbCharger")),
            has_wifi=_to_bool(data_vehicle.get("hasWifi")),
            is_air_conditioned=_to_bool(data_vehicle.get("isAirConditioned")),
            seating_capacity=None,
            garage_code=None,
            garage_name=None,
            vehicle_software_version=None,
        )

    @staticmethod
    def normalize_missions(data_task: list) -> list[AracMissionItem]:
        """Convert dataTask array from GetDetail into AracMissionItem list."""
        missions: list[AracMissionItem] = []
        for item in data_task:
            if not isinstance(item, dict):
                continue
            missions.append(
                AracMissionItem(
                    line_code=_as_text(item.get("lineCode")),
                    first_stop=_as_text(item.get("firstStop")),
                    departure_time=_as_text(item.get("orer")),
                    state=_as_text(item.get("state")),
                )
            )
        return missions
