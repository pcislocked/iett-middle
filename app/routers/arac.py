"""ARAC router — /v1/arac (user-session-backed endpoints)."""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from http.cookies import CookieError
from typing import Any, cast

import aiohttp
from cachetools import TTLCache
from fastapi import APIRouter, Header, HTTPException, Path, Query, Request

from app.deps import limiter
from app.models.arac import (
    AracCaptchaResponse,
    AracMissionsResponse,
    AracMissionSummary,
    AracSessionCreateRequest,
    AracSessionCreateResponse,
)
from app.models.bus import BusPosition
from app.services.arac_client import AracApiError, AracClient, solve_captcha_image
from app.services.cache import cache_get, cache_get_or_fetch

logger = logging.getLogger(__name__)

router = APIRouter()

# Shared navigable door identifier grammar enforced by both detail routes and suggestions.
_VALID_DOOR_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,39}$"
_VALID_DOOR_ID_RE = re.compile(_VALID_DOOR_ID_PATTERN)

# Store cookies for captcha flows (max 1000 items, TTL 10 minutes)
_captcha_cookies = TTLCache[str, dict[str, str]](maxsize=1000, ttl=600)


def _status_from_arac_error(exc: AracApiError, fallback: int = 503) -> int:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and 400 <= status <= 599:
        if status in (500, 502):
            return 503
        return status
    return fallback


def _as_bool(val: Any) -> bool | None:
    from app.utils.coerce import _to_bool

    return _to_bool(val)


def _as_int(val: Any) -> int | None:
    from app.services.arac_client import _to_int

    return _to_int(val)


def _as_str(val: Any) -> str | None:
    from app.utils.coerce import _as_text

    return _as_text(val)


def _ms_to_iso(val: Any) -> str | None:
    if val is None:
        return None
    from datetime import datetime, timezone

    try:
        fval = float(val)
        if fval < 0 or fval > 1e15:
            return None
        ts = fval / 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError):
        return None


_COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _parse_cookies_json(raw: str) -> dict[str, str]:
    """Parse X-Arac-Session-Key JSON into a validated flat cookie dict."""
    import json

    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict) or not all(
            isinstance(k, str) and isinstance(v, str) and _COOKIE_NAME_RE.match(k)
            for k, v in parsed.items()
        ):
            raise ValueError("Cookies must be a flat string-to-string dictionary")
        return parsed
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, detail="X-Arac-Session-Key is not valid JSON.") from exc


def _extract_vehicle_and_task(detail: Any) -> tuple[dict[str, Any], list[Any]]:
    """Safely extract dataVehicle dict and dataTask list from an ARAC detail payload."""
    if not isinstance(detail, dict):
        return {}, []
    raw_vehicle = detail.get("dataVehicle")
    raw_task = detail.get("dataTask")
    data_vehicle = raw_vehicle if isinstance(raw_vehicle, dict) else {}
    data_task = raw_task if isinstance(raw_task, list) else []
    return data_vehicle, data_task


def _require_arac_session_headers(
    request: Request | None = None,
    *,
    x_arac_session_id: str | None = None,
    x_arac_session_key: str | None = None,
    x_session_id: str | None = None,
    x_session_key: str | None = None,
) -> dict[str, str] | tuple[str, str]:
    if request is not None:
        session_key_raw = request.headers.get("X-Arac-Session-Key") or request.headers.get(
            "X-Session-Key"
        )
        if not session_key_raw:
            raise HTTPException(
                401,
                detail="Missing X-Arac-Session-Key header. Detail: X-Arac-Session-Id X-Arac-Session-Key X-Session-Id X-Session-Key",
            )
        return _parse_cookies_json(session_key_raw)

    sid = x_arac_session_id or x_session_id
    skey = x_arac_session_key or x_session_key
    if not sid or not skey:
        raise HTTPException(
            401, detail="Missing X-Arac-Session-Id X-Arac-Session-Key X-Session-Id X-Session-Key"
        )
    return (sid, skey)


