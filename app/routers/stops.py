"""Stops router — /v1/stops"""

from __future__ import annotations

import asyncio
import itertools
import logging
import math as _math
import re
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response

from app.config import settings
from app.deps import (
    get_fleet_generation,
    get_historical_plate_revision,
    get_plate_mapping_revision,
    get_plates_by_kapinos_async,
    get_session,
    get_stop_info_by_code,
    has_stop_search_index,
    limiter,
    record_plate_mapping,
    record_stops_batch,
    resolve_valid_plate_for_response,
    search_stops_in_memory,
)
from app.models.bus import Arrival
from app.models.canonical import CanonicalArrival
from app.models.route import Announcement
from app.models.stop import NearbyStop, StopDetail, StopInfo, StopSearchResult
from app.services import normalizers, ntcapi_client, stop_cache
from app.services.cache import (
    SkipCache,
    StrictCacheExpiredError,
    cache_force_refresh,
    cache_get_or_fetch,
    cache_get_or_fetch_strict,
)
from app.services.iett_client import IettApiError, IettClient
from app.services.iett_parser import (
    SoapPayloadError,
    has_upstream_error_indicator,
    is_utf8_encodable,
    validate_mobiett_announcement_item,
    validate_utf8_text,
)
from app.services.ntcapi_client import NtcApiError
from app.utils.http import call_optional_async
from app.utils.search_normalize import compact_key, score_match, tokenize

logger = logging.getLogger(__name__)

router = APIRouter()

_arrivals_force_last: dict[str, float] = {}
_MAX_FORCE_TRACKED = 5000


def _reset_arrivals_force_cooldown() -> None:
    """Clear per-stop force-refresh cooldown map (for tests)."""
    _arrivals_force_last.clear()


def _haversine_m(user_lat: float, user_lon: float, stop_lat: float, stop_lon: float) -> float:
    """Haversine distance in metres."""
    R = 6_371_000.0
    p1, p2 = _math.radians(user_lat), _math.radians(stop_lat)
    dp = p2 - p1
    dl = _math.radians(stop_lon - user_lon)
    a = _math.sin(dp / 2) ** 2 + _math.cos(p1) * _math.cos(p2) * _math.sin(dl / 2) ** 2
    return R * 2 * _math.atan2(_math.sqrt(a), _math.sqrt(max(0.0, 1 - min(1.0, a))))


@router.get("/search", response_model=list[StopSearchResult])
@limiter.limit("60/minute")
async def search_stops(
    request: Request,
    q: str = Query(..., min_length=2, max_length=50),
):
    """Search for stops by name or code with Turkish/space/hyphen normalization.

    Returns a relevance-ranked list of matching stops. Minimum query length is 2 characters.
    """
    q_compact = compact_key(q)
    if not q_compact:
        return []
    q_tokens = tokenize(q)
    key = f"stops:search:{q_compact}:{'_'.join(q_tokens)}"

    async def _fetch():
        # Primary when full stop catalogue is loaded in memory: fast local normalized search
        # Return local matches directly (including []) — do not hit Mobiett on typos.
        if has_stop_search_index():
            local_matches = await asyncio.to_thread(search_stops_in_memory, q, 30)
            out_local: list[dict[str, Any]] = []
            for s in local_matches:
                code = str(s["stop_code"]).strip()
                info = get_stop_info_by_code(code) or {}
                out_local.append(
                    {
                        "dcode": code,
                        "name": s["stop_name"],
                        "path": None,
                        "direction": s.get("direction") or info.get("direction"),
                        "district": s.get("district") or info.get("district"),
                        "latitude": s.get("latitude")
                        if s.get("latitude") is not None
                        else info.get("latitude"),
                        "longitude": s.get("longitude")
                        if s.get("longitude") is not None
                        else info.get("longitude"),
                    }
                )
            return out_local

        client = IettClient(get_session())
        try:
            results = await client.search_stops(q)
        except IettApiError as exc:
            logger.warning("search_stops upstream failed for q=%s, checking stop cache: %s", q, exc)
            from app.deps import run_tracked_stop_read  # noqa: PLC0415

            fallback = await run_tracked_stop_read(stop_cache.search_stops, q)
            if fallback:
                return [
                    {
                        "dcode": s["stop_code"],
                        "name": s["stop_name"],
                        "path": None,
                        "direction": s.get("direction"),
                        "district": s.get("district"),
                        "latitude": s.get("latitude"),
                        "longitude": s.get("longitude"),
                    }
                    for s in fallback
                ]
            raise HTTPException(502, detail="Durak arama servisine ulaşılamadı.") from exc
        enriched: list[dict[str, Any]] = []
        for r in results:
            item_dict = r.model_dump()
            cached_stop = get_stop_info_by_code(r.dcode.strip())
            if cached_stop:
                if not item_dict.get("direction"):
                    item_dict["direction"] = cached_stop.get("direction")
                if not item_dict.get("district"):
                    item_dict["district"] = cached_stop.get("district")
                if item_dict.get("latitude") is None:
                    item_dict["latitude"] = cached_stop.get("latitude")
                if item_dict.get("longitude") is None:
                    item_dict["longitude"] = cached_stop.get("longitude")
            enriched.append(item_dict)
        if enriched:
            record_stops_batch(enriched)
        scored_up = [
            (
                score_match(
                    q,
                    item.get("dcode", ""),
                    item.get("name", ""),
                    q_compact=q_compact,
                    q_tokens=q_tokens,
                )
                or (7, 999, item.get("dcode", ""), ""),
                item,
            )
            for item in enriched
        ]
        scored_up.sort(key=lambda pair: pair[0])
        return [item for _, item in scored_up]

    from app.deps import get_stop_index_updated_at

    # If full stop index has not yet completed initial load on startup,
    # skip 300s caching to prevent poisoning cache with un-enriched stops.
    if get_stop_index_updated_at() is None or not has_stop_search_index():
        return await _fetch()

    return await cache_get_or_fetch(
        key,
        settings.cache_ttl_search,
        _fetch,
        stale_ttl=settings.cache_stale_ttl,
        jitter=True,
    )


