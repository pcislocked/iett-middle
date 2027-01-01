"""Stops router — /v1/stops"""

from __future__ import annotations

import asyncio
import datetime
import itertools
import logging
import math as _math
import re
import time
from typing import Any, Literal, cast

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from fastapi.responses import JSONResponse

from app.config import settings
from app.deps import (
    drain_pending_stop_persistence,
    get_plate_by_kapino,
    get_route_name_in_memory,
    get_session,
    get_stop_info_by_code,
    get_trusted_client_ip,
    has_stop_search_index,
    limiter,
    record_plate_mapping,
    record_stops_batch,
    search_stops_in_memory,
    update_fleet,
)
from app.models.bus import Arrival, BusPosition
from app.models.canonical import CanonicalArrival
from app.models.route import Announcement
from app.models.stop import (
    CacheInfo,
    CacheRefreshResponse,
    NearbyStop,
    StopAnnouncementsEnvelope,
    StopDetail,
    StopInfo,
    StopSearchResult,
)
from app.services import normalizers, ntcapi_client, refresh_guard, route_cache, stop_cache
from app.services.cache import (
    SkipCache,
    cache_delete,
    cache_force_refresh,
    cache_get_or_fetch,
    cache_peek_created_at,
    cache_peek_fresh,
    cache_set,
)
from app.services.iett_client import IettApiError, IettClient
from app.services.ntcapi_client import ExternalNtcApiBudgetError, NtcApiError, request_surface
from app.utils.http import call_optional_async
from app.utils.search_normalize import compact_key, score_match, tokenize, turkish_upper

logger = logging.getLogger(__name__)

router = APIRouter()

_arrivals_force_last: dict[str, float] = {}
_MAX_FORCE_TRACKED = 5000

_plate_bg_inflight: set[str] = set()
_plate_bg_tasks: set[asyncio.Task[None]] = set()
_plate_bg_sem: asyncio.Semaphore | None = None
_plate_bg_sem_loop: asyncio.AbstractEventLoop | None = None
_plate_bg_sem_limit: int = 0
_route_name_bg_inflight: set[str] = set()
_route_name_bg_tasks: set[asyncio.Task[None]] = set()
_route_stops_bg_inflight: set[str] = set()
_route_stops_bg_tasks: set[asyncio.Task[None]] = set()
_route_stops_bg_sem: asyncio.Semaphore | None = None
_route_stops_bg_sem_loop: asyncio.AbstractEventLoop | None = None


def _get_route_stops_bg_sem() -> asyncio.Semaphore:
    global _route_stops_bg_sem, _route_stops_bg_sem_loop  # noqa: PLW0603
    loop = asyncio.get_running_loop()
    if _route_stops_bg_sem is None or _route_stops_bg_sem_loop is not loop:
        _route_stops_bg_sem = asyncio.Semaphore(1)
        _route_stops_bg_sem_loop = loop
    return _route_stops_bg_sem


def _get_plate_bg_sem() -> asyncio.Semaphore:
    global _plate_bg_sem, _plate_bg_sem_loop, _plate_bg_sem_limit  # noqa: PLW0603
    loop = asyncio.get_running_loop()
    limit = max(1, int(settings.plate_bg_enrich_concurrency))
    if _plate_bg_sem is None or _plate_bg_sem_loop is not loop or _plate_bg_sem_limit != limit:
        _plate_bg_sem = asyncio.Semaphore(limit)
        _plate_bg_sem_loop = loop
        _plate_bg_sem_limit = limit
    return _plate_bg_sem


def _enqueue_plate_enrichment(kapinos: list[str]) -> int:
    """Schedule bounded non-blocking plate lookups to warm vehicles.db & in-memory maps."""
    if not kapinos:
        return 0
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return 0

    max_queue = max(1, int(settings.plate_bg_enrich_queue_max))
    scheduled = 0
    for k in kapinos:
        clean_k = k.strip()
        if not clean_k or clean_k in _plate_bg_inflight:
            continue
        if len(_plate_bg_inflight) >= max_queue or len(_plate_bg_tasks) >= max_queue:
            break
        if get_plate_by_kapino(clean_k):
            continue

        _plate_bg_inflight.add(clean_k)

        async def _worker(kapino: str = clean_k) -> None:
            try:
                async with _get_plate_bg_sem():
                    # Re-check after waiting for semaphore
                    if get_plate_by_kapino(kapino):
                        return
                    status = ntcapi_client.get_governor_status()
                    if status.get("cooldown_active"):
                        return
                    session = get_session()
                    loc = await asyncio.wait_for(
                        ntcapi_client.get_bus_location(kapino, session), timeout=1.8
                    )
                    if loc and loc.get("plate"):
                        record_plate_mapping(kapino, loc["plate"])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Background plate enrichment skipped for %s: %s", kapino, exc)
            finally:
                _plate_bg_inflight.discard(kapino)

        task = asyncio.create_task(_worker())
        _plate_bg_tasks.add(task)
        task.add_done_callback(_plate_bg_tasks.discard)
        scheduled += 1
    return scheduled