@asynccontextmanager
async def _isolated_arac_session(cookies: dict[str, str] | None = None):
    """Yield an aiohttp.ClientSession with an isolated CookieJar.

    Reuses the global session's TCPConnector (with connector_owner=False) when
    available so TCP connections and DNS resolvers are pooled without leaking
    ASP.NET session cookies across concurrent requests. Falls back to an owned
    connector in unit tests where the lifespan session is not initialized.
    """
    shared_connector: aiohttp.BaseConnector | None = None
    try:
        from app.deps import get_session

        shared = get_session()
        if (
            shared is not None
            and not shared.closed
            and shared.connector is not None
            and not shared.connector.closed
        ):
            shared_connector = shared.connector
    except Exception:
        shared_connector = None

    if shared_connector is not None:
        async with aiohttp.ClientSession(
            connector=shared_connector,
            connector_owner=False,
            cookies=cookies,
            cookie_jar=aiohttp.CookieJar(),
        ) as temp_session:
            yield temp_session
    else:
        connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
        async with aiohttp.ClientSession(
            connector=connector,
            connector_owner=True,
            cookies=cookies,
            cookie_jar=aiohttp.CookieJar(),
        ) as temp_session:
            yield temp_session


def _get_shared_or_temp_session() -> tuple[aiohttp.ClientSession, bool]:
    """Return shared session for stateless calls (e.g. /suggest), or a temp session in tests."""
    try:
        from app.deps import get_session

        return get_session(), False
    except Exception:
        connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
        return aiohttp.ClientSession(connector=connector), True


@router.get("/session/captcha", response_model=AracCaptchaResponse)
@router.post("/session/captcha", response_model=AracCaptchaResponse)
@limiter.limit("30/minute")
async def get_arac_captcha(request: Request) -> AracCaptchaResponse:
    """Fetch a captcha challenge image.

    Returns captchaId, base64 image, and an OCR-suggested answer.
    The client should first try the suggestedAnswer automatically.
    If it fails, show the image to the user for manual entry.
    """
    async with _isolated_arac_session() as temp_session:
        client = AracClient(temp_session)
        try:
            captcha_data = await client.get_captcha()
        except AracApiError as exc:
            logger.warning("get_arac_captcha failed: %s", exc)
            status = _status_from_arac_error(exc, 503)
            detail_msg = (
                exc.payload
                if exc.payload and isinstance(exc.payload, str) and not exc.payload.startswith("<")
                else str(exc)
            )
            raise HTTPException(status, detail=detail_msg) from exc

        captcha_id = captcha_data["captchaId"]
        captcha_image = captcha_data["captchaImage"]

        # Save cookies for later use in /session/create
        cookies_dict = {c.key: c.value for c in temp_session.cookie_jar}
        _captcha_cookies[captcha_id] = cookies_dict

    # Try OCR asynchronously in thread pool to prevent blocking asyncio loop
    suggested = await asyncio.to_thread(solve_captcha_image, captcha_image)

    return AracCaptchaResponse(
        captchaId=captcha_id,
        captchaImageBase64=captcha_image,
        suggestedAnswer=suggested,
    )


@router.post("/session/create", response_model=AracSessionCreateResponse)
@limiter.limit("30/minute")
async def create_arac_session(
    request: Request,
    payload: AracSessionCreateRequest,
) -> AracSessionCreateResponse:
    """Create an ARAC session by solving a captcha for a specific vehicle.

    Takes captchaId, captchaAnswer, and kapino.
    Backend fetches a fresh vehicle hash, submits the captcha, and if
    successful returns cookies as sessionKey for subsequent requests.
    """
    cookies_dict = _captcha_cookies.get(payload.captchaId)
    if cookies_dict is None:
        raise HTTPException(
            status_code=400,
            detail="Captcha session not found or expired. Please request a new captcha.",
        )

    async with _isolated_arac_session(cookies=cookies_dict) as temp_session:
        client = AracClient(temp_session)
        result_cookies: dict[str, str] = {}
        try:
            # Fetch fresh vehicle hash (dynamic, changes every time)
            vehicle_hash = await client.get_vehicle_hash(payload.kapino)

            # Submit captcha answer
            success = await client.submit_captcha(vehicle_hash, payload.captchaAnswer)
            if not success:
                raise AracApiError(
                    "Captcha doğrulanamadı. Kod yanlış olabilir.",
                    status_code=401,
                )

            # Export session cookies as sessionKey for the client
            result_cookies = {c.key: c.value for c in temp_session.cookie_jar}

        except AracApiError as exc:
            logger.warning("create_arac_session failed: %s", exc)
            status = _status_from_arac_error(exc, 503)
            detail_msg = (
                exc.payload
                if exc.payload and isinstance(exc.payload, str) and not exc.payload.startswith("<")
                else str(exc)
            )
            raise HTTPException(status, detail=detail_msg) from exc
        finally:
            _captcha_cookies.pop(payload.captchaId, None)

    import json

    return AracSessionCreateResponse(
        sessionId=payload.kapino,  # kapino as session identifier
        sessionKey=json.dumps(result_cookies),  # cookies as JSON string
    )