@router.get("/nearby", response_model=list[NearbyStop])
@limiter.limit("30/minute")
async def nearby_stops(
    request: Request,
    lat: float = Query(..., ge=-90, le=90),
    lon: float = Query(..., ge=-180, le=180),
    radius: float = Query(default=500, ge=50, le=3000),
    limit: int = Query(default=15, ge=5, le=1000),
):
    """Find nearby stops within a given radius.

    Returns a list of stops within `radius` meters of the provided `(lat, lon)` coordinates,
    sorted by distance (closest first).

    - Primary source: Local in-memory spatial index (Haversine distance, 0 upstream calls when warm).
    - Cold-start fallback: Exact-coordinate cached NTCAPI nearby lookup (60s TTL) before index warms.
    """
    from app.deps import get_nearby_stops as _get_nearby  # noqa: PLC0415
    from app.deps import get_stop_index_updated_at  # noqa: PLC0415

    # ── primary: full in-memory spatial index (zero ntcapi traffic once full catalogue loaded) ──
    if has_stop_search_index():
        return _get_nearby(lat, lon, radius)[:limit]

    # ── cold-start fallback: exact-coordinate cached ntcapi mainGetBusStopNearby ──
    session = get_session()
    cache_key = f"stops:nearby:{lat:.6f}:{lon:.6f}:{radius:.1f}"

    async def _fetch_nearby_ntcapi() -> list[dict[str, Any]]:
        try:
            raw_stops = await ntcapi_client.get_nearby_stops(lat, lon, radius / 1000.0, session)
        except NtcApiError as exc:
            logger.warning(
                "ntcapi nearby stops failed during cold start (lat=%s lon=%s): %s",
                lat,
                lon,
                exc,
            )
            if get_stop_index_updated_at() is not None:
                fallback = _get_nearby(lat, lon, radius)
                dumped_fb = [
                    s.model_dump() if isinstance(s, NearbyStop) else dict(s) for s in fallback
                ]
                raise SkipCache(dumped_fb) from exc
            raise HTTPException(
                503, detail="Stop index not ready yet — try again in a moment"
            ) from exc

        canonical = [normalizers.stops.from_ntcapi_nearby_processed(r) for r in raw_stops]
        nearby_results: list[NearbyStop] = []
        for c in canonical:
            lat_raw = c.get("lat")
            lon_raw = c.get("lon")
            if lat_raw is None or lon_raw is None:
                continue
            try:
                latitude = float(lat_raw)
                longitude = float(lon_raw)
            except (TypeError, ValueError):
                logger.warning(
                    "Skipping nearby stop with invalid coordinates: %s",
                    c.get("stop_code"),
                )
                continue

            stop_code = str(c.get("stop_code") or "").strip()
            # Ignore invalid stops (e.g. -1523 or non-numeric station codes from Marmaray/Metro)
            if not stop_code.isdigit() or len(stop_code) < 4:
                continue

            dist_raw = c.get("distance_m")
            distance_m = (
                float(dist_raw)
                if dist_raw is not None
                else _haversine_m(lat, lon, latitude, longitude)
            )

            cached_stop = get_stop_info_by_code(stop_code)
            district = c.get("district") or (cached_stop.get("district") if cached_stop else None)
            direction = c.get("direction") or (
                cached_stop.get("direction") if cached_stop else None
            )

            nearby_results.append(
                NearbyStop(
                    stop_code=stop_code,
                    stop_name=c.get("stop_name") or "",
                    latitude=latitude,
                    longitude=longitude,
                    district=district,
                    direction=direction,
                    distance_m=distance_m,
                )
            )

        nearby_results.sort(key=lambda s: s.distance_m)
        dumped = [s.model_dump() for s in nearby_results]
        if dumped:
            record_stops_batch(dumped)
        return dumped

    cached_results = await cache_get_or_fetch(
        cache_key,
        60,
        _fetch_nearby_ntcapi,
        stale_ttl=settings.cache_stale_ttl,
        jitter=True,
    )
    return [NearbyStop.model_validate(item) for item in cached_results[:limit]]


