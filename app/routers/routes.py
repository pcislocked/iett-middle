"""Routes router — /v1/routes"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response

from app.config import settings
from app.deps import get_session, limiter, record_stops_batch
from app.models.bus import BusPosition
from app.models.route import (
    Announcement,
    RouteInfo,
    RouteMetadata,
    RouteSearchResult,
    ScheduledDeparture,
)
from app.models.stop import RouteStop
from app.services import normalizers, ntcapi_client
from app.services.cache import (
    SkipCache,
    StrictCacheExpiredError,
    cache_get_or_fetch,
    cache_get_or_fetch_strict,
    cache_get_raw_entry,
    cache_peek_unexpired,
    cache_set,
    record_dep_deadline,
    should_retry_cancelled_future,
    track_background_task,
)
from app.services.iett_client import IettApiError, IettClient
from app.services.iett_parser import (
    SoapPayloadError,
    is_utf8_encodable,
    validate_mobiett_announcement_item,
    validate_utf8_text,
)
from app.services.mobiett_client import MobiettClient
from app.services.ntcapi_client import NtcApiError
from app.utils.http import call_optional_async
from app.utils.lock import LazyLock
from app.utils.search_normalize import (
    compact_key,
    extract_search_keys,
    route_query_variants,
    score_match,
    tokenize,
    turkish_upper,
)

logger = logging.getLogger(__name__)


def _monotonic() -> float:
    return time.monotonic()


router = APIRouter()

ROUTE_CODE_PATTERN = r"^[A-Za-z0-9ÇĞİÖŞÜçğıöşü_ -]+$"

_CATALOG_FAIL_COOLDOWN_S = 60.0
_catalog_fail_until: float = 0.0
_catalog_index_source: list[dict[str, str]] | None = None
_catalog_indexed: list[tuple[dict[str, str], str, str, list[str]]] = []


def _normalize_hat_kodu(hat_kodu: str) -> str:
    """Normalize route code to uppercase preserving Turkish characters."""
    return turkish_upper(hat_kodu.strip())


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
        items = await get_all()
        if not isinstance(items, list) or not items:
            raise SkipCache([])
        return [r.model_dump() for r in items]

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
    except Exception as exc:
        _catalog_fail_until = time.monotonic() + _CATALOG_FAIL_COOLDOWN_S
        logger.warning("Failed to fetch route catalog for normalized search: %s", exc)
        return []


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
            logger.warning("search_routes failed for q=%s: %s", q, last_exc)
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


async def get_route_metadata(hat_kodu: str) -> list[dict]:
    """Get metadata for a specific route.

    Returns the variants and directions (Gidiş/Dönüş) for the route, including their endpoints.

    - Primary source: NTCAPI `mainGetLine`.
    - Fallback: IETT SOAP `GetAllRoute`.
    """
    hat_kodu = _normalize_hat_kodu(hat_kodu)
    key = f"routes:meta:{hat_kodu}"

    async def _fetch():
        session = get_session()
        data: list[dict] = []
        try:
            raw_meta = await ntcapi_client.get_route_metadata(hat_kodu, session)
            data = raw_meta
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
                logger.warning("get_route_metadata failed for %s: %s", hat_kodu, exc)
                raise HTTPException(502, detail="Hat üst veri servisine ulaşılamadı.") from exc
            data = [m.model_dump() for m in meta]
        return data

    return await cache_get_or_fetch(
        key,
        settings.cache_ttl_route_metadata,
        _fetch,
        stale_ttl=86400,
        jitter=True,
    )


@router.get("/{hat_kodu}", response_model=list[RouteMetadata])
@limiter.limit("30/minute")
async def get_route_metadata_endpoint(
    request: Request,
    hat_kodu: str = Path(..., min_length=1, max_length=20, pattern=ROUTE_CODE_PATTERN),
):
    return await get_route_metadata(hat_kodu)


@router.get("/{hat_kodu}/buses", response_model=list[BusPosition])
@limiter.limit("20/minute")
async def get_route_buses(
    request: Request,
    hat_kodu: str = Path(..., min_length=1, max_length=20, pattern=ROUTE_CODE_PATTERN),
):
    """Get live GPS positions of all buses currently operating on a route.

    Returns a list of buses on the route, including their coordinates, door numbers, and next stops.

    - Primary source: NTCAPI `point-passing` (includes stop sequence).
    - Secondary source: IETT SOAP `GetHatOtoKonum_json`.
    - Fallback: Filters the global in-memory fleet store.
    """
    hat_kodu = _normalize_hat_kodu(hat_kodu)
    from app.deps import (  # noqa: PLC0415
        check_route_buses_cardinality,
        ensure_fleet_fresh,
        get_buses_by_route,
        get_real_ip,
    )

    client_ip = get_real_ip(request)
    if not check_route_buses_cardinality(client_ip, hat_kodu):
        logger.warning(
            "[RateLimit] Distinct-route cardinality exceeded on /v1/routes/%s/buses from %s",
            hat_kodu,
            client_ip,
        )
        raise HTTPException(
            status_code=429,
            detail="Too many distinct routes queried in a short window.",
            headers={"Retry-After": "60"},
        )

    session = get_session()

    key = f"routes:buses:{hat_kodu}"

    async def _fetch():
        # Enforce a single end-to-end deadline (12s) leaving >=6s headroom under
        # nginx's 18s proxy_read_timeout so fleet fallback always completes before 504.
        import time  # noqa: PLC0415

        deadline = time.monotonic() + 12.0

        def _rem(cap: float) -> float:
            return min(cap, max(0.0, deadline - time.monotonic()))

        # ── primary: ntcapi ybs point-passing ──────────────────────────────────
        try:
            # HAT_ID is returned by mainGetLine_basic and cached with route metadata.
            # Check the metadata cache first to avoid an extra round-trip.
            hat_id = None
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
                from app.deps import (
                    get_fleet_generation,
                    get_historical_plate_revision,
                    get_in_memory_plate_by_kapino,
                    get_plate_mapping_revision,
                    get_plates_by_kapinos_async,
                    reconcile_partial_fleet_buses,
                    record_plate_mapping,
                    update_fleet,
                )

                fleet_gen_before = get_fleet_generation()
                plate_rev_before = get_plate_mapping_revision()
                hist_rev_before = get_historical_plate_revision()
                buses = await asyncio.wait_for(
                    ntcapi_client.get_route_buses_ybs(hat_id, hat_kodu, session),
                    timeout=ybs_budget,
                )
                if buses:
                    missing_kapinos = [b.kapino for b in buses if not b.plate and b.kapino]
                    plate_memo = (
                        await get_plates_by_kapinos_async(missing_kapinos)
                        if missing_kapinos
                        else {}
                    )
                    # Publish live YBS observations BEFORE historical SQLite fallback plates so
                    # fallback plates never inherit a newer live position timestamp or overwrite
                    # concurrently accepted plates.
                    update_fleet(
                        buses,
                        is_full_snapshot=False,
                        expected_gen=fleet_gen_before,
                        expected_plate_rev=plate_rev_before,
                    )
                    for b in buses:
                        if not b.plate and b.kapino:
                            if get_in_memory_plate_by_kapino(b.kapino) is None:
                                pl = plate_memo.get(b.kapino)
                                if pl:
                                    record_plate_mapping(
                                        b.kapino,
                                        pl,
                                        expected_gen=fleet_gen_before,
                                        expected_plate_rev=plate_rev_before,
                                        expected_hist_rev=hist_rev_before,
                                        observation_ts=None,
                                        is_historical=True,
                                    )
                    reconciled = reconcile_partial_fleet_buses(
                        buses, fleet_gen_before, route_code=hat_kodu
                    )
                    for i, b in enumerate(reconciled):
                        if not b.plate and b.kapino:
                            pl = get_in_memory_plate_by_kapino(b.kapino)
                            if pl:
                                reconciled[i] = b.model_copy(update={"plate": pl})
                    return reconciled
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
                from app.deps import (
                    get_fleet_generation,
                    get_plate_mapping_revision,
                    reconcile_partial_fleet_buses,
                    update_fleet,
                )

                fleet_gen_soap = get_fleet_generation()
                plate_rev_soap = get_plate_mapping_revision()
                client = IettClient(session)
                buses = await asyncio.wait_for(
                    client.get_route_buses(hat_kodu, use_mobiett=False),
                    timeout=soap_budget,
                )
                if buses:
                    update_fleet(
                        buses,
                        is_full_snapshot=False,
                        expected_gen=fleet_gen_soap,
                        expected_plate_rev=plate_rev_soap,
                    )
                    return reconcile_partial_fleet_buses(buses, fleet_gen_soap, route_code=hat_kodu)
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

    cached_buses = await cache_get_or_fetch(
        key,
        settings.cache_ttl_route_buses,
        _fetch,
        stale_ttl=settings.cache_stale_ttl_route_buses,
        jitter=True,
    )
    from app.deps import (  # noqa: PLC0415
        is_bus_authoritatively_off_route,
        resolve_valid_plate_for_response,
    )

    revalidated: list[Any] = []
    for item in cached_buses:
        if isinstance(item, BusPosition):
            if is_bus_authoritatively_off_route(item.kapino, hat_kodu):
                continue
            valid_plate = resolve_valid_plate_for_response(item.kapino, item.plate)
            revalidated.append(
                item
                if valid_plate == item.plate
                else item.model_copy(update={"plate": valid_plate})
            )
        elif isinstance(item, dict):
            kap = item.get("kapino")
            kap_str = kap if isinstance(kap, str) else None
            if is_bus_authoritatively_off_route(kap_str, hat_kodu):
                continue
            cur_pl = item.get("plate")
            valid_plate = resolve_valid_plate_for_response(
                kap_str,
                cur_pl if isinstance(cur_pl, str) else None,
            )
            revalidated.append(item if valid_plate == cur_pl else {**item, "plate": valid_plate})
        else:
            revalidated.append(item)
    return revalidated


def _is_valid_route_stop(s: RouteStop) -> bool:
    """Validate stop identity, UTF-8 encodability, and optional coordinates before caching."""
    import math as _math  # noqa: PLC0415

    if not isinstance(s.stop_code, str) or not s.stop_code.strip():
        return False
    for text_val in (s.route_code, s.direction, s.stop_code, s.stop_name, s.district):
        if text_val is not None and not is_utf8_encodable(text_val):
            return False
    if s.latitude is not None or s.longitude is not None:
        if s.latitude is None or s.longitude is None:
            return False
        if (
            not _math.isfinite(s.latitude)
            or not _math.isfinite(s.longitude)
            or not (-90.0 <= s.latitude <= 90.0 and -180.0 <= s.longitude <= 180.0)
            or (s.latitude == 0.0 and s.longitude == 0.0)
        ):
            return False
    return True


async def get_route_stops(hat_kodu: str, *, strict_expiry: bool = False) -> list[dict[str, Any]]:
    """Get the ordered sequence of stops for a route.

    Returns the complete list of stops for both directions (Gidiş/Dönüş) in their correct order.

    - Primary source: NTCAPI `mainGetRoute`.
    - Fallback: IETT SOAP `GetHatDuraklari`.
    """
    hat_kodu = _normalize_hat_kodu(hat_kodu)
    key = f"routes:stops:{hat_kodu}"

    async def _fetch():
        session = get_session()
        stops: list[RouteStop] = []
        ntcapi_failed = False
        try:
            raw_g, raw_d = await asyncio.gather(
                ntcapi_client.get_route_stops(hat_kodu, "G", session),
                ntcapi_client.get_route_stops(hat_kodu, "D", session),
            )
            combined_raw = raw_g + raw_d
            canonical = [
                normalizers.route_stops.from_ntcapi_route_processed(r) for r in combined_raw
            ]
            candidate_stops = [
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
            valid_stops = [s for s in candidate_stops if _is_valid_route_stop(s)]
            if combined_raw and len(valid_stops) < len(candidate_stops):
                # Reject corrupt/unserializable NTCAPI stop batches (e.g. blank codes or lone surrogates)
                # rather than caching malformed data or mistaking it for an empty route.
                logger.warning(
                    "ntcapi stops contained invalid/unserializable records for %s; trying fallback",
                    hat_kodu,
                )
                ntcapi_failed = True
                stops = []
            else:
                stops = valid_stops
        except NtcApiError as exc:
            ntcapi_failed = True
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
                    valid_soap = [s for s in soap_stops if _is_valid_route_stop(s)]
                    if len(valid_soap) == len(soap_stops):
                        fallback_stops = valid_soap
            except (IettApiError, asyncio.TimeoutError) as exc:
                logger.warning("DurakDetay_GYY SOAP fallback failed for %s: %s", hat_kodu, exc)

            if not fallback_stops:
                try:
                    html_stops = await asyncio.wait_for(
                        client.get_route_stops(hat_kodu), timeout=5.0
                    )
                    if html_stops:
                        valid_html = [s for s in html_stops if _is_valid_route_stop(s)]
                        if len(valid_html) == len(html_stops):
                            fallback_stops = valid_html
                except (IettApiError, asyncio.TimeoutError) as exc:
                    if not stops:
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
        if not dumped:
            if ntcapi_failed:
                raise HTTPException(502, detail="Hat durakları servisine ulaşılamadı.")
            raise SkipCache(dumped)
        record_stops_batch(dumped)
        if any(s.get("latitude") is None or s.get("longitude") is None for s in dumped):
            # Cache incomplete coord-less fallback briefly (60s) to avoid hammering a down SOAP
            # endpoint without poisoning the 24-hour route stops cache.
            await cache_set(key, dumped, ttl=60, stale_ttl=60)
            raise SkipCache(dumped)
        return dumped

    return await cache_get_or_fetch(
        key,
        settings.cache_ttl_stops,
        _fetch,
        stale_ttl=86400,
        jitter=True,
        allow_expired_fallback=not strict_expiry,
        on_stale=mark_announcement_input_stale,
    )


@router.get("/{hat_kodu}/stops", response_model=list[RouteStop])
@limiter.limit("30/minute")
async def get_route_stops_endpoint(
    request: Request,
    hat_kodu: str = Path(..., min_length=1, max_length=20, pattern=ROUTE_CODE_PATTERN),
) -> list[dict[str, Any]]:
    return await get_route_stops(hat_kodu)


@router.get("/{hat_kodu}/schedule", response_model=list[ScheduledDeparture])
@limiter.limit("30/minute")
async def get_route_schedule(
    request: Request,
    hat_kodu: str = Path(..., min_length=1, max_length=20, pattern=ROUTE_CODE_PATTERN),
):
    """Get the official timetable schedule for a route.

    Returns the planned departure times from the origin stops for all day types
    (Weekdays, Saturdays, Sundays).

    - Primary source: NTCAPI timetable.
    - Fallback: IETT SOAP timetable.
    """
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


_announcement_input_stale: contextvars.ContextVar[list[bool] | None] = contextvars.ContextVar(
    "announcement_input_stale", default=None
)


def mark_announcement_input_stale() -> None:
    """Flag the active derived announcement fetch as having consumed a stale dependency."""
    flag = _announcement_input_stale.get()
    if flag is not None:
        flag[0] = True


@dataclass(frozen=True, slots=True)
class _GlobalAnnsResult:
    items: list[dict[str, Any]] | None
    error: Exception | None
    fail_gen: int
    fresh_exp: float | None = None
    stale_exp: float | None = None


_global_anns_lock = LazyLock()
_global_anns_inflight: asyncio.Future[_GlobalAnnsResult] | None = None
_global_anns_bg_task: asyncio.Task[None] | None = None
_global_anns_negative_entry: tuple[Any, float, float, float] | None = None
_global_anns_fail_gen: int = 0
_global_anns_last_neg_gen: int = 0


async def _fetch_global_anns_shared(
    *, check_fresh: bool = True, _allow_expired_retry: bool = True
) -> _GlobalAnnsResult:
    """Coalesced upstream fetch for global announcements propagating cache deadlines to followers."""
    global _global_anns_inflight, _global_anns_negative_entry, _global_anns_fail_gen
    key = "routes:announcements:global"

    async with _global_anns_lock:
        if check_fresh:
            cached = await cache_peek_unexpired(key, ignore_entry=_global_anns_negative_entry)
            if cached is not None and cached[1]:
                _, _, entry = cached
                return _GlobalAnnsResult(cached[0], None, 0, entry[1], entry[2])

        if _global_anns_inflight is not None:
            fut = _global_anns_inflight
            is_leader = False
        else:
            fut = asyncio.get_running_loop().create_future()
            fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            _global_anns_inflight = fut
            is_leader = True

    if not is_leader:
        try:
            res = await asyncio.shield(fut)
            if res.error is None and res.fresh_exp is not None and res.stale_exp is not None:
                now = _monotonic()
                if now >= res.stale_exp:
                    if _allow_expired_retry:
                        if _global_anns_inflight is fut:
                            _global_anns_inflight = None
                        return await _fetch_global_anns_shared(
                            check_fresh=check_fresh, _allow_expired_retry=False
                        )
                    return _GlobalAnnsResult(
                        None,
                        IettApiError("Global announcements shared result crossed hard expiry"),
                        _global_anns_fail_gen,
                    )
                record_dep_deadline(res.fresh_exp, res.stale_exp)
                if now >= res.fresh_exp:
                    mark_announcement_input_stale()
            return res
        except asyncio.CancelledError:
            if should_retry_cancelled_future(fut):
                return await _fetch_global_anns_shared(check_fresh=check_fresh)
            raise

    try:
        client = IettClient(get_session())
        announcements = await asyncio.wait_for(client.get_announcements(), timeout=3.0)
        raw_items: list[dict[str, Any]] = []
        for a in announcements:
            dumped = a.model_dump()
            for field_name in ("route_code", "route_name", "type", "updated_at", "message"):
                val = dumped.get(field_name)
                if isinstance(val, str):
                    try:
                        validate_utf8_text(val, field_name)
                    except SoapPayloadError as exc:
                        raise IettApiError(
                            f"Invalid Unicode in global announcement: {exc}"
                        ) from exc
            raw_items.append(dumped)
        # Serialize positive cache write & negative-marker clear under _global_anns_lock
        # (strict lock order: _global_anns_lock -> cache._lock) so a concurrent /batch
        # negative write cannot interleave and leave an unmarked negative entry in _store.
        async with _global_anns_lock:
            await cache_set(
                key,
                raw_items,
                settings.cache_ttl_announcements,
                stale_ttl=settings.cache_stale_ttl,
                jitter=True,
            )
            entry = await cache_get_raw_entry(key)
            _global_anns_negative_entry = None
        fresh_exp = entry[1] if entry is not None else None
        stale_exp = entry[2] if entry is not None else None
        res = _GlobalAnnsResult(raw_items, None, 0, fresh_exp, stale_exp)
        if not fut.done():
            fut.set_result(res)
        return res
    except (IettApiError, asyncio.TimeoutError) as exc:
        async with _global_anns_lock:
            _global_anns_fail_gen += 1
            fail_gen = _global_anns_fail_gen
        res = _GlobalAnnsResult(None, exc, fail_gen)
        if not fut.done():
            fut.set_result(res)
        return res
    except Exception as exc:
        if not fut.done():
            fut.set_exception(exc)
        raise
    finally:
        if not fut.done():
            fut.cancel()
        if _global_anns_inflight is fut:
            _global_anns_inflight = None


async def _bg_refresh_global_anns() -> None:
    """Background stale-while-revalidate refresh for authoritative global announcements."""
    res = await _fetch_global_anns_shared(check_fresh=False)
    if res.error is not None:
        logger.warning(
            "Background refresh failed for global announcements: %s. Keeping unexpired stale cache.",
            res.error,
        )


async def fetch_filtered_announcements(
    route_list: set[str],
    *,
    raise_on_error: bool = False,
) -> list[dict]:
    global _global_anns_bg_task, _global_anns_negative_entry, _global_anns_last_neg_gen
    route_list = {_normalize_hat_kodu(r) for r in route_list if r.strip()}
    if not route_list:
        return []

    key = "routes:announcements:global"
    all_anns: list[dict[str, Any]] = []

    async with _global_anns_lock:
        cached = await cache_peek_unexpired(
            key,
            ignore_entry=_global_anns_negative_entry if raise_on_error else None,
        )
        if cached is not None:
            all_anns, is_fresh, entry = cached
            is_negative = (
                _global_anns_negative_entry is not None and entry is _global_anns_negative_entry
            )
            if not is_fresh and not is_negative:
                mark_announcement_input_stale()
                if _global_anns_inflight is None and (
                    _global_anns_bg_task is None or _global_anns_bg_task.done()
                ):
                    _global_anns_bg_task = asyncio.create_task(_bg_refresh_global_anns())
                    track_background_task(_global_anns_bg_task)

    if cached is None:
        res = await _fetch_global_anns_shared()
        if res.error is not None:
            if raise_on_error:
                raise IettApiError(f"Global announcements fetch failed: {res.error}") from res.error
            async with _global_anns_lock:
                existing = await cache_peek_unexpired(key)
                if existing is None and _global_anns_last_neg_gen != res.fail_gen:
                    logger.warning(
                        "IETT API failed for global announcements, applying 300s negative cache: %s",
                        res.error,
                    )
                    await cache_set(key, [], 300)
                    _global_anns_negative_entry = await cache_get_raw_entry(key)
                    _global_anns_last_neg_gen = res.fail_gen
            return []
        all_anns = res.items or []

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


@router.get("/{hat_kodu}/announcements", response_model=list[Announcement])
@limiter.limit("30/minute")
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
    hat_kodu = _normalize_hat_kodu(hat_kodu)
    key = f"routes:announcements:{hat_kodu}"

    async def _fetch() -> tuple[list[dict[str, Any]], bool]:
        stale_flag = [False]
        stale_token = _announcement_input_stale.set(stale_flag)
        try:
            route_list = {hat_kodu}
            global_failed = False
            stops_failed = False

            # 1. Get global announcements for the route
            try:
                global_anns = await asyncio.wait_for(
                    fetch_filtered_announcements(route_list, raise_on_error=True), timeout=3.0
                )
            except Exception as exc:
                logger.warning(
                    "Failed to fetch global announcements for route %s: %s", hat_kodu, exc
                )
                global_anns = []
                global_failed = True

            # 2. Get stops for the route to pull stop-specific announcements
            stops = []
            try:
                stops = await asyncio.wait_for(
                    get_route_stops(hat_kodu, strict_expiry=True), timeout=3.0
                )
            except Exception as exc:
                logger.warning("Failed to get route stops for announcements enrichment: %s", exc)
                stops_failed = True

            stops_to_check: list[str] = []
            if stops:
                # Group by direction: prefer canonical G/D first, then HTML fallback terminal names
                # (e.g. "KADIKÖY") so HTML fallback still samples stops for Mobiett enrichment.
                dir_groups: dict[str, list[dict[str, Any]]] = {}
                for s in stops:
                    d_key = str(s.get("direction") or "").strip().upper()
                    dir_groups.setdefault(d_key, []).append(s)

                ordered_groups: list[list[dict[str, Any]]] = []
                for canonical_dir in ("G", "D"):
                    if canonical_dir in dir_groups:
                        ordered_groups.append(dir_groups.pop(canonical_dir))
                ordered_groups.extend(dir_groups.values())
                # Cap direction fan-out to at most 2 directions (e.g. G/D or 2 HTML terminal names)
                # so synthetic/malformed stop payloads cannot trigger unbounded Mobiett fan-out.
                ordered_groups = ordered_groups[:2]

                def _stop_seq(item: dict[str, Any]) -> int:
                    seq = item.get("sequence")
                    return seq if isinstance(seq, int) else 0

                # Pick 2nd, 3rd, and 4th distinct stops from the canonical variant of each direction
                # (avoiding interleaved variant origins when NTCAPI returns multiple service patterns).
                for stop_list in ordered_groups:
                    by_variant: dict[str, list[dict[str, Any]]] = {}
                    for s in stop_list:
                        v_key = str(s.get("route_code") or "").strip().upper()
                        by_variant.setdefault(v_key, []).append(s)

                    def _variant_rank(
                        item: tuple[str, list[dict[str, Any]]],
                    ) -> tuple[int, int, str]:
                        v_code, v_stops = item
                        is_d0 = 1 if v_code.endswith("_D0") else 0
                        unique_count = len(
                            {str(st["stop_code"]).strip() for st in v_stops if st.get("stop_code")}
                        )
                        return (is_d0, unique_count, v_code)

                    _, canonical_stops = max(by_variant.items(), key=_variant_rank)
                    ordered = sorted(canonical_stops, key=_stop_seq)
                    ordered_unique_codes = list(
                        dict.fromkeys(
                            str(s["stop_code"]).strip()
                            for s in ordered
                            if s.get("stop_code") and str(s["stop_code"]).strip()
                        )
                    )
                    if len(ordered_unique_codes) > 1:
                        stops_to_check.extend(ordered_unique_codes[1:4])
                    elif len(ordered_unique_codes) == 1:
                        stops_to_check.append(ordered_unique_codes[0])

            # Deduplicate stops preserving deterministic order and enforce strict Mobiett call budget
            stops_to_check = list(dict.fromkeys(stops_to_check))[:6]

            # 3. Pull from mobiett ybs API concurrently
            stop_anns = []
            if stops_to_check:
                session = get_session()
                m_client = MobiettClient(session)

                async def _fetch_stop(dcode: str):
                    return await m_client.get_stop_announcements(dcode)

                results = await asyncio.gather(
                    *[_fetch_stop(code) for code in stops_to_check], return_exceptions=True
                )
                failed_stop_fetches = 0
                for code, res_list in zip(stops_to_check, results):
                    if isinstance(res_list, BaseException):
                        failed_stop_fetches += 1
                        logger.warning(
                            "Failed to fetch stop announcements for %s: %s", code, res_list
                        )
                        continue
                    if res_list is None:
                        continue
                    if not isinstance(res_list, list):
                        failed_stop_fetches += 1
                        logger.warning(
                            "Malformed stop announcements list type for %s: %s",
                            code,
                            type(res_list).__name__,
                        )
                        continue
                    stop_malformed = False
                    parsed_for_stop: list[dict[str, Any]] = []
                    for item in res_list:
                        try:
                            clean_item = validate_mobiett_announcement_item(item)
                        except SoapPayloadError:
                            stop_malformed = True
                            break
                        hat_raw = clean_item["HAT"]
                        bilgi_raw = clean_item["BILGI"]
                        upd_raw = clean_item["GUNCELLEME_SAATI"]
                        if hat_raw and _normalize_hat_kodu(hat_raw) == hat_kodu:
                            msg = fix_encoding(bilgi_raw)
                            if msg:
                                # Split combined messages by ' | ' if present
                                for sub_msg in msg.split(" | "):
                                    sub_msg = sub_msg.strip()
                                    if sub_msg:
                                        parsed_for_stop.append(
                                            {
                                                "route_code": hat_kodu,
                                                "route_name": "",
                                                "type": "Güzergah Duyurusu",
                                                "updated_at": upd_raw,
                                                "message": sub_msg,
                                            }
                                        )
                    if stop_malformed:
                        failed_stop_fetches += 1
                        logger.warning("Malformed stop announcements entry for %s", code)
                        continue
                    stop_anns.extend(parsed_for_stop)
                if failed_stop_fetches > 0:
                    stops_failed = True

            # 4. Merge, validate (including UTF-8), and deduplicate BEFORE caching
            seen_messages: set[str] = set()
            final_anns: list[dict[str, Any]] = []

            for is_global, source_list in ((True, global_anns), (False, stop_anns)):
                for ann in source_list:
                    if not isinstance(ann, dict):
                        if is_global:
                            global_failed = True
                        else:
                            stops_failed = True
                        continue
                    normalized = {
                        "route_code": str(ann.get("route_code") or ""),
                        "route_name": str(ann.get("route_name") or ""),
                        "type": str(ann.get("type") or ""),
                        "updated_at": str(ann.get("updated_at") or ""),
                        "message": str(ann.get("message") or ""),
                    }
                    try:
                        for fname, fval in normalized.items():
                            validate_utf8_text(fval, fname)
                    except SoapPayloadError:
                        if is_global:
                            global_failed = True
                        else:
                            stops_failed = True
                        continue
                    msg = normalized["message"].strip()
                    if msg and msg not in seen_messages:
                        seen_messages.add(msg)
                        final_anns.append(Announcement.model_validate(normalized).model_dump())

            # Only fail with 502 when upstream error leaves zero usable announcements;
            # preserve usable notices from surviving sources with degraded header & SkipCache.
            if (global_failed or stops_failed) and not final_anns:
                raise HTTPException(
                    status_code=502,
                    detail="Hat duyuruları alınırken geçici bir hata oluştu.",
                )

            if global_failed or stops_failed:
                return (final_anns, True)

            if stale_flag[0]:
                # Derived from a stale dependency: return without caching as a fresh 5-min entry
                raise SkipCache(final_anns)

            return (final_anns, False)
        finally:
            _announcement_input_stale.reset(stale_token)

    try:
        data, is_degraded = await cache_get_or_fetch_strict(
            key,
            settings.cache_ttl_announcements,
            _fetch,
            stale_ttl=settings.cache_stale_ttl,
            jitter=True,
        )
    except StrictCacheExpiredError as exc:
        raise HTTPException(
            status_code=502,
            detail="Hat duyuruları alınırken geçici bir hata oluştu.",
        ) from exc
    if is_degraded:
        response.headers["X-IETT-Announcements-Degraded"] = "partial"
    return data


@router.get("/{hat_kodu}/info", response_model=RouteInfo)
@limiter.limit("60/minute")
async def get_route_info(
    request: Request,
    hat_kodu: str = Path(..., min_length=1, max_length=20, pattern=ROUTE_CODE_PATTERN),
):
    """Scrape route metadata from iett.istanbul/RouteDetail."""
    hat_kodu = _normalize_hat_kodu(hat_kodu)
    key = f"route:info:{hat_kodu}"

    async def _fetch():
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

    return await cache_get_or_fetch(
        key,
        86400,  # 24 hours
        _fetch,
        stale_ttl=86400 * 2,
    )