@router.get("/suggest")
@limiter.limit("30/minute")
async def suggest_arac_bus(
    request: Request,
    q: str = Query(..., min_length=2, max_length=30),
) -> list[dict[str, str]]:
    """Suggest vehicles by Kapı No or Plaka via ARAC API with persistent cache fallback."""
    from app.deps import (  # noqa: PLC0415
        AracBatchResolution,
        get_historical_plate_revision,
        get_in_memory_kapino_by_plate,
        get_in_memory_plate_by_kapino,
        get_plate_mapping_revision,
        is_plate_owner_valid_for_lookup,
        record_arac_vehicles_batch,
        run_tracked_vehicle_read,
    )
    from app.services import vehicle_cache  # noqa: PLC0415
    from app.services.iett_parser import is_utf8_encodable  # noqa: PLC0415

    clean_q = re.sub(r"[^A-Z0-9]", "", q.upper())

    def _is_navigable_door(val: str) -> bool:
        return bool(val and is_utf8_encodable(val) and _VALID_DOOR_ID_RE.fullmatch(val))

    def _validate_suggestion_sync(
        door_val: str,
        plate_val: str,
        source: str,
        *,
        resolution: AracBatchResolution | None = None,
        batched_plate_owners: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, str] | None:
        door_val = door_val.strip()
        plate_val = plate_val.strip()
        clean_plate = re.sub(r"[^A-Z0-9]", "", plate_val.upper())

        if door_val and not _is_navigable_door(door_val):
            return None

        clean_door = re.sub(r"[^A-Z0-9]", "", door_val.upper()) if door_val else ""

        # Resolve plate-only upstream rows against current RAM ownership or batched SQLite lookup
        if not clean_door:
            if not clean_plate:
                return None
            if resolution is not None and clean_plate in resolution.ambiguous_plates:
                return None
            ram_kap = get_in_memory_kapino_by_plate(clean_plate)
            if ram_kap and _is_navigable_door(ram_kap):
                cand_ck = re.sub(r"[^A-Z0-9]", "", ram_kap.upper())
                if cand_ck and is_plate_owner_valid_for_lookup(clean_plate, cand_ck):
                    door_val = ram_kap
                    clean_door = cand_ck
            if not clean_door and batched_plate_owners:
                veh = batched_plate_owners.get(clean_plate)
                if veh:
                    cand_door = (_as_str(veh.get("door_number")) or "").strip()
                    cand_ck = re.sub(r"[^A-Z0-9]", "", cand_door.upper())
                    if (
                        _is_navigable_door(cand_door)
                        and cand_ck
                        and is_plate_owner_valid_for_lookup(clean_plate, cand_ck)
                    ):
                        door_val = cand_door
                        clean_door = cand_ck
            if not clean_door:
                return None

        # Reject/strip batch-level ambiguous plates and self-conflicting doors deterministically
        # (independent of upstream response order).
        plate_rejected_by_batch = False
        if resolution is not None:
            if clean_plate and clean_plate in resolution.ambiguous_plates:
                plate_rejected_by_batch = True
            if clean_door in resolution.self_conflicting_doors:
                plate_rejected_by_batch = True

        if plate_rejected_by_batch or (
            clean_plate and not is_plate_owner_valid_for_lookup(clean_plate, clean_door)
        ):
            cur_ram = get_in_memory_plate_by_kapino(clean_door)
            cur_ram_cp = (
                re.sub(r"[^A-Z0-9]", "", cur_ram.upper())
                if isinstance(cur_ram, str) and cur_ram.strip()
                else ""
            )
            if not (
                cur_ram
                and cur_ram_cp
                and (resolution is None or cur_ram_cp not in resolution.ambiguous_plates)
                and is_plate_owner_valid_for_lookup(cur_ram_cp, clean_door)
            ):
                cur_ram = None
                cur_ram_cp = ""
            # Drop suggestions that only matched an invalid, ambiguous, or contradictory plate;
            # retain direct door matches with their current authoritative plate or blank plate.
            if (
                clean_q
                and clean_q not in clean_door
                and (not cur_ram_cp or clean_q not in cur_ram_cp)
            ):
                return None
            plate_val = cur_ram or ""

        return {
            "doorNumber": door_val,
            "plate": plate_val,
            "source": source,
        }

    session, must_close = _get_shared_or_temp_session()
    try:
        client = AracClient(session)
        try:
            pre_plate_rev = get_plate_mapping_revision()
            pre_hist_rev = get_historical_plate_revision()
            payload = await client._post_json(
                "/Home/GetAllVehicleSelectList",
                {
                    "page": 1,
                    "pageSize": 20,
                    "search": q,
                },
            )
            if (
                isinstance(payload, dict)
                and payload.get("isSuccess") is True
                and isinstance(payload.get("data"), list)
            ):
                items = payload["data"]

                def _clean_suggest_scalar(val: Any) -> tuple[bool, str]:
                    if val is None:
                        return (True, "")
                    if isinstance(val, bool):
                        return (False, "")
                    if isinstance(val, str):
                        return (is_utf8_encodable(val), val.strip())
                    if isinstance(val, int):
                        return (-10_000_000 <= val <= 10_000_000, str(val))
                    return (False, "")

                valid_items_for_cache: list[dict[str, Any]] = []
                raw_suggestions: list[tuple[str, str]] = []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    door_ok, door_val = _clean_suggest_scalar(item.get("doorNumber"))
                    plate_ok, plate_val = _clean_suggest_scalar(item.get("plate"))
                    if not door_ok or not plate_ok:
                        continue
                    # Enforce shared navigable door grammar on non-empty door identifiers
                    if door_val and not _is_navigable_door(door_val):
                        continue
                    has_door_id = bool(door_val and re.sub(r"[^A-Z0-9]", "", door_val.upper()))
                    has_plate_id = bool(re.sub(r"[^A-Z0-9]", "", plate_val.upper()))
                    if not (has_door_id or has_plate_id):
                        continue
                    norm_door = door_val if has_door_id else ""
                    norm_plate = plate_val if has_plate_id else ""
                    if norm_door:
                        valid_items_for_cache.append(
                            {
                                "doorNumber": norm_door,
                                "plate": norm_plate or None,
                                "value": item.get("value"),
                            }
                        )
                    raw_suggestions.append((norm_door, norm_plate))

                resolution: AracBatchResolution | None = None
                if valid_items_for_cache:
                    resolution = record_arac_vehicles_batch(
                        valid_items_for_cache,
                        expected_plate_rev=pre_plate_rev,
                        expected_hist_rev=pre_hist_rev,
                    )
                if not items:
                    return []

                # Resolve all plate-only upstream rows with AT MOST ONE batched SQLite lookup
                # (isolating recoverable SQLite read errors so valid upstream items still succeed).
                missing_plates: list[str] = []
                for norm_door, norm_plate in raw_suggestions:
                    if not norm_door and norm_plate:
                        cp = re.sub(r"[^A-Z0-9]", "", norm_plate.upper())
                        if (
                            cp
                            and (resolution is None or cp not in resolution.ambiguous_plates)
                            and get_in_memory_kapino_by_plate(cp) is None
                        ):
                            missing_plates.append(cp)

                batched_plate_owners: dict[str, dict[str, Any]] = {}
                if missing_plates:
                    try:
                        batched_plate_owners = await run_tracked_vehicle_read(
                            vehicle_cache.get_vehicles_by_clean_plates,
                            missing_plates,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Batched SQLite plate lookup failed during /v1/arac/suggest: %s",
                            exc,
                        )
                        batched_plate_owners = {}

                # Final purely synchronous ownership validation & deduplication AFTER all awaits
                # so no intervening fleet update can slip stale ownership into the response.
                validated_upstream: list[dict[str, str]] = []
                seen_doors: set[str] = set()
                for norm_door, norm_plate in raw_suggestions:
                    entry = _validate_suggestion_sync(
                        norm_door,
                        norm_plate,
                        "arac",
                        resolution=resolution,
                        batched_plate_owners=batched_plate_owners,
                    )
                    if entry is not None:
                        dk = re.sub(r"[^A-Z0-9]", "", entry["doorNumber"].upper())
                        if dk and dk not in seen_doors:
                            seen_doors.add(dk)
                            validated_upstream.append(entry)
                if validated_upstream:
                    return validated_upstream
        except AracApiError:
            pass
    finally:
        if must_close:
            await session.close()

    # Fallback to validated local persistent cache when upstream fails or every record in a
    # nonempty upstream response was rejected (malformed, stale, or unnavigable).
    try:
        cached_hits = await run_tracked_vehicle_read(vehicle_cache.search_vehicles, q, 20)
    except Exception as exc:  # noqa: BLE001
        logger.warning("SQLite fallback search failed during /v1/arac/suggest: %s", exc)
        return []
    safe_cached: list[dict[str, str]] = []
    seen_cached: set[str] = set()
    for c in cached_hits:
        door_val = _as_str(c.get("door_number")) or ""
        plate_val = _as_str(c.get("plate")) or ""
        if not is_utf8_encodable(door_val) or not is_utf8_encodable(plate_val):
            continue
        entry = _validate_suggestion_sync(door_val, plate_val, "cache")
        if entry is not None:
            dk = re.sub(r"[^A-Z0-9]", "", entry["doorNumber"].upper())
            if dk and dk not in seen_cached:
                seen_cached.add(dk)
                safe_cached.append(entry)
    return safe_cached