@router.get("/{dcode}/arrivals/raw", include_in_schema=False)
@limiter.limit("10/minute")
async def get_arrivals_raw(
    request: Request,
    dcode: str = Path(..., pattern=r"^\d{4,10}$"),
):
    """Return the raw HTML from IETT GetStationInfo (Internal/Debug).

    Provides the unparsed HTML payload directly from the legacy IETT stop arrival system.
    Primarily used for debugging parser issues.
    """
    dcode = dcode.strip()
    key = f"stops:arrivals:raw:{dcode}"

    async def _fetch() -> str:
        client = IettClient(get_session())
        try:
            return await client._get_text(
                f"{settings.iett_rest_base}/tr/RouteStation/GetStationInfo",
                params={"dcode": dcode, "langid": "1"},
            )
        except IettApiError as exc:
            logger.warning("get_arrivals_raw failed for %s: %s", dcode, exc)
            raise HTTPException(502, detail="Durak varış ham verisine ulaşılamadı.") from exc

    html = await cache_get_or_fetch(
        key,
        settings.cache_ttl_arrivals,
        _fetch,
        stale_ttl=settings.cache_stale_ttl,
        jitter=True,
    )
    from fastapi.responses import PlainTextResponse  # noqa: PLC0415

    return PlainTextResponse(content=html)


def _sanitize_canonical_arrival(arr: CanonicalArrival) -> CanonicalArrival | None:
    """Reject arrival records with invalid UTF-8 surrogates or schema violations before caching."""
    from pydantic import ValidationError  # noqa: PLC0415

    for v in arr.values():
        if isinstance(v, str) and not is_utf8_encodable(v):
            return None
        if isinstance(v, dict):
            if any(
                (isinstance(dk, str) and not is_utf8_encodable(dk))
                or (isinstance(dv, str) and not is_utf8_encodable(dv))
                for dk, dv in v.items()
            ):
                return None
    lat = arr.get("lat")
    lon = arr.get("lon")
    if lat is not None or lon is not None:
        valid_coord = False
        if (
            lat is not None
            and lon is not None
            and not isinstance(lat, bool)
            and not isinstance(lon, bool)
        ):
            try:
                f_lat = float(lat)
                f_lon = float(lon)
                if (
                    _math.isfinite(f_lat)
                    and _math.isfinite(f_lon)
                    and -90.0 <= f_lat <= 90.0
                    and -180.0 <= f_lon <= 180.0
                    and not (f_lat == 0.0 and f_lon == 0.0)
                ):
                    arr["lat"] = f_lat
                    arr["lon"] = f_lon
                    valid_coord = True
            except (TypeError, ValueError, OverflowError):
                pass
        if not valid_coord:
            arr["lat"] = None
            arr["lon"] = None
    route_code = str(arr.get("route_code") or "").strip()
    eta_raw = str(arr.get("eta_raw") or "").strip()
    if not route_code and not eta_raw:
        return None
    # Enforce the full Arrival response contract BEFORE inserting into cache so malformed
    # upstream fields (e.g. numeric son_konum_saati) can never poison the cache with HTTP 500s.
    try:
        Arrival.model_validate(arr)
    except ValidationError:
        return None
    return arr


