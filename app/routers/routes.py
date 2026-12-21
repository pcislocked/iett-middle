"""Routes router — /v1/routes"""

from __future__ import annotations

import asyncio
import datetime
import logging
import time
from typing import Any, cast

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
from app.services.cache import SkipCache, cache_get_or_fetch, cache_set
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
                    from app.deps import get_plate_by_kapino, update_fleet

                    for i, b in enumerate(buses):
                        if not b.plate and b.kapino:
                            pl = get_plate_by_kapino(b.kapino)
                            if pl:
                                buses[i] = b.model_copy(update={"plate": pl})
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


async def get_route_stops(hat_kodu: str) -> list[dict[str, Any]]:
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
        try:
            raw_g, raw_d = await asyncio.gather(
                ntcapi_client.get_route_stops(hat_kodu, "G", session),
                ntcapi_client.get_route_stops(hat_kodu, "D", session),
            )
            canonical = [
                normalizers.route_stops.from_ntcapi_route_processed(r) for r in raw_g + raw_d
            ]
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