def _enqueue_route_name_enrichment(route_codes: list[str]) -> int:
    """Schedule bounded background destination lookups so StopPage reads get full destinations."""
    if not route_codes:
        return 0
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return 0

    max_queue = 32
    scheduled = 0
    for rc in route_codes:
        clean_rc = turkish_upper(rc.strip())
        if not clean_rc or clean_rc in _route_name_bg_inflight:
            continue
        if len(_route_name_bg_inflight) >= max_queue or len(_route_name_bg_tasks) >= max_queue:
            break
        if _lookup_warm_route_name(clean_rc):
            continue

        _route_name_bg_inflight.add(clean_rc)

        async def _worker(code: str = clean_rc) -> None:
            try:
                async with _get_plate_bg_sem():
                    if _lookup_warm_route_name(code):
                        return
                    client = IettClient(get_session())

                    async def _fetch_name() -> str:
                        res = await client.search_routes(code)
                        for r in res:
                            if r.hat_kodu.upper() == code.upper():
                                cleaned = normalizers.arrivals.clean_destination(r.name)
                                if cleaned:
                                    return cleaned
                        raise SkipCache("")

                    await asyncio.wait_for(
                        cache_get_or_fetch(
                            f"routes:name:{code}",
                            86400,
                            _fetch_name,
                            stale_ttl=settings.cache_stale_ttl,
                            jitter=True,
                        ),
                        timeout=3.0,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Background route name enrichment skipped for %s: %s", code, exc)
            finally:
                _route_name_bg_inflight.discard(code)

        task = asyncio.create_task(_worker())
        _route_name_bg_tasks.add(task)
        task.add_done_callback(_route_name_bg_tasks.discard)
        scheduled += 1
    return scheduled


def _enqueue_route_stops_enrichment(route_codes: list[str]) -> int:
    """Schedule bounded background route-stop warms so depar variants classify in O(1)."""
    if not route_codes:
        return 0
    if request_surface.get() == "external":
        return 0
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return 0
    gov = ntcapi_client.get_governor_status()
    if gov.get("cooldown_active") or float(gov.get("cooldown_remaining_seconds") or 0) > 0:
        return 0

    max_per_call = 2
    max_queue = 16
    scheduled = 0
    for rc in route_codes:
        if scheduled >= max_per_call:
            break
        clean_rc = turkish_upper(rc.strip())
        if not clean_rc or clean_rc in _route_stops_bg_inflight:
            continue
        if len(_route_stops_bg_inflight) >= max_queue or len(_route_stops_bg_tasks) >= max_queue:
            break
        if route_cache.has_route_stops_in_memory(clean_rc):
            continue

        _route_stops_bg_inflight.add(clean_rc)

        async def _worker(code: str = clean_rc) -> None:
            try:
                async with _get_route_stops_bg_sem():
                    if route_cache.has_route_stops_in_memory(code):
                        return
                    if ntcapi_client.get_governor_status().get("cooldown_active"):
                        return
                    from app.routers.routes import get_route_stops  # noqa: PLC0415

                    await asyncio.wait_for(get_route_stops(code), timeout=4.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Background route stops enrichment skipped for %s: %s", code, exc)
            finally:
                _route_stops_bg_inflight.discard(code)

        task = asyncio.create_task(_worker())
        _route_stops_bg_tasks.add(task)
        task.add_done_callback(_route_stops_bg_tasks.discard)
        scheduled += 1
    return scheduled


async def cancel_plate_enrichment_tasks() -> None:
    """Cancel and drain any pending background plate, route-name & route-stops warmer tasks."""
    tasks = list(_plate_bg_tasks) + list(_route_name_bg_tasks) + list(_route_stops_bg_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _plate_bg_tasks.clear()
    _plate_bg_inflight.clear()
    _route_name_bg_tasks.clear()
    _route_name_bg_inflight.clear()
    _route_stops_bg_tasks.clear()
    _route_stops_bg_inflight.clear()


def _harvest_ybs_buses_to_fleet(canonical: list[CanonicalArrival]) -> int:
    """Harvest valid live bus positions from ntcapi ybs stop arrivals into the fleet store."""
    harvested: list[BusPosition] = []
    seen: set[str] = set()
    for arr in canonical:
        kapino = arr.get("kapino")
        lat = arr.get("lat")
        lon = arr.get("lon")
        if not kapino or kapino in seen or lat is None or lon is None:
            continue
        # Reject null-island / out-of-Istanbul coordinates
        if not (40.5 <= lat <= 41.7 and 27.5 <= lon <= 30.0):
            continue
        seen.add(kapino)
        amenities = arr.get("amenities")
        route_code = (arr.get("route_code") or "").strip() or None
        last_seen = str(arr.get("last_seen_ts") or "").strip()
        harvested.append(
            BusPosition(
                kapino=kapino,
                plate=arr.get("plate") or get_plate_by_kapino(kapino),
                latitude=lat,
                longitude=lon,
                speed=arr.get("speed_kmh"),
                last_seen=last_seen,
                route_code=route_code,
                accessible=amenities.get("accessible") if isinstance(amenities, dict) else None,
                has_usb=amenities.get("usb") if isinstance(amenities, dict) else None,
                has_wifi=amenities.get("wifi") if isinstance(amenities, dict) else None,
                has_bicycle_rack=amenities.get("bicycle") if isinstance(amenities, dict) else None,
                is_air_conditioned=amenities.get("ac") if isinstance(amenities, dict) else None,
            )
        )
    if harvested:
        update_fleet(harvested, is_full_snapshot=False)
    return len(harvested)


def _lookup_warm_route_name(rc: str) -> str | None:
    """Resolve route display name from warm in-memory caches without upstream I/O."""
    rc_norm = turkish_upper(rc.strip())
    cached_name = cache_peek_fresh(f"routes:name:{rc_norm}")
    if not isinstance(cached_name, str) or not cached_name:
        cached_name = cache_peek_fresh(f"routes:name:{rc}")
    if isinstance(cached_name, str) and cached_name:
        return cached_name
    cached_meta = cache_peek_fresh(f"routes:meta:{rc_norm}")
    if isinstance(cached_meta, list) and cached_meta:
        first = cached_meta[0]
        raw_name = (
            first.get("direction_name")
            if isinstance(first, dict)
            else getattr(first, "direction_name", None)
        )
        cleaned = normalizers.arrivals.clean_destination(raw_name)
        if cleaned:
            return cleaned
    mem_route_name = get_route_name_in_memory(rc_norm)
    if mem_route_name:
        cleaned = normalizers.arrivals.clean_destination(mem_route_name)
        if cleaned:
            return cleaned
    cached_disk_name = route_cache.get_cached_route_name(rc_norm)
    if cached_disk_name:
        cleaned = normalizers.arrivals.clean_destination(cached_disk_name)
        if cleaned:
            return cleaned
    return None


def _reset_arrivals_force_cooldown() -> None:
    """Clear per-stop force-refresh cooldown map and bg stops inflight state (for tests)."""
    _arrivals_force_last.clear()
    for task in list(_route_stops_bg_tasks):
        if not task.done():
            task.cancel()
    _route_stops_bg_tasks.clear()
    _route_stops_bg_inflight.clear()


def _haversine_m(user_lat: float, user_lon: float, stop_lat: float, stop_lon: float) -> float:
    """Haversine distance in metres."""
    R = 6_371_000.0
    p1, p2 = _math.radians(user_lat), _math.radians(stop_lat)
    dp = p2 - p1
    dl = _math.radians(stop_lon - user_lon)
    a = _math.sin(dp / 2) ** 2 + _math.cos(p1) * _math.cos(p2) * _math.sin(dl / 2) ** 2
    return R * 2 * _math.atan2(_math.sqrt(a), _math.sqrt(max(0.0, 1 - min(1.0, a))))


async def search_stops_data(q: str) -> list[dict[str, Any]]:
    """Search stops by name or code using local memory index when warm or upstream fallback."""
    q_compact = compact_key(q)
    if not q_compact:
        return []
    q_tokens = tokenize(q)
    key = f"stops:search:{q_compact}:{'_'.join(q_tokens)}"

    async def _fetch():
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
            logger.warning(
                "search_stops upstream failed, checking stop cache: %s", type(exc).__name__
            )
            fallback = await asyncio.to_thread(stop_cache.search_stops, q)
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

    if get_stop_index_updated_at() is None or not has_stop_search_index():
        return await _fetch()

    return await cache_get_or_fetch(
        key,
        settings.cache_ttl_search,
        _fetch,
        stale_ttl=settings.cache_stale_ttl,
        jitter=True,
    )


@router.get("/search", response_model=list[StopSearchResult])
@limiter.limit("60/minute")
async def search_stops(
    request: Request,
    q: str = Query(..., min_length=2, max_length=50),
):
    """Search for stops by name or code with Turkish/space/hyphen normalization.

    Returns a relevance-ranked list of matching stops. Minimum query length is 2 characters.
    """
    return await search_stops_data(q)


async def fetch_nearby_stops_data(
    lat: float,
    lon: float,
    radius: float = 500.0,
    limit: int = 15,
) -> list[Any]:
    """Find nearby stops using warm local Haversine index or cached cold-start NTCAPI lookup."""
    from app.deps import get_nearby_stops as _get_nearby  # noqa: PLC0415
    from app.deps import get_stop_index_updated_at  # noqa: PLC0415

    # ── primary: full in-memory spatial grid index (<0.5 ms, zero ntcapi traffic) ──
    if has_stop_search_index():
        return _get_nearby(lat, lon, radius)[:limit]

    # ── cold-start fallback: exact-coordinate cached ntcapi mainGetBusStopNearby ──
    session = get_session()
    cache_key = f"stops:nearby:{lat:.6f}:{lon:.6f}:{radius:.1f}"

    async def _fetch_nearby_ntcapi() -> list[dict[str, Any]]:
        try:
            raw_stops = await ntcapi_client.get_nearby_stops(lat, lon, radius / 1000.0, session)
        except ExternalNtcApiBudgetError:
            raise
        except NtcApiError as exc:
            logger.warning(
                "ntcapi nearby stops failed during cold start: %s",
                type(exc).__name__,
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


@router.get("/nearby", response_model=list[NearbyStop])
@limiter.limit("240/minute")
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
    return await fetch_nearby_stops_data(lat, lon, radius=radius, limit=limit)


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


async def fetch_stop_arrivals_data(
    dcode: str,
    *,
    via: str | None = None,
    force: bool = False,
    bundle_fast: bool = False,
) -> list[Arrival]:
    """Fetch live bus arrivals for stop *dcode* with optional *via* filter and cooldown-guarded force.

    When *bundle_fast* is True (Home bundle hydration), synchronous destination SOAP lookups and
    synchronous `get_bus_location` plate enrichment are kept off the critical path: warm RAM caches
    are used immediately and missing plates are queued to the bounded background plate warmer.
    Full canonical stop arrivals and harvested YBS fleet positions are still cached completely so
    follow-up StopPage reads hit warm RAM cache in ~1-3 ms.
    """
    dcode = dcode.strip()
    key = f"stops:arrivals:{dcode}" + (f":via:{via}" if via else "")

    async def _fetch():
        session = get_session()
        arrivals_data = []
        ntcapi_failed = False

        try:
            raw_items = await ntcapi_client.get_stop_arrivals(dcode, session)
            canonical = [normalizers.arrivals.from_ntcapi_ybs(r) for r in raw_items]

            # Zero-waste harvesting: feed valid live bus positions from ybs into the fleet store
            _harvest_ybs_buses_to_fleet(canonical)

            # Prefer cached directional variant direction_name before falling back to static route_names.
            for a in canonical:
                dest = a.get("destination")
                if not dest or normalizers.arrivals.is_destination_incomplete(dest):
                    var_dir_name = route_cache.get_cached_variant_direction_name(
                        a.get("route_variant")
                    )
                    if var_dir_name:
                        cleaned_var = normalizers.arrivals.clean_destination(var_dir_name)
                        if cleaned_var and not normalizers.arrivals.is_destination_incomplete(
                            cleaned_var
                        ):
                            a["destination"] = cleaned_var
                            a["destination_is_directional"] = True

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
            unresolved_routes: list[str] = []
            for rc in missing_routes:
                warm = _lookup_warm_route_name(rc)
                if warm:
                    route_names[rc] = warm
                else:
                    unresolved_routes.append(rc)

            if unresolved_routes and bundle_fast:
                _enqueue_route_name_enrichment(unresolved_routes)
            elif unresolved_routes and not bundle_fast:
                client = IettClient(session)

                async def _resolve_route(rc: str):
                    rc_norm = turkish_upper(rc.strip())

                    async def _fetch_name() -> str:
                        res = await client.search_routes(rc)
                        for r in res:
                            if turkish_upper(r.hat_kodu) == rc_norm:
                                cleaned = normalizers.arrivals.clean_destination(r.name)
                                if cleaned:
                                    return cleaned
                        raise SkipCache("")

                    try:
                        name: str = await cache_get_or_fetch(
                            f"routes:name:{rc_norm}",
                            86400,
                            _fetch_name,
                            stale_ttl=settings.cache_stale_ttl,
                            jitter=True,
                        )
                        route_names[rc] = name
                    except Exception as e:
                        logger.warning("Failed to fetch route name for %s: %s", rc, e)

                await asyncio.gather(*[_resolve_route(rc) for rc in unresolved_routes])

            if route_names:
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
                            a["destination_is_directional"] = False

            missing_plates = [
                k
                for a in canonical
                if (k := a.get("kapino")) and not a.get("plate") and not get_plate_by_kapino(k)
            ]

            if missing_plates and request_surface.get() == "pwa":
                max_enrich = max(0, int(settings.arrivals_plate_enrichment_max))
                unique_missing = sorted(set(missing_plates))[:max_enrich]
                if unique_missing:
                    if bundle_fast:
                        _enqueue_plate_enrichment(unique_missing)
                    else:

                        async def _resolve_plate(k: str) -> None:
                            try:
                                loc = await asyncio.wait_for(
                                    ntcapi_client.get_bus_location(k, session), timeout=1.5
                                )
                                if loc and loc.get("plate"):
                                    record_plate_mapping(k, loc["plate"])
                            except Exception as exc:
                                logger.debug("Failed to resolve plate for %s: %s", k, exc)

                        await asyncio.gather(
                            *[_resolve_plate(k) for k in unique_missing], return_exceptions=True
                        )

            for a in canonical:
                k = a.get("kapino")
                if not a.get("plate") and k:
                    pl = get_plate_by_kapino(k)
                    if pl:
                        a["plate"] = pl

            def _sort_by_eta(arr: CanonicalArrival) -> int:
                eta = arr.get("eta_minutes")
                return eta if eta is not None else 9999

            canonical.sort(key=_sort_by_eta)
            arrivals_data = list(canonical)
        except ExternalNtcApiBudgetError:
            raise
        except NtcApiError as exc:
            ntcapi_failed = True
            logger.warning("ntcapi arrivals failed for %s, falling back to HTML: %s", dcode, exc)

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
            arrivals_data = [
                normalizers.arrivals.from_iett_html(a.model_dump()) for a in iett_arrivals
            ]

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

    # Repair any incomplete destination cached during a bundle_fast pass when serving
    # full StopPage reads (using warm RAM routes:name / routes:meta / fleet cache with 0 network I/O),
    # and strip any still-residual leading/trailing hyphens only at final output construction.
    result = []
    cold_depar_routes: list[str] = []
    seen_cold_depar: set[str] = set()
    can_bg_warm = not bundle_fast and request_surface.get() == "pwa"
    for a in arrivals_data:
        kapino = a.get("kapino")
        plate = a.get("plate") or (get_plate_by_kapino(kapino) if kapino else None)
        dest = a.get("destination")
        dest_is_dir = a.get("destination_is_directional")
        rc = a.get("route_code")
        route_variant = a.get("route_variant")
        if not dest or normalizers.arrivals.is_destination_incomplete(dest):
            var_dir_name = route_cache.get_cached_variant_direction_name(route_variant)
            if var_dir_name:
                cleaned_var = normalizers.arrivals.clean_destination(var_dir_name)
                if cleaned_var and not normalizers.arrivals.is_destination_incomplete(cleaned_var):
                    dest = cleaned_var
                    dest_is_dir = True
            if rc and (not dest or normalizers.arrivals.is_destination_incomplete(dest)):
                warm_dest = _lookup_warm_route_name(str(rc))
                if warm_dest:
                    dest = warm_dest
                    dest_is_dir = False
        if dest and normalizers.arrivals.is_destination_incomplete(dest):
            dest = re.sub(r"^[\s-]+|[\s-]+$", "", str(dest)).strip()
            dest_is_dir = False
        is_true_depar = route_cache.classify_true_depar(
            route_variant,
            hat_kodu=str(rc) if rc else None,
        )
        if can_bg_warm and rc and route_variant:
            v_str = str(route_variant).strip()
            rc_str = str(rc).strip()
            rc_norm = turkish_upper(rc_str)
            if (
                v_str
                and rc_norm
                and rc_norm not in seen_cold_depar
                and not route_cache._is_canonical_variant(v_str.upper())
                and not route_cache.has_route_stops_in_memory(rc_norm)
            ):
                seen_cold_depar.add(rc_norm)
                cold_depar_routes.append(rc_norm)
        result.append(
            Arrival.model_validate(
                {
                    **a,
                    "plate": plate,
                    "destination": dest or "",
                    "destination_is_directional": dest_is_dir,
                    "is_true_depar": is_true_depar,
                }
            )
        )
    if cold_depar_routes:
        _enqueue_route_stops_enrichment(cold_depar_routes)
    return result


@router.get("/{dcode}/arrivals", response_model=list[Arrival])
@limiter.limit("600/minute")
async def get_arrivals(
    request: Request,
    dcode: str = Path(..., pattern=r"^\d{4,10}$"),
    via: str | None = Query(default=None, pattern=r"^\d{4,10}$"),
    force: bool = Query(
        default=False,
        description="Bypass fresh cache and fetch live arrivals from IETT (subject to per-stop cooldown).",
    ),
):
    """Get live bus arrivals (ETAs) for a specific stop.

    Fetches real-time estimated arrival times for all buses approaching the stop.
    Optionally, you can filter the arrivals by passing a `via` stop code to only see buses
    that will eventually pass through that destination stop.

    - Primary source: NTCAPI (includes door numbers `kapino` and live coordinates).
    - Fallback: Legacy IETT HTML endpoint (no coordinates, basic ETAs only).
    """
    return await fetch_stop_arrivals_data(dcode, via=via, force=force)


async def get_routes_at_stop(dcode: str) -> list[str]:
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

    return await cache_get_or_fetch(
        key,
        settings.cache_ttl_search,
        _fetch,
        stale_ttl=settings.cache_stale_ttl,
        jitter=True,
    )


@router.get("/{dcode}/routes", response_model=list[str])
@limiter.limit("600/minute")
async def get_routes_at_stop_endpoint(
    request: Request,
    dcode: str = Path(..., pattern=r"^\d{4,10}$"),
) -> list[str]:
    return await get_routes_at_stop(dcode)


async def fetch_stop_detail_data(dcode: str) -> dict[str, Any]:
    """Fetch cached stop detail dict (reused by /v1/stops/{dcode}, /v1/home/bundle, and MCP)."""
    dcode = dcode.strip()
    key = f"stops:detail:{dcode}"

    async def _fetch() -> dict[str, Any]:
        cached_stop = get_stop_info_by_code(dcode)
        # Fast path from warm 15k in-memory stop catalogue (0 upstream HTML scrape calls)
        if (
            cached_stop
            and cached_stop.get("stop_name")
            and cached_stop.get("latitude") not in (None, 0.0)
            and cached_stop.get("longitude") not in (None, 0.0)
        ):
            return {
                "dcode": dcode,
                "name": cached_stop["stop_name"],
                "latitude": cached_stop["latitude"],
                "longitude": cached_stop["longitude"],
                "direction": cached_stop.get("direction"),
                "district": cached_stop.get("district"),
            }

        client = IettClient(get_session())
        try:
            detail = await client.get_stop_detail(dcode)
        except IettApiError as exc:
            logger.warning("get_stop_detail upstream failed for %s, checking cache: %s", dcode, exc)
            active_cache = cached_stop or await asyncio.to_thread(stop_cache.get_stop, dcode)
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
            active_cache = cached_stop or await asyncio.to_thread(stop_cache.get_stop, dcode)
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
        active_cache = cached_stop or await asyncio.to_thread(stop_cache.get_stop, dcode)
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

    return await cache_get_or_fetch(
        key,
        settings.cache_ttl_stops,
        _fetch,
        stale_ttl=settings.cache_stale_ttl,
        jitter=True,
    )


@router.get("/{dcode}", response_model=StopDetail)
@limiter.limit("1200/minute")
async def get_stop_detail(
    request: Request,
    dcode: str = Path(..., pattern=r"^\d{4,10}$"),
) -> StopDetail:
    """Get basic details for a specific stop."""
    detail_data = await fetch_stop_detail_data(dcode)
    return StopDetail.model_validate(detail_data)


async def fetch_stop_announcements_envelope(
    dcode: str,
    response: Response | None = None,
) -> StopAnnouncementsEnvelope:
    """Fetch merged route disruptions and stop-level traffic notices with degradation envelope."""
    dcode = dcode.strip()
    key = f"stops:announcements:{dcode}"

    async def _fetch() -> list[dict[str, Any]]:
        from app.routers.routes import fetch_filtered_announcements
        from app.services.mobiett_client import MobiettClient

        session = get_session()
        mobiett_client = MobiettClient(session)

        async def _fetch_global_anns() -> tuple[bool, list[dict[str, Any]]]:
            routes_ok = True
            try:
                route_codes = await asyncio.wait_for(get_routes_at_stop(dcode), timeout=2.5)
            except HTTPException as exc:
                logger.warning(f"Failed to fetch routes for stop {dcode}: {exc.detail}")
                route_codes = []
                routes_ok = False
            except Exception as exc:
                logger.warning(f"Unexpected error fetching routes for stop {dcode}: {exc}")
                route_codes = []
                routes_ok = False

            try:
                filtered = await asyncio.wait_for(
                    fetch_filtered_announcements(set(route_codes)), timeout=2.5
                )
                return routes_ok, filtered if isinstance(filtered, list) else []
            except Exception as e:
                logger.warning(f"Global announcements failed for stop {dcode}: {e}")
                return False, []

        global_result, stop_result = await asyncio.gather(
            _fetch_global_anns(),
            mobiett_client.get_stop_announcements(dcode),
            return_exceptions=True,
        )

        for res in (global_result, stop_result):
            if isinstance(res, BaseException) and not isinstance(res, Exception):
                raise res

        if isinstance(stop_result, ExternalNtcApiBudgetError):
            raise stop_result

        if isinstance(global_result, tuple):
            global_ok, global_list = global_result
        else:
            logger.warning(f"Global announcements task failed for stop {dcode}: {global_result}")
            global_ok, global_list = False, []

        if isinstance(stop_result, Exception):
            logger.warning(f"Mobiett stop announcements failed for stop {dcode}: {stop_result}")
            stop_ok, stop_list = False, []
        else:
            stop_ok = True
            stop_list = stop_result if isinstance(stop_result, list) else []

        if not global_ok and not stop_ok:
            raise HTTPException(502, detail="Durak duyuruları alınamadı.")

        combined: list[dict[str, Any]] = []
        seen = set()

        for ann in global_list:
            if not isinstance(ann, dict):
                continue
            msg = (ann.get("message") or "").strip()
            route_code = (ann.get("route_code") or "").strip().upper()
            key_tuple = (route_code, msg)
            if msg and key_tuple not in seen:
                ann_copy = dict(ann)
                ann_copy["route_code"] = route_code
                combined.append(ann_copy)
                seen.add(key_tuple)

        for ann in stop_list:
            if not isinstance(ann, dict):
                continue
            msg = (ann.get("BILGI") or "").strip()
            route_code = (ann.get("HAT") or "").strip().upper()
            key_tuple = (route_code, msg)
            if msg and key_tuple not in seen:
                combined.append(
                    {
                        "route_code": route_code,
                        "route_name": "",
                        "type": "Trafik",
                        "updated_at": "",
                        "message": msg,
                    }
                )
                seen.add(key_tuple)

        failed_sources: list[Literal["global", "stop"]] = []
        if not global_ok:
            failed_sources.append("global")
        if not stop_ok:
            failed_sources.append("stop")

        if failed_sources:
            raise SkipCache(
                {
                    "_degraded": True,
                    "failed_sources": failed_sources,
                    "items": combined,
                }
            )

        return combined

    announcements_result: Any = await cache_get_or_fetch(
        key, 300, _fetch, stale_ttl=settings.cache_stale_ttl, jitter=True
    )
    if isinstance(announcements_result, dict) and announcements_result.get("_degraded"):
        if response is not None:
            response.headers["X-IETT-Announcements-Degraded"] = "true"
        announcements_data = announcements_result["items"]
        failed_sources_out: list[Literal["global", "stop"]] = list(
            announcements_result.get("failed_sources") or []
        )
        return StopAnnouncementsEnvelope(
            items=[Announcement.model_validate(a) for a in announcements_data],
            degraded=True,
            failed_sources=failed_sources_out,
        )
    return StopAnnouncementsEnvelope(
        items=[Announcement.model_validate(a) for a in announcements_result],
        degraded=False,
        failed_sources=[],
    )


async def fetch_stop_announcements_data(
    dcode: str,
    response: Response | None = None,
) -> list[Announcement]:
    """Fetch merged route disruptions and stop-level traffic notices for *dcode*."""
    env = await fetch_stop_announcements_envelope(dcode, response=response)
    return env.items


@router.get("/{dcode}/announcements", response_model=list[Announcement] | StopAnnouncementsEnvelope)
@limiter.limit("600/minute")
async def get_stop_announcements(
    request: Request,
    response: Response,
    dcode: str = Path(..., pattern=r"^\d{4,10}$"),
    envelope: bool = Query(
        False,
        description="When true, wrap announcements in {items, degraded, failed_sources} JSON envelope.",
    ),
) -> list[Announcement] | StopAnnouncementsEnvelope:
    """Live traffic and route announcements for a specific stop.

    This endpoint gives you all alerts that might affect a passenger waiting at this stop.

    **Merged Sources:**
      1) **Route Disruptions:** Global route disruptions for **all routes** passing through this stop.
      2) **Stop Traffic:** Stop-specific real-time traffic/congestion notices (e.g., "TRAFİK YOĞUNLUĞU").
    """
    env = await fetch_stop_announcements_envelope(dcode, response=response)
    if envelope:
        return env
    return env.items


def _has_stop_info_fields(info: dict[str, Any] | None) -> bool:
    return bool(
        info
        and (
            info.get("ilce") is not None
            or info.get("fiziki_durum") is not None
            or info.get("akilli_durak") is not None
        )
    )


def _build_stop_cache_info(
    *,
    ts: float | None,
    source: str,
    dcode: str,
) -> CacheInfo:
    now = time.time()
    cached_at = (
        datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()
        if ts is not None
        else None
    )
    age_seconds = max(0, int(now - ts)) if ts is not None else None
    cooldown_rem = refresh_guard.get_entity_cooldown_remaining(f"stop:{dcode}")
    return CacheInfo(
        cached_at=cached_at,
        age_seconds=age_seconds,
        source=cast(Any, source),
        refresh_cooldown_remaining_s=cooldown_rem,
    )


async def _fetch_stop_info_upstream(
    dcode: str,
) -> tuple[dict[str, Any] | None, IettApiError | None]:
    """Fetch stop info from Tier 1 (HTML) -> Tier 2 (SOAP) without falling back to disk."""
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
            soap_info = await call_optional_async(client, "get_stop_info_soap", dcode, timeout=5.0)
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

    return info, scrape_exc


@router.get("/{dcode}/info", response_model=StopInfo)
@limiter.limit("600/minute")
async def get_stop_info(
    request: Request,
    dcode: str = Path(..., pattern=r"^\d{4,10}$"),
):
    """Fetch stop metadata with 3-tier fallback (StationDetail HTML -> GetDurak_json SOAP -> stop_cache)."""
    dcode = dcode.strip()
    key = f"stop:info:{dcode}"
    fetch_state: dict[str, Any] = {"succeeded": False, "source": "live", "ts": None}

    async def _fetch():
        info, scrape_exc = await _fetch_stop_info_upstream(dcode)

        if _has_stop_info_fields(info):
            assert info is not None
            record_stops_batch([info])
            fetch_state["source"] = "live"
            fetch_state["ts"] = time.time()
            fetch_state["succeeded"] = True
            return info

        # Tier 3: Local SQLite / memory stop_cache fallback
        cached = await asyncio.to_thread(stop_cache.get_stop, dcode)
        mem = get_stop_info_by_code(dcode)
        if cached or mem:
            src_mem = mem or {}
            src_db = cached or {}
            cache_info_payload = {
                "dcode": dcode,
                "ilce": src_db.get("district") or src_mem.get("district"),
                "fiziki_durum": src_db.get("fiziki_durum") or src_mem.get("fiziki_durum"),
                "akilli_durak": (
                    src_db.get("akilli_durak")
                    if src_db.get("akilli_durak") is not None
                    else src_mem.get("akilli_durak")
                ),
            }
            if _has_stop_info_fields(cache_info_payload):
                fetch_state["source"] = "disk" if cached else "memory"
                raw_ts = src_db.get("updated_at")
                fetch_state["ts"] = float(raw_ts) if raw_ts is not None else time.time()
                fetch_state["succeeded"] = True
                # Avoid locking partial/degraded fallback rows into the 24 h cache.
                if (
                    cache_info_payload["fiziki_durum"] is None
                    or cache_info_payload["akilli_durak"] is None
                ):
                    raise SkipCache(cache_info_payload)
                return cache_info_payload

        if info is not None:
            fetch_state["source"] = "live"
            fetch_state["ts"] = time.time()
            fetch_state["succeeded"] = True
            return info
        raise HTTPException(502, detail="Durak bilgi servisine ulaşılamadı.") from scrape_exc

    data = await cache_get_or_fetch(
        key,
        86400,  # 24 hours
        _fetch,
        stale_ttl=86400 * 2,
    )
    if fetch_state["succeeded"]:
        source = fetch_state["source"]
        ts = fetch_state["ts"]
    else:
        source = "memory"
        ts = cache_peek_created_at(key)
        if ts is None:
            cached_row = await asyncio.to_thread(stop_cache.get_stop, dcode)
            if cached_row and cached_row.get("updated_at") is not None:
                ts = float(cached_row["updated_at"])
                source = "disk"

    cache_meta = _build_stop_cache_info(ts=ts, source=source, dcode=dcode)
    return {**data, "cache_info": cache_meta}


async def invalidate_and_refresh_stop(dcode: str) -> dict[str, Any]:
    """Atomically invalidate RAM caches for *dcode*, fetch fresh upstream data, and update stops.db + deps.

    Requires both stop physical info and stop detail to refresh cleanly from upstream before
    committing ``stops.db`` updates or reporting ``refreshed``.
    """
    dcode = dcode.strip()

    for ram_key in (
        f"stop:info:{dcode}",
        f"stops:detail:{dcode}",
        f"stops:routes:{dcode}",
        f"stops:announcements:{dcode}",
    ):
        await cache_delete(ram_key)

    last_exc: Exception | None = None
    fresh_info: dict[str, Any] | None = None
    fresh_detail: dict[str, Any] | None = None
    fresh_routes: list[str] | None = None

    info, scrape_exc = await _fetch_stop_info_upstream(dcode)
    if scrape_exc is not None:
        last_exc = scrape_exc
    if _has_stop_info_fields(info):
        assert info is not None
        fresh_info = info

    client = IettClient(get_session())
    try:
        detail = await client.get_stop_detail(dcode)
        if detail is not None:
            fresh_detail = detail.model_dump()
    except Exception as exc:
        last_exc = exc
        logger.warning("Stop force-refresh detail failed for %s: %s", dcode, exc)

    if fresh_info is None or fresh_detail is None:
        raise HTTPException(
            status_code=502,
            detail="Durak önbelleği upstream servislerden tam olarak yenilenemedi.",
        ) from last_exc

    await cache_set(f"stop:info:{dcode}", fresh_info, 86400, stale_ttl=86400 * 2)
    await cache_set(
        f"stops:detail:{dcode}",
        fresh_detail,
        settings.cache_ttl_stops,
        stale_ttl=settings.cache_stale_ttl,
    )

    try:
        route_codes = await client.get_routes_at_stop(dcode)
        if isinstance(route_codes, list):
            fresh_routes = sorted(route_codes)
            await cache_set(
                f"stops:routes:{dcode}",
                fresh_routes,
                settings.cache_ttl_search,
                stale_ttl=settings.cache_stale_ttl,
            )
    except Exception as exc:
        logger.debug("Stop force-refresh routes skipped for %s: %s", dcode, exc)

    merged: dict[str, Any] = {"stop_code": dcode}
    if fresh_detail:
        merged.update(fresh_detail)
    if fresh_info:
        for k, v in fresh_info.items():
            if v is not None:
                merged[k] = v
    if not merged.get("stop_name") and not merged.get("name"):
        existing_mem = get_stop_info_by_code(dcode)
        if existing_mem and existing_mem.get("stop_name"):
            merged["stop_name"] = existing_mem["stop_name"]

    await drain_pending_stop_persistence()
    await asyncio.to_thread(stop_cache.upsert_stops_batch, [merged])
    record_stops_batch([merged], persist=False, force_update=True)

    return {
        "info": fresh_info,
        "detail": fresh_detail,
        "routes": fresh_routes,
    }


def _raise_stop_governor_cooldown_503() -> None:
    gov = ntcapi_client.get_governor_status()
    if gov.get("cooldown_active"):
        rem = gov.get("cooldown_remaining_seconds")
        retry_s = max(
            1,
            _math.ceil(float(rem if rem is not None else settings.ntcapi_ban_cooldown_seconds)),
        )
        raise HTTPException(
            status_code=503,
            detail="Upstream servis geçici soğuma modunda; lütfen daha sonra tekrar deneyin.",
            headers={"Retry-After": str(retry_s)},
        )


@router.post("/{dcode}/cache/refresh", response_model=CacheRefreshResponse)
@limiter.shared_limit("3/minute", scope="cache_force_refresh")
async def refresh_stop_cache(
    request: Request,
    dcode: str = Path(..., pattern=r"^\d{4,10}$"),
):
    """PWA-only force-refresh for a stop's cached info, detail, and routes (shared 3/min burst, 20/hr IP, 300s entity cooldown)."""
    dcode = dcode.strip()
    _raise_stop_governor_cooldown_503()

    entity_key = f"stop:{dcode}"
    client_ip = get_trusted_client_ip(request)
    async with refresh_guard.get_entity_lock(entity_key):
        allowed, retry_after, detail_msg, res_token = refresh_guard.reserve_force_refresh(
            entity_key, client_ip
        )
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={"detail": detail_msg, "retry_after_seconds": retry_after},
                headers={"Retry-After": str(retry_after)},
            )

        try:
            _raise_stop_governor_cooldown_503()
            await invalidate_and_refresh_stop(dcode)
        except BaseException:
            refresh_guard.release_force_refresh_reservation(client_ip, res_token)
            raise

        refresh_guard.commit_force_refresh_reservation(entity_key, client_ip, res_token)
        now = time.time()
        cache_meta = _build_stop_cache_info(ts=now, source="live", dcode=dcode)
        return CacheRefreshResponse(status="refreshed", cache_info=cache_meta)