@router.get("/fleet/{kapino}/auto-detail")
@limiter.limit("10/minute")
async def get_arac_bus_auto_detail(
    request: Request,
    kapino: str = Path(..., pattern=_VALID_DOOR_ID_PATTERN),
) -> dict[str, Any]:
    """Automatically fetch vehicle profile + missions by auto-solving the captcha."""
    key = f"arac:autodetail:{kapino.upper()}"

    async def _fetch():
        async with _isolated_arac_session() as session:
            try:
                client = AracClient(session)
                # 1. Get Captcha
                captcha_data = await client.get_captcha()
                captcha_image = captcha_data.get("captchaImage") or captcha_data.get("image")
                if not captcha_image:
                    raise HTTPException(502, detail="No captcha image returned")

                # 2. Solve Captcha
                suggested_answer = await asyncio.to_thread(solve_captcha_image, captcha_image)
                if not suggested_answer:
                    raise HTTPException(502, detail="Auto-captcha solve failed")

                # 3. Create Session (Submit Captcha)
                captcha_vehicle_hash = await client.get_vehicle_hash(kapino)
                success = await client.submit_captcha(captcha_vehicle_hash, suggested_answer)
                if not success:
                    raise HTTPException(502, detail="Auto-captcha failed")

                # 4. Get Detail (Requires a fresh single-use vehicle_hash!)
                detail_vehicle_hash = await client.get_vehicle_hash(kapino)
                detail = await client.get_detail(detail_vehicle_hash)

                data_vehicle, data_task = _extract_vehicle_and_task(detail)

                profile = AracClient.normalize_bus_position(data_vehicle)
                missions = AracClient.normalize_missions(data_task)

                completed = sum(1 for m in missions if m.state == "T")
                pending = sum(1 for m in missions if m.state == "B")
                line_codes = sorted({m.line_code for m in missions if m.line_code})

                active_route = None
                if data_task and isinstance(data_task[0], dict):
                    active_route = _as_str(data_task[0].get("lineCode"))
                profile.route_code = active_route

                now_iso = datetime.now(timezone.utc).isoformat()
                return {
                    "profile": profile.model_dump(),
                    "missions": AracMissionsResponse(
                        kapino=kapino,
                        summary=AracMissionSummary(
                            mission_count=len(missions),
                            completed_count=completed,
                            pending_count=pending,
                            distinct_line_codes=line_codes,
                        ),
                        missions=missions,
                    ).model_dump(),
                    "server_time": now_iso,
                    "cached": False,
                }
            except AracApiError as exc:
                logger.warning("get_arac_bus_auto_detail failed: %s", exc)
                status = _status_from_arac_error(exc, 503)
                detail_msg = (
                    exc.payload
                    if exc.payload
                    and isinstance(exc.payload, str)
                    and not exc.payload.startswith("<")
                    else str(exc)
                )
                raise HTTPException(status, detail=detail_msg) from exc

    cached_hit = await cache_get(key)
    res = cast(dict[str, Any], await cache_get_or_fetch(key, 30, _fetch, stale_ttl=60))
    result = dict(res)
    result["cached"] = cached_hit is not None
    if "server_time" not in result:
        result["server_time"] = datetime.now(timezone.utc).isoformat()
    return result