@router.get("/{dcode}/arrivals", response_model=list[Arrival])
@limiter.limit("120/minute")
async def get_arrivals(
    request: Request,
    dcode: str = Path(..., pattern=r"^\d{4,10}$"),
    via: str | None = Query(default=None, pattern=r"^\d{4,10}$"),
    force: bool = Query(
        default=False,
        description="Bypass fresh cache and fetch live arrivals from IETT (subject to per-stop cooldown).",
    ),
):
    dcode = dcode.strip()
    """Get live bus arrivals (ETAs) for a specific stop.

    Fetches real-time estimated arrival times for all buses approaching the stop.
    Optionally, you can filter the arrivals by passing a `via` stop code to only see buses 
    that will eventually pass through that destination stop.

    - Primary source: NTCAPI (includes door numbers `kapino` and live coordinates).
    - Fallback: Legacy IETT HTML endpoint (no coordinates, basic ETAs only).
    """
    key = f"stops:arrivals:{dcode}" + (f":via:{via}" if via else "")
    # Request-local plate memo shared across fetch and response phases so misses never repeat SQLite lookups.
    request_plate_memo: dict[str, str | None] = {}
    request_plate_memo_rev: dict[str, tuple[int, int]] = {}

    async def _fetch():
        session = get_session()
        arrivals_data = []
        ntcapi_failed = False

        # ———————————————————————— primary: ntcapi ybs (has kapino + live bus location) ———————
        try:
            raw_items = await ntcapi_client.get_stop_arrivals(dcode, session)
            canonical: list[CanonicalArrival] = []
            for r in raw_items:
                try:
                    c = normalizers.arrivals.from_ntcapi_ybs(r)
                except Exception as norm_exc:  # noqa: BLE001
                    logger.warning(
                        "Skipping malformed ntcapi arrival for stop %s: %s", dcode, norm_exc
                    )
                    continue
                clean = _sanitize_canonical_arrival(c)
                if clean is not None:
                    canonical.append(clean)
            if raw_items and not canonical:
                raise NtcApiError(
                    f"All ntcapi arrival records for stop {dcode} were invalid/unencodable"
                )

            # Enrich empty or incomplete destinations via route search fallback
            # Resolve missing destinations per-route to avoid cache stampede
            missing_routes = list(
                {
                    rc
                    for a in canonical
                    if (rc := a.get("route_code"))
                    and (
                        not a.get("destination")
                        or normalizers.arrivals.is_destination_incomplete(a.get("destination"))
                    )
                }
            )
            route_names: dict[str, str] = {}
            client = IettClient(session)

            async def _resolve_route(rc: str):
                async def _fetch_name() -> str:
                    res = await client.search_routes(rc)
                    for r in res:
                        if r.hat_kodu.upper() == rc.upper():
                            cleaned = normalizers.arrivals.clean_destination(r.name)
                            if cleaned:
                                return cleaned
                    raise SkipCache("")

                try:
                    name: str = await cache_get_or_fetch(
                        f"routes:name:{rc}",
                        86400,
                        _fetch_name,
                        stale_ttl=settings.cache_stale_ttl,
                        jitter=True,
                    )
                    route_names[rc] = name
                except Exception as e:
                    logger.warning("Failed to fetch route name for %s: %s", rc, e)

            if missing_routes:
                await asyncio.gather(*[_resolve_route(rc) for rc in missing_routes])
                for a in canonical:
                    dest = a.get("destination")
                    rc = a.get("route_code")
                    if (
                        (not dest or normalizers.arrivals.is_destination_incomplete(dest))
                        and rc
                        and rc in route_names
                    ):
                        enriched = route_names[rc]
                        if enriched:
                            a["destination"] = enriched

            # If any incomplete destinations could not be enriched, strip trailing/leading hyphens
            for a in canonical:
                d = a.get("destination")
                if d and normalizers.arrivals.is_destination_incomplete(d):
                    a["destination"] = re.sub(r"^[\s-]+|[\s-]+$", "", d).strip()

            # Enrich missing plates via a single batched async lookup + guarded NTCAPI bus location
            fleet_gen_before = get_fleet_generation()
            plate_rev_before = get_plate_mapping_revision()
            unique_kapinos = list(
                dict.fromkeys(k for a in canonical if (k := a.get("kapino")) and not a.get("plate"))
            )
            to_batch_lookup = [k for k in unique_kapinos if k not in request_plate_memo]
            if to_batch_lookup:
                batch_hist_rev = get_historical_plate_revision()
                batch_plate_rev = get_plate_mapping_revision()
                batched_plates = await get_plates_by_kapinos_async(to_batch_lookup)
                for bk, bpl in batched_plates.items():
                    request_plate_memo[bk] = bpl
                    request_plate_memo_rev[bk] = (batch_hist_rev, batch_plate_rev)

            missing_plates = [k for k in unique_kapinos if not request_plate_memo.get(k)]

            async def _resolve_plate(k: str) -> None:
                try:
                    loc = await asyncio.wait_for(
                        ntcapi_client.get_bus_location(k, session), timeout=1.5
                    )
                    if not isinstance(loc, dict):
                        return
                    loc_kapino = loc.get("kapino")
                    # Require a non-empty, UTF-8 valid returned vehicle identity matching requested kapino.
                    if not isinstance(loc_kapino, str) or not is_utf8_encodable(loc_kapino):
                        return
                    clean_req = re.sub(r"[^A-Z0-9]", "", k.upper())
                    clean_ret = re.sub(r"[^A-Z0-9]", "", loc_kapino.upper())
                    if not clean_req or not clean_ret or clean_ret != clean_req:
                        return
                    loc_plate = loc.get("plate")
                    if (
                        not isinstance(loc_plate, str)
                        or not loc_plate
                        or not is_utf8_encodable(loc_plate)
                    ):
                        return
                    accepted = record_plate_mapping(
                        k,
                        loc_plate,
                        expected_gen=fleet_gen_before,
                        expected_plate_rev=plate_rev_before,
                        observation_ts=loc.get("ts"),
                    )
                    if accepted:
                        request_plate_memo[k] = accepted
                        request_plate_memo_rev[k] = (
                            get_historical_plate_revision(),
                            get_plate_mapping_revision(),
                        )
                except Exception as exc:
                    logger.debug("Failed to resolve plate for %s: %s", k, exc)

            if missing_plates:
                max_enrich = max(0, int(settings.arrivals_plate_enrichment_max))
                unique_missing = sorted(set(missing_plates))[:max_enrich]
                if unique_missing:
                    await asyncio.gather(
                        *[_resolve_plate(k) for k in unique_missing], return_exceptions=True
                    )

            for a in canonical:
                k = a.get("kapino")
                if k:
                    # Revalidate authoritative plate ownership before caching enriched arrivals
                    memo_revs = request_plate_memo_rev.get(k)
                    pl = resolve_valid_plate_for_response(
                        k,
                        a.get("plate"),
                        request_plate_memo.get(k),
                        memo_hist_rev=memo_revs[0] if memo_revs else None,
                        memo_plate_rev=memo_revs[1] if memo_revs else None,
                    )
                    a["plate"] = pl
                    request_plate_memo[k] = pl
                    request_plate_memo_rev[k] = (
                        get_historical_plate_revision(),
                        get_plate_mapping_revision(),
                    )

            canonical = [
                clean for c in canonical if (clean := _sanitize_canonical_arrival(c)) is not None
            ]

            def _sort_by_eta(arr: CanonicalArrival) -> int:
                eta = arr.get("eta_minutes")
                return eta if eta is not None else 9999

            canonical.sort(key=_sort_by_eta)
            arrivals_data = list(canonical)
        except NtcApiError as exc:
            ntcapi_failed = True
            logger.warning("ntcapi arrivals failed for %s, falling back to HTML: %s", dcode, exc)

        # ———————————————————————— fallback: legacy IETT HTML (no kapino, no location) ————————
        if ntcapi_failed:
            client = IettClient(session)
            try:
                if via:
                    iett_arrivals = await client.get_stop_arrivals_via(dcode, via)
                else:
                    iett_arrivals = await client.get_stop_arrivals(dcode)
            except IettApiError as exc:
                logger.warning("HTML arrivals fallback failed for %s: %s", dcode, exc)
                raise HTTPException(502, detail="İETT durak varış servisine ulaşılamadı.") from exc
            raw_html_arrivals: list[CanonicalArrival] = []
            for a in iett_arrivals:
                try:
                    raw_html_arrivals.append(normalizers.arrivals.from_iett_html(a.model_dump()))
                except Exception as norm_exc:  # noqa: BLE001
                    logger.warning(
                        "Skipping malformed HTML arrival for stop %s: %s", dcode, norm_exc
                    )
            arrivals_data = [
                clean
                for c in raw_html_arrivals
                if (clean := _sanitize_canonical_arrival(c)) is not None
            ]
            if iett_arrivals and not arrivals_data:
                raise HTTPException(502, detail="İETT durak varış servisi geçersiz veri döndürdü.")

        # ———————————————————————— via filter (applied after ntcapi fetch if needed) ——————————
        if via and arrivals_data:
            try:
                routes_via = await get_routes_at_stop(via)
                routes_via_upper = {r.upper() for r in routes_via}
                arrivals_data = [
                    a for a in arrivals_data if a.get("route_code", "").upper() in routes_via_upper
                ]
            except Exception as exc:
                logger.warning(
                    "via-filter lookup failed for stop %s via %s — returning unfiltered arrivals: %s",
                    dcode,
                    via,
                    exc,
                )

        return arrivals_data

    use_force = False
    if force:
        now_mono = time.monotonic()
        # Key cooldown strictly by stop code (dcode) so rotating ?via= cannot bypass it.
        last_forced = _arrivals_force_last.get(dcode)
        cooldown = max(0, settings.arrivals_force_refresh_cooldown)
        if last_forced is None or (now_mono - last_forced) >= cooldown:
            if len(_arrivals_force_last) >= _MAX_FORCE_TRACKED:
                cutoff = now_mono - max(cooldown, 60)
                expired_keys = [k for k, ts in _arrivals_force_last.items() if ts < cutoff]
                for k in expired_keys:
                    _arrivals_force_last.pop(k, None)
                if len(_arrivals_force_last) >= _MAX_FORCE_TRACKED:
                    evict_count = max(1, _MAX_FORCE_TRACKED // 10)
                    for k in list(itertools.islice(_arrivals_force_last.keys(), evict_count)):
                        _arrivals_force_last.pop(k, None)
            _arrivals_force_last.pop(dcode, None)
            _arrivals_force_last[dcode] = now_mono
            use_force = True

    if use_force:
        arrivals_data = await cache_force_refresh(
            key,
            settings.cache_ttl_arrivals,
            _fetch,
            stale_ttl=settings.cache_stale_ttl,
            jitter=False,
        )
    else:
        arrivals_data = await cache_get_or_fetch(
            key,
            settings.cache_ttl_arrivals,
            _fetch,
            stale_ttl=settings.cache_stale_ttl,
            jitter=False,
        )

    # Enrich cached arrivals using the request-local memo and a single batched SQLite lookup
    # for any kapinos not already resolved during _fetch().
    response_missing = list(
        dict.fromkeys(
            kapino
            for a in arrivals_data
            if not a.get("plate")
            and (kapino := a.get("kapino"))
            and kapino not in request_plate_memo
        )
    )
    if response_missing:
        resp_hist_rev = get_historical_plate_revision()
        resp_plate_rev = get_plate_mapping_revision()
        resp_batched = await get_plates_by_kapinos_async(response_missing)
        for rk, rpl in resp_batched.items():
            request_plate_memo[rk] = rpl
            request_plate_memo_rev[rk] = (resp_hist_rev, resp_plate_rev)

    result = []
    for a in arrivals_data:
        kapino = a.get("kapino")
        memo_revs = request_plate_memo_rev.get(kapino) if kapino else None
        plate = (
            resolve_valid_plate_for_response(
                kapino,
                a.get("plate"),
                request_plate_memo.get(kapino),
                memo_hist_rev=memo_revs[0] if memo_revs else None,
                memo_plate_rev=memo_revs[1] if memo_revs else None,
            )
            if kapino
            else a.get("plate")
        )
        result.append(Arrival.model_validate({**a, "plate": plate}))
    return result


async def get_routes_at_stop(dcode: str, *, strict_expiry: bool = False) -> list[str]:
    dcode = dcode.strip()
    """Get all routes passing through a stop.
    
    Returns a simple list of route codes (e.g., `["14M", "500T"]`) that service this stop.
    """
    key = f"stops:routes:{dcode}"

    async def _fetch():
        client = IettClient(get_session())
        try:
            route_codes = await client.get_routes_at_stop(dcode)
        except IettApiError as exc:
            logger.warning("get_routes_at_stop failed for %s: %s", dcode, exc)
            raise HTTPException(502, detail="Duraktan geçen hatlar servisine ulaşılamadı.") from exc
        return sorted(route_codes)

    from app.routers.routes import mark_announcement_input_stale

    return await cache_get_or_fetch(
        key,
        settings.cache_ttl_search,
        _fetch,
        stale_ttl=settings.cache_stale_ttl,
        jitter=True,
        allow_expired_fallback=not strict_expiry,
        on_stale=mark_announcement_input_stale,
    )


@router.get("/{dcode}/routes", response_model=list[str])
@limiter.limit("120/minute")
async def get_routes_at_stop_endpoint(
    request: Request,
    dcode: str = Path(..., pattern=r"^\d{4,10}$"),
) -> list[str]:
    return await get_routes_at_stop(dcode)


@router.get("/{dcode}", response_model=StopDetail)
@limiter.limit("240/minute")
async def get_stop_detail(
    request: Request,
    dcode: str = Path(..., pattern=r"^\d{4,10}$"),
) -> StopDetail:
    dcode = dcode.strip()
    """Get basic details for a specific stop.
    
    Returns the exact name and geographic coordinates of the stop. This data is heavily cached.
    """
    key = f"stops:detail:{dcode}"

    async def _fetch() -> dict[str, Any]:
        from app.deps import run_tracked_stop_read  # noqa: PLC0415

        client = IettClient(get_session())
        cached_stop = get_stop_info_by_code(dcode)
        try:
            detail = await client.get_stop_detail(dcode)
        except IettApiError as exc:
            logger.warning("get_stop_detail upstream failed for %s, checking cache: %s", dcode, exc)
            active_cache = cached_stop or await run_tracked_stop_read(stop_cache.get_stop, dcode)
            if active_cache and active_cache.get("stop_name"):
                return {
                    "dcode": dcode,
                    "name": active_cache["stop_name"],
                    "latitude": active_cache.get("latitude"),
                    "longitude": active_cache.get("longitude"),
                    "direction": active_cache.get("direction"),
                    "district": active_cache.get("district"),
                }
            raise HTTPException(502, detail="Durak detay servisine ulaşılamadı.") from exc
        if detail is None:
            active_cache = cached_stop or await run_tracked_stop_read(stop_cache.get_stop, dcode)
            if active_cache and active_cache.get("stop_name"):
                return {
                    "dcode": dcode,
                    "name": active_cache["stop_name"],
                    "latitude": active_cache.get("latitude"),
                    "longitude": active_cache.get("longitude"),
                    "direction": active_cache.get("direction"),
                    "district": active_cache.get("district"),
                }
            raise HTTPException(404, detail=f"Stop {dcode!r} not found")
        item_dict = detail.model_dump()
        active_cache = cached_stop or await run_tracked_stop_read(stop_cache.get_stop, dcode)
        if active_cache:
            if not item_dict.get("direction"):
                item_dict["direction"] = active_cache.get("direction")
            if not item_dict.get("district"):
                item_dict["district"] = active_cache.get("district")
            if item_dict.get("latitude") in (None, 0.0) and active_cache.get("latitude") not in (
                None,
                0.0,
            ):
                item_dict["latitude"] = active_cache["latitude"]
            if item_dict.get("longitude") in (None, 0.0) and active_cache.get("longitude") not in (
                None,
                0.0,
            ):
                item_dict["longitude"] = active_cache["longitude"]
        record_stops_batch([item_dict])
        return item_dict

    detail_data = await cache_get_or_fetch(
        key,
        settings.cache_ttl_stops,
        _fetch,
        stale_ttl=settings.cache_stale_ttl,
        jitter=True,
    )
    return StopDetail.model_validate(detail_data)


@router.get("/{dcode}/announcements", response_model=list[Announcement])
@limiter.limit("120/minute")
async def get_stop_announcements(
    request: Request,
    response: Response,
    dcode: str = Path(..., pattern=r"^\d{4,10}$"),
) -> list[Announcement]:
    dcode = dcode.strip()
    """Live traffic and route announcements for a specific stop.
    
    This endpoint gives you all alerts that might affect a passenger waiting at this stop.

    **Merged Sources:**
      1) **Route Disruptions:** Global route disruptions for **all routes** passing through this stop.
      2) **Stop Traffic:** Stop-specific real-time traffic/congestion notices (e.g., "TRAFİK YOĞUNLUĞU").
    """
    key = f"stops:announcements:{dcode}"

    async def _fetch() -> tuple[list[dict[str, Any]], bool]:
        from app.routers.routes import (
            _announcement_input_stale,
            fetch_filtered_announcements,
        )
        from app.services.mobiett_client import MobiettClient

        stale_flag = [False]
        stale_token = _announcement_input_stale.set(stale_flag)
        try:
            session = get_session()
            mobiett_client = MobiettClient(session)

            async def _fetch_global_anns() -> list[dict[str, Any]]:
                try:
                    route_codes = await asyncio.wait_for(
                        get_routes_at_stop(dcode, strict_expiry=True), timeout=2.5
                    )
                except HTTPException as exc:
                    logger.warning("Failed to fetch routes for stop %s: %s", dcode, exc.detail)
                    raise IettApiError(f"Failed to resolve routes for stop {dcode}") from exc
                except Exception as exc:
                    logger.warning("Unexpected error fetching routes for stop %s: %s", dcode, exc)
                    raise IettApiError(f"Failed to resolve routes for stop {dcode}") from exc

                if not route_codes:
                    return []

                return await asyncio.wait_for(
                    fetch_filtered_announcements(set(route_codes), raise_on_error=True),
                    timeout=2.5,
                )

            # Fetch global announcements (routes + SOAP) concurrently with Mobiett stop-specific announcements
            global_anns, stop_anns = await asyncio.gather(
                _fetch_global_anns(),
                mobiett_client.get_stop_announcements(dcode),
                return_exceptions=True,
            )

            global_failed = isinstance(global_anns, BaseException)
            stop_failed = isinstance(stop_anns, BaseException) or (
                stop_anns is not None and not isinstance(stop_anns, list)
            )
            if global_failed:
                logger.warning("Global announcements failed for stop %s: %s", dcode, global_anns)
            if stop_failed:
                logger.warning(
                    "Mobiett stop announcements failed for stop %s: %s", dcode, stop_anns
                )

            global_list: list[dict[str, Any]] = global_anns if isinstance(global_anns, list) else []
            stop_list: list[Any] = stop_anns if isinstance(stop_anns, list) else []

            # 3. Merge, validate, and deduplicate BEFORE caching
            combined: list[dict[str, Any]] = []
            seen: set[tuple[str, str]] = set()

            # Add global announcements
            for ann in global_list:
                if not isinstance(ann, dict) or has_upstream_error_indicator(ann):
                    global_failed = True
                    continue
                msg_raw = ann.get("message")
                rc_raw = ann.get("route_code")
                if (msg_raw is not None and not isinstance(msg_raw, str)) or (
                    rc_raw is not None and not isinstance(rc_raw, str)
                ):
                    global_failed = True
                    continue
                normalized = {
                    "route_code": (rc_raw or "").strip().upper(),
                    "route_name": str(ann.get("route_name") or ""),
                    "type": str(ann.get("type") or ""),
                    "updated_at": str(ann.get("updated_at") or ""),
                    "message": (msg_raw or "").strip(),
                }
                try:
                    for fname, fval in normalized.items():
                        validate_utf8_text(fval, fname)
                except SoapPayloadError:
                    global_failed = True
                    continue
                key_tuple = (normalized["route_code"], normalized["message"])
                if normalized["message"] and key_tuple not in seen:
                    combined.append(Announcement.model_validate(normalized).model_dump())
                    seen.add(key_tuple)

            # Add stop-specific announcements
            stop_entries: list[dict[str, Any]] = []
            stop_malformed = False
            for ann in stop_list:
                try:
                    clean_item = validate_mobiett_announcement_item(ann)
                except SoapPayloadError:
                    stop_malformed = True
                    break
                msg = clean_item["BILGI"].strip()
                route_code = clean_item["HAT"].strip().upper()
                if msg:
                    stop_entries.append(
                        {
                            "route_code": route_code,
                            "route_name": "",
                            "type": "Trafik",
                            "updated_at": clean_item["GUNCELLEME_SAATI"].strip(),
                            "message": msg,
                        }
                    )

            if stop_malformed:
                stop_failed = True
                logger.warning("Malformed Mobiett stop announcements entry for stop %s", dcode)
            else:
                for entry in stop_entries:
                    key_tuple = (entry["route_code"], entry["message"])
                    if key_tuple not in seen:
                        combined.append(Announcement.model_validate(entry).model_dump())
                        seen.add(key_tuple)

            if (global_failed or stop_failed) and not combined:
                raise HTTPException(
                    status_code=502,
                    detail="Duyurular yüklenirken geçici bir hata oluştu.",
                )

            if global_failed or stop_failed:
                return (combined, True)

            if stale_flag[0]:
                # Derived from a stale dependency: return without caching as a fresh 5-min entry
                raise SkipCache(combined)

            return (combined, False)
        finally:
            _announcement_input_stale.reset(stale_token)

    try:
        announcements_data, is_degraded = await cache_get_or_fetch_strict(
            key, 300, _fetch, stale_ttl=settings.cache_stale_ttl, jitter=True
        )
    except StrictCacheExpiredError as exc:
        raise HTTPException(
            status_code=502,
            detail="Duyurular yüklenirken geçici bir hata oluştu.",
        ) from exc
    if is_degraded:
        response.headers["X-IETT-Announcements-Degraded"] = "partial"
    return [Announcement.model_validate(a) for a in announcements_data]


def _has_stop_info_fields(info: dict[str, Any] | None) -> bool:
    return bool(
        info
        and (
            info.get("ilce") is not None
            or info.get("fiziki_durum") is not None
            or info.get("akilli_durak") is not None
        )
    )


@router.get("/{dcode}/info", response_model=StopInfo)
@limiter.limit("120/minute")
async def get_stop_info(
    request: Request,
    dcode: str = Path(..., pattern=r"^\d{4,10}$"),
):
    """Fetch stop metadata with 3-tier fallback (StationDetail HTML -> GetDurak_json SOAP -> stop_cache)."""
    key = f"stop:info:{dcode}"

    async def _fetch():
        client = IettClient(get_session())
        info: dict[str, Any] | None = None
        scrape_exc: IettApiError | None = None

        # Tier 1: StationDetail HTML scrape (primary, zero extra SOAP unless needed)
        try:
            scraped = await client.scrape_stop_info(dcode)
            if isinstance(scraped, dict):
                info = scraped
        except IettApiError as exc:
            scrape_exc = exc
            logger.warning(
                "scrape_stop_info failed for %s, trying GetDurak_json fallback: %s", dcode, exc
            )

        # Tier 2: GetDurak_json SOAP fallback
        if not _has_stop_info_fields(info):
            try:
                soap_info = await call_optional_async(
                    client, "get_stop_info_soap", dcode, timeout=5.0
                )
                if isinstance(soap_info, dict) and _has_stop_info_fields(soap_info):
                    info = (
                        {
                            **soap_info,
                            **{k: v for k, v in info.items() if v is not None},
                        }
                        if info
                        else soap_info
                    )
            except (IettApiError, asyncio.TimeoutError) as soap_exc:
                logger.warning("get_stop_info_soap fallback failed for %s: %s", dcode, soap_exc)

        if _has_stop_info_fields(info):
            assert info is not None
            record_stops_batch([info])
            return info

        # Tier 3: Local SQLite / memory stop_cache fallback
        from app.deps import run_tracked_stop_read  # noqa: PLC0415

        cached = await run_tracked_stop_read(stop_cache.get_stop, dcode)
        mem = get_stop_info_by_code(dcode)
        if cached or mem:
            src_mem = mem or {}
            src_db = cached or {}
            cache_info = {
                "dcode": dcode,
                "ilce": src_db.get("district") or src_mem.get("district"),
                "fiziki_durum": src_db.get("fiziki_durum") or src_mem.get("fiziki_durum"),
                "akilli_durak": (
                    src_db.get("akilli_durak")
                    if src_db.get("akilli_durak") is not None
                    else src_mem.get("akilli_durak")
                ),
            }
            if _has_stop_info_fields(cache_info):
                # Avoid locking partial/degraded fallback rows into the 24 h cache.
                if cache_info["fiziki_durum"] is None or cache_info["akilli_durak"] is None:
                    raise SkipCache(cache_info)
                return cache_info

        if info is not None:
            return info
        raise HTTPException(502, detail="Durak bilgi servisine ulaşılamadı.") from scrape_exc

    return await cache_get_or_fetch(
        key,
        86400,  # 24 hours
        _fetch,
        stale_ttl=86400 * 2,
    )
