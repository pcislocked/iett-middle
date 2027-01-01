"""Routes router — /v1/routes"""

from __future__ import annotations

import asyncio
import datetime
import logging
import math
import time
from typing import Any, cast

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from fastapi.responses import JSONResponse

from app.config import settings
from app.deps import (
    drain_pending_stop_persistence,
    get_session,
    get_trusted_client_ip,
    limiter,
    record_stops_batch,
    update_route_name_in_memory,
)
from app.models.bus import BusPosition
from app.models.route import (
    Announcement,
    CacheInfo,
    CacheRefreshResponse,
    RouteInfo,
    RouteMetadata,
    RouteSearchResult,
    ScheduledDeparture,
)
from app.models.stop import RouteStop
from app.services import normalizers, ntcapi_client, refresh_guard, route_cache, stop_cache
from app.services.cache import (
    SkipCache,
    cache_delete,
    cache_delete_prefix,
    cache_get_or_fetch,
    cache_peek_created_at,
    cache_set,
)
from app.services.iett_client import IettApiError, IettClient
from app.services.mobiett_client import MobiettClient
from app.services.ntcapi_client import ExternalNtcApiBudgetError, NtcApiError
from app.utils.http import call_optional_async
from app.utils.search_normalize import (
    compact_key,
    extract_search_keys,
    route_query_variants,
    score_match,
    tokenize,
    turkish_upper,
)

logger = logging.getLogger(__name__)

router = APIRouter()

ROUTE_CODE_PATTERN = r"^[A-Za-z0-9ÇĞİÖŞÜçğıöşü_ -]+$"

_CATALOG_FAIL_COOLDOWN_S = 60.0
_catalog_fail_until: float = 0.0
_catalog_index_source: list[dict[str, str]] | None = None
_catalog_indexed: list[tuple[dict[str, str], str, str, list[str]]] = []


def _normalize_hat_kodu(hat_kodu: str) -> str:
    """Normalize route code to uppercase preserving Turkish characters."""
    return turkish_upper(hat_kodu.strip())