@router.get("/fleet/{kapino}/detail")
@limiter.limit("30/minute")
async def get_arac_bus_detail(
    request: Request,
    kapino: str = Path(..., pattern=_VALID_DOOR_ID_PATTERN),
    x_arac_session_key: str | None = Header(default=None, alias="X-Arac-Session-Key"),
) -> dict[str, Any]:
    """Get vehicle profile + missions in a single call.

    Requires X-Arac-Session-Key header with JSON-encoded cookies.
    """
    session_key_raw = (
        x_arac_session_key if isinstance(x_arac_session_key, str) else None
    ) or request.headers.get("X-Arac-Session-Key")
    if not session_key_raw:
        raise HTTPException(401, detail="Missing X-Arac-Session-Key header.")

    cookies_dict = _parse_cookies_json(session_key_raw)

    try:
        async with _isolated_arac_session(cookies=cookies_dict) as temp_session:
            client = AracClient(temp_session)
            try:
                vehicle_hash = await client.get_vehicle_hash(kapino)
                detail = await client.get_detail(vehicle_hash)
            except AracApiError as exc:
                logger.warning("get_arac_bus_detail failed: %s", exc)
                status = _status_from_arac_error(exc, 503)
                detail_msg = (
                    exc.payload
                    if exc.payload
                    and isinstance(exc.payload, str)
                    and not exc.payload.startswith("<")
                    else str(exc)
                )
                raise HTTPException(status, detail=detail_msg) from exc
    except CookieError as exc:
        raise HTTPException(
            400, detail="X-Arac-Session-Key contains invalid cookie characters."
        ) from exc

    data_vehicle, data_task = _extract_vehicle_and_task(detail)

    profile = AracClient.normalize_bus_position(data_vehicle)
    missions = AracClient.normalize_missions(data_task)

    completed = sum(1 for m in missions if m.state == "T")
    pending = sum(1 for m in missions if m.state == "B")
    line_codes = sorted({m.line_code for m in missions if m.line_code})

    # Find active route code (fallback to first task's line_code)
    active_route = None
    if data_task and isinstance(data_task[0], dict):
        active_route = _as_str(data_task[0].get("lineCode"))

    profile.route_code = active_route

    now_iso = datetime.now(timezone.utc).isoformat()
    return {
        "profile": profile.model_dump(),
        "missions": AracMissionsResponse(
            kapino=kapino,
            summary=AracMissionSummary(
                mission_count=len(missions),
                completed_count=completed,
                pending_count=pending,
                distinct_line_codes=line_codes,
            ),
            missions=missions,
        ).model_dump(),
        "server_time": now_iso,
        "cached": False,
    }


@router.get("/fleet/{kapino}", response_model=BusPosition, deprecated=True, include_in_schema=False)
@limiter.limit("60/minute")
async def get_arac_bus(
    request: Request,
    kapino: str = Path(..., pattern=_VALID_DOOR_ID_PATTERN),
    x_arac_session_key: str | None = None,
) -> BusPosition:
    """Deprecated stub. Use /v1/arac/fleet/{kapino}/detail instead."""
    raise HTTPException(501, detail="Use /v1/arac/fleet/{kapino}/detail instead")