def _is_valid_coord(lat: Any, lon: Any) -> bool:
    """Return True when both coordinates are finite non-zero floats."""
    if lat is None or lon is None or isinstance(lat, bool) or isinstance(lon, bool):
        return False
    try:
        f_lat = float(lat)
        f_lon = float(lon)
    except (TypeError, ValueError):
        return False
    return math.isfinite(f_lat) and math.isfinite(f_lon) and f_lat != 0.0 and f_lon != 0.0


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Straight-line Haversine distance in metres."""
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - min(1.0, a))))


def _get_indexed_catalog(
    catalog: list[dict[str, str]],
) -> list[tuple[dict[str, str], str, str, list[str]]]:
    """Return pre-computed search keys for the current cached catalog object."""
    global _catalog_index_source, _catalog_indexed  # noqa: PLW0603
    if catalog is not _catalog_index_source:
        _catalog_indexed = [
            (item, *extract_search_keys(item.get("hat_kodu", ""), item.get("name", "")))
            for item in catalog
        ]
        _catalog_index_source = catalog
    return _catalog_indexed


async def _get_route_catalog(client: IettClient) -> list[dict[str, str]]:
    """Return cached full route catalog (~850 routes), or empty list if unavailable."""
    global _catalog_fail_until  # noqa: PLW0603
    get_all = getattr(client, "get_all_routes", None)
    if not asyncio.iscoroutinefunction(get_all):
        return []
    now = time.monotonic()
    if now < _catalog_fail_until:
        return []

    async def _fetch_catalog() -> list[dict[str, str]]:
        try:
            disk_fresh = await asyncio.to_thread(
                route_cache.get_catalog,
                max_age_seconds=float(settings.route_cache_ttl_seconds),
            )
            if disk_fresh:
                return disk_fresh
        except Exception as exc:
            logger.debug("route_cache catalog read failed: %s", exc)

        try:
            items = await get_all()
        except ExternalNtcApiBudgetError:
            raise
        except Exception:
            try:
                disk_stale = await asyncio.to_thread(route_cache.get_catalog, max_age_seconds=None)
                if disk_stale:
                    raise SkipCache(disk_stale)
            except SkipCache:
                raise
            except Exception as disk_exc:
                logger.debug("route_cache stale catalog fallback failed: %s", disk_exc)
            raise

        if not isinstance(items, list) or not items:
            try:
                disk_stale = await asyncio.to_thread(route_cache.get_catalog, max_age_seconds=None)
                if disk_stale:
                    raise SkipCache(disk_stale)
            except SkipCache:
                raise
            except Exception as disk_exc:
                logger.debug("route_cache stale catalog fallback failed: %s", disk_exc)
            raise SkipCache([])

        dumped = [r.model_dump() for r in items]
        try:
            await asyncio.to_thread(route_cache.upsert_catalog, dumped)
        except Exception as exc:
            logger.debug("route_cache catalog persist failed: %s", exc)
        return dumped

    try:
        catalog = await cache_get_or_fetch(
            "routes:catalog",
            86400,
            _fetch_catalog,
            stale_ttl=604800,
            jitter=False,
        )
        if isinstance(catalog, list) and catalog:
            _catalog_fail_until = 0.0
            return catalog
        _catalog_fail_until = time.monotonic() + _CATALOG_FAIL_COOLDOWN_S
        return []
    except ExternalNtcApiBudgetError:
        raise
    except Exception as exc:
        _catalog_fail_until = time.monotonic() + _CATALOG_FAIL_COOLDOWN_S
        logger.warning("Failed to fetch route catalog for normalized search: %s", exc)
        return []


_cardinality_warn_last: float | None = None
_cardinality_warn_suppressed: int = 0


def _log_cardinality_rejection(hat_kodu: str, client_key: str) -> None:
    """Rate-limit distinct-route 429 warning logs to prevent log flooding."""
    global _cardinality_warn_last, _cardinality_warn_suppressed  # noqa: PLW0603
    now = time.monotonic()
    interval = max(0.0, float(settings.rate_limit_log_interval_seconds))
    if (
        _cardinality_warn_last is not None
        and interval > 0
        and (now - _cardinality_warn_last) < interval
    ):
        _cardinality_warn_suppressed += 1
        return
    suppressed = _cardinality_warn_suppressed
    _cardinality_warn_suppressed = 0
    _cardinality_warn_last = now
    suffix = f" (+{suppressed} suppressed)" if suppressed else ""
    logger.warning(
        "[RateLimit] Distinct-route cardinality exceeded on /v1/routes/%s/buses for %s%s",
        hat_kodu,
        client_key,
        suffix,
    )


async def search_routes_data(q: str) -> list[dict[str, str]]:
    """Search cached route catalog (or fallback Mobiett) with Turkish/hyphen normalization."""
    q_compact = compact_key(q)
    if not q_compact:
        return []
    q_tokens = tokenize(q)
    key = f"routes:search:{q_compact}:{'_'.join(q_tokens)}"

    async def _fetch():
        client = IettClient(get_session())

        # Primary: filter full cached route catalog in memory (<1ms, full Turkish/hyphen/token matching)
        catalog = await _get_route_catalog(client)
        if catalog:
            scored: list[tuple[tuple[int, int, str, str], dict[str, str]]] = []
            for item, c_code, c_name, htoks in _get_indexed_catalog(catalog):
                rank = score_match(
                    q,
                    item.get("hat_kodu", ""),
                    item.get("name", ""),
                    c_code=c_code,
                    c_name=c_name,
                    hay_tokens=htoks,
                    q_compact=q_compact,
                    q_tokens=q_tokens,
                )
                if rank is not None:
                    scored.append((rank, item))
            scored.sort(key=lambda pair: pair[0])
            return [item for _, item in scored[:50]]

        # Fallback: direct Mobiett search with Turkish-upper + hyphenated code variants
        merged: dict[str, dict[str, str]] = {}
        last_exc: IettApiError | None = None
        for variant in route_query_variants(q):
            try:
                results = await client.search_routes(variant)
                for r in results:
                    if r.hat_kodu not in merged:
                        merged[r.hat_kodu] = r.model_dump()
                if merged:
                    break
            except IettApiError as exc:
                last_exc = exc

        if not merged and last_exc is not None:
            logger.warning("search_routes upstream failed: %s", type(last_exc).__name__)
            raise HTTPException(502, detail="Hat arama servisine ulaşılamadı.") from last_exc

        fallback_items = list(merged.values())
        scored_fb: list[tuple[tuple[int, int, str, str], dict[str, str]]] = []
        for item in fallback_items:
            rank = score_match(
                q,
                item.get("hat_kodu", ""),
                item.get("name", ""),
                q_compact=q_compact,
                q_tokens=q_tokens,
            )
            scored_fb.append(
                (rank if rank is not None else (7, 999, item.get("hat_kodu", ""), ""), item)
            )
        scored_fb.sort(key=lambda pair: pair[0])
        return [item for _, item in scored_fb[:50]]

    return await cache_get_or_fetch(
        key,
        settings.cache_ttl_search,
        _fetch,
        stale_ttl=settings.cache_stale_ttl,
        jitter=True,
    )


@router.get("/search", response_model=list[RouteSearchResult])
@limiter.limit("60/minute")
async def search_routes(
    request: Request,
    q: str = Query(..., min_length=1, max_length=50),
):
    """Search for routes by code or name with Turkish, space, and hyphen normalization.

    Returns a relevance-ranked list of matching routes (e.g. 'E 58' / 'E58' -> 'E-58',
    'sabiha gokcen' / 'levent sabiha' -> 'E-3 SABİHA GÖKÇEN - LEVENT').
    """
    return await search_routes_data(q)


async def get_route_metadata(
    hat_kodu: str,
    *,
    bypass_disk: bool = False,
    allow_disk_fallback: bool = True,
    persist_disk: bool = True,
) -> list[dict]:
    """Get metadata for a specific route.

    Returns the variants and directions (Gidiş/Dönüş) for the route, including their endpoints.

    - Primary source: Persistent ``routes.db`` fresh cache (30d) / NTCAPI ``mainGetLine_basic``.
    - Fallback: IETT SOAP ``GetAllRoute`` -> stale ``routes.db`` fallback.
    """
    hat_kodu = _normalize_hat_kodu(hat_kodu)
    key = f"routes:meta:{hat_kodu}"

    async def _fetch():
        if not bypass_disk:
            try:
                disk_fresh = await asyncio.to_thread(
                    route_cache.get_route_variants,
                    hat_kodu,
                    max_age_seconds=float(settings.route_cache_ttl_seconds),
                )
                if disk_fresh:
                    return disk_fresh
            except Exception as exc:
                logger.debug("route_cache metadata read failed for %s: %s", hat_kodu, exc)

        session = get_session()
        data: list[dict] = []
        try:
            raw_meta = await ntcapi_client.get_route_metadata(hat_kodu, session)
            data = raw_meta
        except ExternalNtcApiBudgetError:
            raise
        except NtcApiError as exc:
            logger.warning(
                "ntcapi metadata failed for %s, falling back to IETT SOAP: %s",
                hat_kodu,
                exc,
            )

        if not data:
            client = IettClient(session)
            try:
                meta = await asyncio.wait_for(client.get_route_metadata(hat_kodu), timeout=3.0)
            except (IettApiError, asyncio.TimeoutError) as exc:
                if allow_disk_fallback:
                    try:
                        disk_stale = await asyncio.to_thread(
                            route_cache.get_route_variants,
                            hat_kodu,
                            max_age_seconds=None,
                        )
                        if disk_stale:
                            logger.warning(
                                "get_route_metadata upstream failed for %s (%s); serving stale routes.db",
                                hat_kodu,
                                exc,
                            )
                            raise SkipCache(disk_stale) from exc
                    except SkipCache:
                        raise
                    except Exception as disk_exc:
                        logger.debug(
                            "route_cache stale metadata fallback failed for %s: %s",
                            hat_kodu,
                            disk_exc,
                        )
                logger.warning("get_route_metadata failed for %s: %s", hat_kodu, exc)
                raise HTTPException(502, detail="Hat üst veri servisine ulaşılamadı.") from exc
            data = [m.model_dump() for m in meta]

        if data and persist_disk:
            try:
                await asyncio.to_thread(route_cache.upsert_route_variants, hat_kodu, data)
            except Exception as exc:
                logger.debug("route_cache metadata persist failed for %s: %s", hat_kodu, exc)
        return data

    return await cache_get_or_fetch(
        key,
        settings.cache_ttl_route_metadata,
        _fetch,
        stale_ttl=86400,
        jitter=True,
    )


@router.get("/{hat_kodu}", response_model=list[RouteMetadata])
@limiter.limit("60/minute")
async def get_route_metadata_endpoint(
    request: Request,
    hat_kodu: str = Path(..., min_length=1, max_length=20, pattern=ROUTE_CODE_PATTERN),
):
    return await get_route_metadata(hat_kodu)


async def fetch_route_buses_data(hat_kodu: str) -> list[Any]:
    """Fetch live GPS positions for a normalized route with 12s deadline & fallbacks."""
    hat_kodu = _normalize_hat_kodu(hat_kodu)
    from app.deps import (  # noqa: PLC0415
        ensure_fleet_fresh,
        get_buses_by_route,
    )

    session = get_session()
    key = f"routes:buses:{hat_kodu}"

    async def _fetch():
        # Enforce a single end-to-end deadline (12s) leaving >=6s headroom under
        # nginx's 18s proxy_read_timeout so fleet fallback always completes before 504.
        deadline = time.monotonic() + 12.0

        def _rem(cap: float) -> float:
            return min(cap, max(0.0, deadline - time.monotonic()))

        # ── primary: ntcapi ybs point-passing ──────────────────────────────────
        try:
            hat_id = route_cache.get_cached_hat_id(hat_kodu)
            if hat_id is None:
                meta_budget = _rem(3.0)
                if meta_budget > 0.2:
                    try:
                        raw_meta = await asyncio.wait_for(
                            get_route_metadata(hat_kodu), timeout=meta_budget
                        )
                        hat_id = next(
                            (m.get("hat_id") for m in (raw_meta or []) if m.get("hat_id")),
                            None,
                        )
                    except ExternalNtcApiBudgetError:
                        raise
                    except HTTPException as exc:
                        logger.warning(
                            "Upstream metadata API failed (HTTP %s): %s",
                            exc.status_code,
                            exc.detail,
                        )
                    except Exception as exc:
                        logger.warning("Failed to get route metadata for hat_id: %s", exc)
            ybs_budget = _rem(4.5)
            if hat_id is not None and ybs_budget > 0.2:
                buses = await asyncio.wait_for(
                    ntcapi_client.get_route_buses_ybs(hat_id, hat_kodu, session),
                    timeout=ybs_budget,
                )
                if buses:
                    from app.deps import (
                        get_plate_by_kapino,
                        get_stop_info_by_code,
                        update_fleet,
                    )

                    if any(
                        (
                            b.stop_sequence is not None
                            or b.last_stop_durak_id is not None
                            or (
                                b.route_variant
                                and not route_cache._is_canonical_variant(b.route_variant.upper())
                            )
                        )
                        for b in buses
                    ) and not route_cache.has_route_stops_in_memory(hat_kodu):
                        stops_budget = _rem(2.5)
                        if stops_budget > 0.3:
                            try:
                                await asyncio.wait_for(
                                    get_route_stops(hat_kodu),
                                    timeout=stops_budget,
                                )
                            except ExternalNtcApiBudgetError:
                                raise
                            except Exception as exc:  # noqa: BLE001
                                logger.debug(
                                    "Cold-route stop warm skipped for %s: %s",
                                    hat_kodu,
                                    exc,
                                )

                    for i, b in enumerate(buses):
                        updates: dict[str, Any] = {}
                        if not b.plate and b.kapino:
                            pl = get_plate_by_kapino(b.kapino)
                            if pl:
                                updates["plate"] = pl
                        if b.route_variant:
                            is_true_depar = route_cache.classify_true_depar(
                                b.route_variant,
                                hat_kodu=hat_kodu,
                                direction=b.direction_letter,
                            )
                            if is_true_depar is not None:
                                updates["is_true_depar"] = is_true_depar
                        if b.stop_sequence is not None or b.last_stop_durak_id is not None:
                            ctx = route_cache.resolve_bus_stop_context(
                                b.route_variant,
                                b.stop_sequence,
                                durak_id=b.last_stop_durak_id,
                                hat_kodu=hat_kodu,
                                direction=b.direction_letter,
                            )
                            if ctx is not None:
                                (
                                    stop_code,
                                    stop_name,
                                    stop_lat,
                                    stop_lon,
                                    resolved_seq,
                                    next_stop,
                                ) = ctx
                                if b.last_stop_code is None and stop_code:
                                    updates["last_stop_code"] = stop_code
                                if b.last_stop_name is None and stop_name:
                                    updates["last_stop_name"] = stop_name
                                if resolved_seq is not None and resolved_seq != b.stop_sequence:
                                    updates["stop_sequence"] = resolved_seq
                                if (stop_lat is None or stop_lon is None) and stop_code:
                                    stop_info = get_stop_info_by_code(stop_code)
                                    if stop_info:
                                        if stop_lat is None:
                                            stop_lat = stop_info.get("latitude")
                                        if stop_lon is None:
                                            stop_lon = stop_info.get("longitude")
                                if (
                                    b.last_stop_distance_m is None
                                    and _is_valid_coord(b.latitude, b.longitude)
                                    and _is_valid_coord(stop_lat, stop_lon)
                                ):
                                    updates["last_stop_distance_m"] = int(
                                        round(
                                            _haversine_m(
                                                float(b.latitude),
                                                float(b.longitude),
                                                float(stop_lat),  # type: ignore[arg-type]
                                                float(stop_lon),  # type: ignore[arg-type]
                                            )
                                        )
                                    )
                                if b.next_stop_segment_m is None and next_stop is not None:
                                    next_code, next_lat, next_lon = next_stop
                                    if (next_lat is None or next_lon is None) and next_code:
                                        next_info = get_stop_info_by_code(next_code)
                                        if next_info:
                                            if next_lat is None:
                                                next_lat = next_info.get("latitude")
                                            if next_lon is None:
                                                next_lon = next_info.get("longitude")
                                    if _is_valid_coord(stop_lat, stop_lon) and _is_valid_coord(
                                        next_lat, next_lon
                                    ):
                                        updates["next_stop_segment_m"] = int(
                                            round(
                                                _haversine_m(
                                                    float(stop_lat),  # type: ignore[arg-type]
                                                    float(stop_lon),  # type: ignore[arg-type]
                                                    float(next_lat),  # type: ignore[arg-type]
                                                    float(next_lon),  # type: ignore[arg-type]
                                                )
                                            )
                                        )
                        if updates:
                            buses[i] = b.model_copy(update=updates)
                    update_fleet(buses, is_full_snapshot=False)
                    return buses
        except ExternalNtcApiBudgetError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "ybs point-passing failed for %s, falling back to SOAP: %s",
                hat_kodu,
                exc,
            )

        # ── secondary: IETT SOAP GetHatOtoKonum ────────────────────────────────
        soap_budget = _rem(5.0)
        if soap_budget > 0.2:
            try:
                client = IettClient(session)
                buses = await asyncio.wait_for(
                    client.get_route_buses(hat_kodu, use_mobiett=False),
                    timeout=soap_budget,
                )
                if buses:
                    from app.deps import update_fleet

                    update_fleet(buses, is_full_snapshot=False)
                    return buses
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "get_route_buses SOAP failed for %s, falling back to fleet: %s",
                    hat_kodu,
                    exc,
                )

        # ── last resort: in-memory fleet ───────────────────────────────────────
        fleet_budget = _rem(2.0)
        if fleet_budget > 0.2:
            try:
                await asyncio.wait_for(ensure_fleet_fresh(), timeout=fleet_budget)
            except Exception as exc:  # noqa: BLE001
                logger.warning("ensure_fleet_fresh skipped/timed out for %s: %s", hat_kodu, exc)
        fallback_buses = get_buses_by_route(hat_kodu)
        if not fallback_buses:
            raise SkipCache(fallback_buses)
        return fallback_buses

    return await cache_get_or_fetch(
        key,
        settings.cache_ttl_route_buses,
        _fetch,
        stale_ttl=settings.cache_stale_ttl_route_buses,
        jitter=True,
    )


@router.get("/{hat_kodu}/buses", response_model=list[BusPosition])
@limiter.limit("60/minute")
async def get_route_buses(
    request: Request,
    hat_kodu: str = Path(..., min_length=1, max_length=20, pattern=ROUTE_CODE_PATTERN),
):
    """Get live GPS positions of all buses currently operating on a route.

    Returns a list of buses on the route, including their coordinates, door numbers, and next stops.

    - Primary source: NTCAPI `point-passing` (stop sequence and route_variant when available).
    - Secondary source: IETT SOAP `GetHatOtoKonum_json`.
    - Fallback: Filters the global in-memory fleet store.
    """
    hat_kodu = _normalize_hat_kodu(hat_kodu)
    from app.deps import (  # noqa: PLC0415
        check_route_buses_cardinality,
        get_real_ip,
    )

    principal = getattr(request.state, "external_principal", None)
    # External principals have canonical distinct-route admission enforced in middleware
    # across all route-scoped operations; enforce per-IP cardinality here for PWA surface.
    if principal is None:
        card_key = get_real_ip(request)
        if not check_route_buses_cardinality(card_key, hat_kodu):
            _log_cardinality_rejection(hat_kodu, card_key)
            raise HTTPException(
                status_code=429,
                detail="Too many distinct routes queried in a short window.",
                headers={"Retry-After": "60"},
            )

    return await fetch_route_buses_data(hat_kodu)


async def get_route_stops(
    hat_kodu: str,
    *,
    bypass_disk: bool = False,
    allow_disk_fallback: bool = True,
    persist_disk: bool = True,
) -> list[dict[str, Any]]:
    """Get the ordered sequence of stops for a route.

    Returns the complete list of stops for both directions (Gidiş/Dönüş) in their correct order.

    - Primary source: Persistent ``routes.db`` fresh cache (30d) / NTCAPI ``mainGetRoute``.
    - Fallback: IETT SOAP ``DurakDetay_GYY`` -> HTML ``GetStationForRoute`` -> stale ``routes.db``.
    """
    hat_kodu = _normalize_hat_kodu(hat_kodu)
    key = f"routes:stops:{hat_kodu}"

    async def _fetch():
        if not bypass_disk:
            try:
                disk_fresh = await asyncio.to_thread(
                    route_cache.get_route_stops,
                    hat_kodu,
                    max_age_seconds=float(settings.route_cache_ttl_seconds),
                )
                if disk_fresh:
                    return disk_fresh
            except Exception as exc:
                logger.debug("route_cache stops read failed for %s: %s", hat_kodu, exc)

        session = get_session()
        stops: list[RouteStop] = []
        durak_id_by_key: dict[tuple[str, str, int], int] = {}
        durak_id_by_code: dict[str, int] = {}
        try:
            raw_g, raw_d = await asyncio.gather(
                ntcapi_client.get_route_stops(hat_kodu, "G", session),
                ntcapi_client.get_route_stops(hat_kodu, "D", session),
            )
            canonical = [
                normalizers.route_stops.from_ntcapi_route_processed(r) for r in raw_g + raw_d
            ]
            for c in canonical:
                did = c.get("durak_id")
                if did is not None and did > 0:
                    rc_key = str(c.get("route_code") or hat_kodu)
                    dir_key = str(c.get("direction") or "G")
                    seq_key = int(c.get("sequence") or 0)
                    durak_id_by_key[(rc_key, dir_key, seq_key)] = did
                    scode = str(c.get("stop_code") or "")
                    if scode:
                        durak_id_by_code[scode] = did
            stops = [
                RouteStop(
                    route_code=c.get("route_code") or hat_kodu,
                    direction=c.get("direction") or "G",
                    sequence=c.get("sequence") or 0,
                    stop_code=c.get("stop_code") or "",
                    stop_name=c.get("stop_name") or "",
                    latitude=c.get("lat"),
                    longitude=c.get("lon"),
                    district=c.get("district"),
                )
                for c in canonical
            ]
        except ExternalNtcApiBudgetError:
            raise
        except NtcApiError as exc:
            logger.warning(
                "ntcapi stops failed for %s, falling back to IETT SOAP: %s",
                hat_kodu,
                exc,
            )

        has_null_coords = any(s.latitude is None or s.longitude is None for s in stops)
        if not stops or has_null_coords:
            if has_null_coords:
                logger.warning("ntcapi stops missing coords for %s, trying SOAP fallback", hat_kodu)
            client = IettClient(session)
            fallback_stops: list[RouteStop] = []
            try:
                soap_stops = await call_optional_async(
                    client, "get_route_stops_soap", hat_kodu, timeout=5.0
                )
                if soap_stops:
                    fallback_stops = soap_stops
            except (IettApiError, asyncio.TimeoutError) as exc:
                logger.warning("DurakDetay_GYY SOAP fallback failed for %s: %s", hat_kodu, exc)

            if not fallback_stops:
                try:
                    html_stops = await asyncio.wait_for(
                        client.get_route_stops(hat_kodu), timeout=5.0
                    )
                    if html_stops:
                        fallback_stops = html_stops
                except (IettApiError, asyncio.TimeoutError) as exc:
                    if not stops:
                        if allow_disk_fallback:
                            try:
                                disk_stale = await asyncio.to_thread(
                                    route_cache.get_route_stops,
                                    hat_kodu,
                                    max_age_seconds=None,
                                )
                                if disk_stale:
                                    logger.warning(
                                        "get_route_stops upstream failed for %s (%s); serving stale routes.db",
                                        hat_kodu,
                                        exc,
                                    )
                                    raise SkipCache(disk_stale) from exc
                            except SkipCache:
                                raise
                            except Exception as disk_exc:
                                logger.debug(
                                    "route_cache stale stops fallback failed for %s: %s",
                                    hat_kodu,
                                    disk_exc,
                                )
                        logger.warning("get_route_stops failed for %s: %s", hat_kodu, exc)
                        raise HTTPException(
                            502, detail="Hat durakları servisine ulaşılamadı."
                        ) from exc
                    logger.warning(
                        "SOAP/HTML fallback failed or timed out for %s, proceeding with NTCAPI stops: %s",
                        hat_kodu,
                        exc,
                    )

            if fallback_stops:
                stops = fallback_stops

        dumped = [s.model_dump() for s in stops]
        if durak_id_by_key or durak_id_by_code:
            for s in dumped:
                did = durak_id_by_key.get(
                    (
                        str(s.get("route_code") or ""),
                        str(s.get("direction") or ""),
                        int(s.get("sequence") or 0),
                    )
                )
                if did is None:
                    did = durak_id_by_code.get(str(s.get("stop_code") or ""))
                if did is not None:
                    s["durak_id"] = did
        if not dumped:
            if allow_disk_fallback:
                try:
                    disk_stale = await asyncio.to_thread(
                        route_cache.get_route_stops,
                        hat_kodu,
                        max_age_seconds=None,
                    )
                    if disk_stale:
                        raise SkipCache(disk_stale)
                except SkipCache:
                    raise
                except Exception as disk_exc:
                    logger.debug(
                        "route_cache stale stops fallback failed for %s: %s",
                        hat_kodu,
                        disk_exc,
                    )
            raise SkipCache(dumped)
        if persist_disk:
            record_stops_batch(dumped, persist=False)
            stops_to_persist = [s for s in dumped if s.get("stop_name")]
            if stops_to_persist:
                try:
                    await asyncio.to_thread(stop_cache.upsert_stops_batch, stops_to_persist)
                except Exception as exc:
                    logger.debug("stop_cache batch persist failed for %s: %s", hat_kodu, exc)
        if any(s.get("latitude") is None or s.get("longitude") is None for s in dumped):
            # Cache incomplete coord-less fallback briefly (60s) to avoid hammering a down SOAP
            # endpoint without poisoning the 24-hour route stops cache.
            await cache_set(key, dumped, ttl=60, stale_ttl=60)
            raise SkipCache(dumped)
        if persist_disk:
            try:
                await asyncio.to_thread(route_cache.upsert_route_stops, hat_kodu, dumped)
            except Exception as exc:
                logger.debug("route_cache stops persist failed for %s: %s", hat_kodu, exc)
        return dumped

    return await cache_get_or_fetch(
        key,
        settings.cache_ttl_stops,
        _fetch,
        stale_ttl=86400,
        jitter=True,
    )


@router.get("/{hat_kodu}/stops", response_model=list[RouteStop])
@limiter.limit("60/minute")
async def get_route_stops_endpoint(
    request: Request,
    hat_kodu: str = Path(..., min_length=1, max_length=20, pattern=ROUTE_CODE_PATTERN),
) -> list[dict[str, Any]]:
    return await get_route_stops(hat_kodu)


async def fetch_route_schedule_data(hat_kodu: str) -> list[dict[str, Any]]:
    """Fetch cached official timetable schedule for a route."""
    hat_kodu = _normalize_hat_kodu(hat_kodu)
    key = f"routes:schedule:{hat_kodu}"

    async def _fetch():
        session = get_session()
        data: list[dict] = []
        try:
            raw_tt = await ntcapi_client.get_timetable(hat_kodu, session)
            canonical = [normalizers.schedule.from_ntcapi_timetable(r) for r in raw_tt]
            data = [
                {
                    "route_code": c.get("route_code"),
                    "route_name": c.get("route_name") or c.get("route_code") or "",
                    "route_variant": c.get("route_variant") or "",
                    "direction": c.get("direction") or "",
                    "day_type": c.get("day_type") or "",
                    "service_type": c.get("service_type") or "",
                    "departure_time": c.get("departure_time"),
                }
                for c in canonical
                if c.get("route_code") and c.get("departure_time")
            ]
        except ExternalNtcApiBudgetError:
            raise
        except NtcApiError as exc:
            logger.warning(
                "ntcapi schedule failed for %s, falling back to IETT SOAP: %s",
                hat_kodu,
                exc,
            )

        if not data:
            client = IettClient(session)
            try:
                schedule = await client.get_route_schedule(hat_kodu)
            except IettApiError as exc:
                logger.warning("get_route_schedule failed for %s: %s", hat_kodu, exc)
                raise HTTPException(
                    502, detail="Hat sefer saatleri servisine ulaşılamadı."
                ) from exc
            raw_soap = [
                normalizers.schedule.from_iett_soap_schedule(d.model_dump()) for d in schedule
            ]
            data = [
                {
                    "route_code": str(c.get("route_code") or ""),
                    "route_name": str(c.get("route_name") or c.get("route_code") or ""),
                    "route_variant": str(c.get("route_variant") or ""),
                    "direction": str(c.get("direction") or ""),
                    "day_type": str(c.get("day_type") or ""),
                    "service_type": str(c.get("service_type") or ""),
                    "departure_time": str(c.get("departure_time") or ""),
                }
                for c in raw_soap
                if c.get("route_code") and c.get("departure_time")
            ]
        return data

    return await cache_get_or_fetch(
        key,
        settings.cache_ttl_schedule,
        _fetch,
        stale_ttl=settings.cache_stale_ttl,
        jitter=True,
    )


_ISTANBUL_TZ = datetime.timezone(datetime.timedelta(hours=3))


def _istanbul_day_type(now_tr: datetime.datetime) -> str:
    wd = now_tr.weekday()  # Mon=0 .. Sun=6
    if wd == 6:
        return "P"
    if wd == 5:
        return "C"
    return "H"


def project_schedule_lite(
    schedule: list[Any],
    *,
    now_tr: datetime.datetime | None = None,
    per_direction: int = 6,
) -> list[dict[str, Any]]:
    """Project a full cached schedule down to upcoming departures per direction for today's Istanbul day_type.

    The underlying RAM cache always stores the full multi-day timetable; this projection is only
    applied at serialization time for Home tickers and `?lite=1` callers.
    """
    if not schedule:
        return []
    now = now_tr or datetime.datetime.now(_ISTANBUL_TZ)
    day_type = _istanbul_day_type(now)
    minutes_now = now.hour * 60 + now.minute

    by_dir: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    fallback_by_dir: dict[str, list[tuple[int, dict[str, Any]]]] = {}

    for raw in schedule:
        item = raw.model_dump() if hasattr(raw, "model_dump") else dict(raw)
        if item.get("day_type") != day_type:
            continue
        direction = str(item.get("direction") or "")
        dep_time = str(item.get("departure_time") or "")
        parts = dep_time.split(":")
        if len(parts) < 2:
            continue
        try:
            dep_mins = int(parts[0]) * 60 + int(parts[1])
        except ValueError:
            continue

        slim = {
            "route_code": str(item.get("route_code") or ""),
            "route_name": "",
            "route_variant": "",
            "direction": direction,
            "day_type": day_type,
            "service_type": "",
            "departure_time": dep_time,
        }
        fallback_by_dir.setdefault(direction, []).append((dep_mins, slim))
        if dep_mins >= minutes_now:
            by_dir.setdefault(direction, []).append((dep_mins, slim))

    directions = sorted(
        set(by_dir.keys()) | set(fallback_by_dir.keys()),
        key=lambda d: (0 if d == "D" else 1 if d == "G" else 2, d),
    )

    projected: list[dict[str, Any]] = []
    for direction in directions:
        upcoming = sorted(by_dir.get(direction, []), key=lambda pair: pair[0])[:per_direction]
        if upcoming:
            projected.extend(row for _, row in upcoming)
        else:
            # Keep the last departure of the day so the UI still detects that the direction exists
            # and renders "--" instead of hiding the direction completely after service ends.
            all_rows = sorted(fallback_by_dir.get(direction, []), key=lambda pair: pair[0])
            if all_rows:
                projected.append(all_rows[-1][1])
    return projected


@router.get("/{hat_kodu}/schedule", response_model=list[ScheduledDeparture])
@limiter.limit("60/minute")
async def get_route_schedule(
    request: Request,
    hat_kodu: str = Path(..., min_length=1, max_length=20, pattern=ROUTE_CODE_PATTERN),
    lite: bool = Query(
        default=False,
        description="Return only upcoming departures per direction for today's Istanbul day type (reads from full cache).",
    ),
):
    """Get the official timetable schedule for a route.

    Returns the planned departure times from the origin stops for all day types
    (Weekdays, Saturdays, Sundays).

    - Primary source: NTCAPI timetable.
    - Fallback: IETT SOAP timetable.
    """
    full_schedule = await fetch_route_schedule_data(hat_kodu)
    if lite:
        return project_schedule_lite(full_schedule)
    return full_schedule


def fix_encoding(text: str | None) -> str | None:
    if not text:
        return text
    try:
        # If it looks like double-encoded UTF-8, decode it
        if "Ã" in text or "Ä" in text or "Å" in text or "Â" in text:
            return text.encode("latin1").decode("utf-8")
    except Exception:
        pass
    return text


async def fetch_filtered_announcements(route_list: set[str]) -> list[dict]:
    route_list = {_normalize_hat_kodu(r) for r in route_list if r.strip()}
    if not route_list:
        return []

    key = "routes:announcements:global"

    async def _fetch() -> list[dict[str, Any]]:
        client = IettClient(get_session())
        try:
            announcements = await asyncio.wait_for(client.get_announcements(), timeout=3.0)
        except (IettApiError, asyncio.TimeoutError) as exc:
            logger.warning("IETT API failed for global announcements: %s", exc)
            raise HTTPException(502, detail="İETT duyuru servisine ulaşılamadı.") from exc
        return [a.model_dump() for a in announcements]

    all_anns = await cache_get_or_fetch(
        key,
        settings.cache_ttl_announcements,
        _fetch,
        stale_ttl=settings.cache_stale_ttl,
        jitter=True,
    )

    combined = []
    for ann in all_anns:
        rc = _normalize_hat_kodu(ann.get("route_code", ""))
        if rc in route_list:
            a_dict = dict(ann)
            a_dict["title"] = fix_encoding(a_dict.get("title"))
            a_dict["message"] = fix_encoding(a_dict.get("message"))
            combined.append(a_dict)

    return combined


@router.get("/announcements/batch", response_model=list[Announcement])
@limiter.limit("40/minute")
async def get_batch_announcements(
    request: Request,
    routes: str = Query(
        ..., min_length=1, max_length=500, description="Comma-separated route codes"
    ),
):
    """Get active disruption announcements for multiple routes at once.

    Fetches global IETT SOAP Duyurular announcements and filters them to
    return only the notices that match the requested comma-separated list of
    route codes (e.g. "?routes=14M,500T").
    """
    route_list = {_normalize_hat_kodu(r) for r in routes.split(",") if r.strip()}
    return await fetch_filtered_announcements(route_list)


async def fetch_route_announcements_data(
    hat_kodu: str,
    response: Response | None = None,
) -> list[dict[str, Any]]:
    """Fetch merged route disruption and stop-level traffic announcements."""
    hat_kodu = _normalize_hat_kodu(hat_kodu)
    key = f"routes:announcements:{hat_kodu}"

    async def _fetch() -> list[dict[str, Any]]:
        route_list = {hat_kodu}

        # 1. Get global announcements for the route
        global_ok = True
        try:
            global_anns = await asyncio.wait_for(
                fetch_filtered_announcements(route_list), timeout=3.0
            )
        except Exception as exc:
            logger.warning("Failed to fetch global announcements for route %s: %s", hat_kodu, exc)
            global_anns = []
            global_ok = False

        # 2. Get stops for the route to pull stop-specific announcements
        stops = []
        stops_lookup_ok = True
        try:
            stops = await asyncio.wait_for(get_route_stops(hat_kodu), timeout=3.0)
        except ExternalNtcApiBudgetError:
            raise
        except Exception as exc:
            logger.warning("Failed to get route stops for announcements enrichment: %s", exc)
            stops_lookup_ok = False

        stops_to_check = []
        if stops:
            g_stops = [s for s in stops if s["direction"] == "G"]
            d_stops = [s for s in stops if s["direction"] == "D"]

            for stop_list in (g_stops, d_stops):
                if len(stop_list) > 1:
                    stops_to_check.extend([s["stop_code"] for s in stop_list[1:4]])

        stops_to_check = list(set(stops_to_check))

        # 3. Pull from mobiett ybs API concurrently
        stop_anns = []
        stop_any_ok = False
        stop_complete = stops_lookup_ok
        if stops_to_check:
            session = get_session()
            m_client = MobiettClient(session)

            async def _fetch_stop(dcode: str) -> tuple[bool, list[dict[str, Any]]]:
                try:
                    res = await m_client.get_stop_announcements(dcode)
                    return True, res if isinstance(res, list) else []
                except ExternalNtcApiBudgetError:
                    raise
                except Exception as exc:
                    logger.warning("Failed to fetch stop announcements for %s: %s", dcode, exc)
                    return False, []

            results = await asyncio.gather(*[_fetch_stop(code) for code in stops_to_check])
            any_stop_failed = False
            for ok, res_list in results:
                if ok:
                    stop_any_ok = True
                else:
                    any_stop_failed = True
                for item in res_list:
                    if item.get("HAT") == hat_kodu:
                        msg = fix_encoding(item.get("BILGI", ""))
                        if msg:
                            for sub_msg in msg.split(" | "):
                                sub_msg = sub_msg.strip()
                                if sub_msg:
                                    stop_anns.append(
                                        {
                                            "route_code": hat_kodu,
                                            "route_name": "",
                                            "type": "Güzergah Duyurusu",
                                            "updated_at": item.get("GUNCELLEME_SAATI", ""),
                                            "message": sub_msg,
                                        }
                                    )
            if any_stop_failed:
                stop_complete = False

        if not global_ok and not stop_any_ok:
            raise HTTPException(502, detail="Hat duyuruları alınamadı.")

        # 4. Merge and deduplicate
        seen_messages = set()
        final_anns = []

        for ann in global_anns + stop_anns:
            msg = ann.get("message", "").strip()
            if msg not in seen_messages:
                seen_messages.add(msg)
                final_anns.append(ann)

        if not global_ok or not stop_complete:
            raise SkipCache({"_degraded": True, "items": final_anns})

        return final_anns

    result: Any = await cache_get_or_fetch(
        key,
        settings.cache_ttl_announcements,
        _fetch,
        stale_ttl=settings.cache_stale_ttl,
        jitter=True,
    )
    if isinstance(result, dict) and result.get("_degraded"):
        if response is not None:
            response.headers["X-IETT-Announcements-Degraded"] = "true"
        return cast(list[dict[str, Any]], result["items"])
    return cast(list[dict[str, Any]], result)


@router.get("/{hat_kodu}/announcements", response_model=list[Announcement])
@limiter.limit("60/minute")
async def get_route_announcements(
    request: Request,
    response: Response,
    hat_kodu: str = Path(..., min_length=1, max_length=20, pattern=ROUTE_CODE_PATTERN),
):
    """Active disruption and traffic announcements for a specific route.

    This endpoint aggregates alerts from multiple sources to provide a complete picture of issues affecting a route.

    **Merged Sources:**
      1) **Route Disruptions:** Global system announcements filtered by this route (e.g., "GÜZERGAH DEĞİŞİKLİĞİ").
      2) **Live Traffic Notices:** Real-time traffic alerts (e.g., "TRAFİK YOĞUNLUĞU") pulled dynamically for key stops along this route.
    """
    return await fetch_route_announcements_data(hat_kodu, response=response)


def _has_route_info_fields(info: dict[str, Any] | None) -> bool:
    return bool(
        info
        and (
            info.get("trip_duration_min") is not None
            or info.get("hat_tipi") is not None
            or info.get("tarife") is not None
        )
    )


async def _fetch_route_info_upstream(hat_kodu: str) -> dict[str, Any]:
    """Fetch route info directly from RouteDetail HTML with GetHat_json SOAP fallback."""
    client = IettClient(get_session())
    info: dict[str, Any] | None = None
    scrape_exc: IettApiError | None = None
    try:
        info = await client.scrape_route_info(hat_kodu)
    except IettApiError as exc:
        scrape_exc = exc
        logger.warning(
            "scrape_route_info failed for %s, trying GetHat_json fallback: %s", hat_kodu, exc
        )

    needs_fallback = not info or (
        info.get("tarife") is None and info.get("trip_duration_min") is None
    )
    if needs_fallback:
        try:
            soap_info = await call_optional_async(
                client, "get_route_info_soap", hat_kodu, timeout=5.0
            )
            if isinstance(soap_info, dict) and (
                soap_info.get("tarife") is not None
                or soap_info.get("trip_duration_min") is not None
            ):
                if info:
                    return {
                        **soap_info,
                        **{k: v for k, v in info.items() if v is not None and v != []},
                    }
                return soap_info
        except (IettApiError, asyncio.TimeoutError) as soap_exc:
            logger.warning("get_route_info_soap fallback failed for %s: %s", hat_kodu, soap_exc)

    if info is not None:
        return info
    raise HTTPException(502, detail="Hat bilgi servisine ulaşılamadı.") from scrape_exc


def _build_cache_info(
    *,
    ts: float | None,
    source: str,
    entity_key: str,
) -> CacheInfo:
    now = time.time()
    cached_at = (
        datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()
        if ts is not None
        else None
    )
    age_seconds = max(0, int(now - ts)) if ts is not None else None
    cooldown_rem = refresh_guard.get_entity_cooldown_remaining(entity_key)
    return CacheInfo(
        cached_at=cached_at,
        age_seconds=age_seconds,
        source=cast(Any, source),
        refresh_cooldown_remaining_s=cooldown_rem,
    )


@router.get("/{hat_kodu}/info", response_model=RouteInfo)
@limiter.limit("60/minute")
async def get_route_info(
    request: Request,
    hat_kodu: str = Path(..., min_length=1, max_length=20, pattern=ROUTE_CODE_PATTERN),
):
    """Scrape route metadata from iett.istanbul/RouteDetail."""
    hat_kodu = _normalize_hat_kodu(hat_kodu)
    key = f"route:info:{hat_kodu}"
    fetch_state: dict[str, Any] = {"succeeded": False, "ts": None}

    async def _fetch():
        data = await _fetch_route_info_upstream(hat_kodu)
        fetch_state["ts"] = time.time()
        fetch_state["succeeded"] = True
        return data

    info = await cache_get_or_fetch(
        key,
        86400,  # 24 hours
        _fetch,
        stale_ttl=86400 * 2,
    )
    if fetch_state["succeeded"]:
        source = "live"
        ts = fetch_state["ts"]
    else:
        source = "memory"
        ts = cache_peek_created_at(key)
        if ts is None:
            try:
                ts = await asyncio.to_thread(route_cache.get_route_updated_at, hat_kodu)
                if ts is not None:
                    source = "disk"
            except Exception:
                ts = None

    cache_info = _build_cache_info(ts=ts, source=source, entity_key=f"route:{hat_kodu}")
    return {**info, "cache_info": cache_info}


async def invalidate_and_refresh_route(hat_kodu: str) -> dict[str, Any]:
    """Atomically invalidate RAM caches for *hat_kodu*, fetch fresh upstream data, and swap routes.db.

    Requires all three core upstream sections (``metadata``, ``stops``, and ``info``) to succeed
    before reporting ``refreshed`` or committing to ``routes.db``. If any core section fails upstream,
    existing ``routes.db`` rows remain preserved as fallback and HTTP 502 is raised without consuming
    the global route cooldown (default 5 minutes / 300s).
    """
    hat_kodu = _normalize_hat_kodu(hat_kodu)

    for ram_key in (
        f"routes:meta:{hat_kodu}",
        f"routes:stops:{hat_kodu}",
        f"route:info:{hat_kodu}",
        f"routes:name:{hat_kodu}",
        f"routes:announcements:{hat_kodu}",
    ):
        await cache_delete(ram_key)
    await cache_delete_prefix(f"routes:schedule:{hat_kodu}")

    last_exc: Exception | None = None
    meta_failed = False
    stops_failed = False
    info_failed = False
    fresh_meta: list[dict[str, Any]] = []
    fresh_stops: list[dict[str, Any]] = []
    fresh_info: dict[str, Any] | None = None

    try:
        meta = await get_route_metadata(
            hat_kodu,
            bypass_disk=True,
            allow_disk_fallback=False,
            persist_disk=False,
        )
        if meta:
            fresh_meta = meta
        else:
            meta_failed = True
    except ExternalNtcApiBudgetError:
        raise
    except Exception as exc:
        meta_failed = True
        last_exc = exc
        logger.warning("Route force-refresh metadata failed for %s: %s", hat_kodu, exc)

    try:
        stops = await get_route_stops(
            hat_kodu,
            bypass_disk=True,
            allow_disk_fallback=False,
            persist_disk=False,
        )
        if stops:
            fresh_stops = stops
        else:
            stops_failed = True
    except ExternalNtcApiBudgetError:
        raise
    except Exception as exc:
        stops_failed = True
        last_exc = exc
        logger.warning("Route force-refresh stops failed for %s: %s", hat_kodu, exc)

    try:
        fresh_info = await _fetch_route_info_upstream(hat_kodu)
    except Exception as exc:
        info_failed = True
        last_exc = exc
        logger.warning("Route force-refresh info failed for %s: %s", hat_kodu, exc)

    if (
        meta_failed
        or stops_failed
        or info_failed
        or not fresh_meta
        or not fresh_stops
        or not _has_route_info_fields(fresh_info)
    ):
        await cache_delete(f"routes:meta:{hat_kodu}")
        await cache_delete(f"routes:stops:{hat_kodu}")
        raise HTTPException(
            status_code=502,
            detail="Hat önbelleği upstream servislerden tam olarak yenilenemedi.",
        ) from last_exc

    assert fresh_info is not None
    await drain_pending_stop_persistence()
    record_stops_batch(fresh_stops, persist=False, force_update=True)
    stops_to_persist = [s for s in fresh_stops if s.get("stop_name")]
    if stops_to_persist:
        await asyncio.to_thread(stop_cache.upsert_stops_batch, stops_to_persist)
    await cache_set(f"route:info:{hat_kodu}", fresh_info, 86400, stale_ttl=86400 * 2)

    stops_for_disk = (
        fresh_stops
        if not any(s.get("latitude") is None or s.get("longitude") is None for s in fresh_stops)
        else None
    )
    await asyncio.to_thread(
        route_cache.replace_route_data,
        hat_kodu,
        variants=fresh_meta,
        stops=stops_for_disk,
    )

    if fresh_meta:
        raw_name = next(
            (
                str(m.get("direction_name") or m.get("full_name") or "").strip()
                for m in fresh_meta
                if (m.get("direction_name") or m.get("full_name"))
            ),
            "",
        )
        if raw_name:
            cleaned_name = normalizers.arrivals.clean_destination(raw_name) or raw_name
            update_route_name_in_memory(hat_kodu, cleaned_name)
            await cache_set(
                f"routes:name:{hat_kodu}",
                cleaned_name,
                86400,
                stale_ttl=settings.cache_stale_ttl,
            )

    return {
        "meta": fresh_meta,
        "stops": fresh_stops,
        "info": fresh_info,
    }


def _raise_governor_cooldown_503() -> None:
    gov = ntcapi_client.get_governor_status()
    if gov.get("cooldown_active"):
        rem = gov.get("cooldown_remaining_seconds")
        retry_s = max(
            1,
            math.ceil(float(rem if rem is not None else settings.ntcapi_ban_cooldown_seconds)),
        )
        raise HTTPException(
            status_code=503,
            detail="Upstream servis geçici soğuma modunda; lütfen daha sonra tekrar deneyin.",
            headers={"Retry-After": str(retry_s)},
        )


@router.post("/{hat_kodu}/cache/refresh", response_model=CacheRefreshResponse)
@limiter.shared_limit("3/minute", scope="cache_force_refresh")
async def refresh_route_cache(
    request: Request,
    hat_kodu: str = Path(..., min_length=1, max_length=20, pattern=ROUTE_CODE_PATTERN),
):
    """PWA-only force-refresh for a route's cached metadata, stops, and info (shared 3/min burst, 20/hr IP, 300s entity cooldown)."""
    hat_kodu = _normalize_hat_kodu(hat_kodu)
    _raise_governor_cooldown_503()

    entity_key = f"route:{hat_kodu}"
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
            _raise_governor_cooldown_503()
            await invalidate_and_refresh_route(hat_kodu)
        except BaseException:
            refresh_guard.release_force_refresh_reservation(client_ip, res_token)
            raise

        refresh_guard.commit_force_refresh_reservation(entity_key, client_ip, res_token)
        now = time.time()
        cache_info = _build_cache_info(ts=now, source="live", entity_key=entity_key)
        return CacheRefreshResponse(status="refreshed", cache_info=cache_info)
