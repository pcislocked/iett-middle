"""Consolidated Home Bundle router — POST /v1/home/bundle.

Replaces 30-70 concurrent Home/Favorites fan-out requests with a single bounded
round-trip, isolating per-stop/per-route failures and reusing cache-first fetches.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
from typing import Any

from fastapi import APIRouter, Request

from app.deps import get_session, get_stop_info_by_code, limiter
from app.models.home import (
    HomeBundleRequest,
    HomeBundleResponse,
    HomeRouteBundleItem,
    HomeStopBundleItem,
)
from app.routers import routes as routes_router
from app.routers import stops as stops_router
from app.services.cache import cache_get_or_fetch, cache_get_stale_ok, cache_hit_time
from app.services.iett_scraper import fetch_official_announcements
from app.services.notice_poller import GLOBAL_NOTICES_CACHE_KEY

logger = logging.getLogger(__name__)
router = APIRouter()

_BUNDLE_MAX_CONCURRENCY = 6
_MAX_TOTAL_STOPS_HYDRATED = 25


def _build_server_time() -> dict[str, Any]:
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    turkey_tz = datetime.timezone(datetime.timedelta(hours=3))
    now_tr = now_utc.astimezone(turkey_tz)
    ts = now_utc.timestamp()
    return {
        "status": "ok",
        "iso": now_utc.isoformat(),
        "time": now_tr.strftime("%H:%M:%S"),
        "date": now_tr.strftime("%Y-%m-%d"),
        "timestamp": int(ts),
        "timestamp_ms": int(ts * 1000),
        "timezone": "Europe/Istanbul",
        "source": "TÜBİTAK UME NTP",
    }


def _dump(item: Any) -> dict[str, Any]:
    if hasattr(item, "model_dump"):
        return dict(item.model_dump())
    if isinstance(item, dict):
        return dict(item)
    return {"value": item}


@router.post("/bundle", response_model=HomeBundleResponse)
@limiter.limit("120/minute")
async def get_home_bundle(request: Request, payload: HomeBundleRequest) -> HomeBundleResponse:
    """Return pinned/favorite/recent stops, nearby stops, route tickers, and notices in 1 request."""
    sem = asyncio.Semaphore(_BUNDLE_MAX_CONCURRENCY)

    nearby_items: list[dict[str, Any]] = []
    if payload.lat is not None and payload.lon is not None:
        try:
            raw_nearby = await stops_router.fetch_nearby_stops_data(
                payload.lat,
                payload.lon,
                radius=payload.radius_m,
                limit=payload.nearby_limit,
            )
            nearby_items = [_dump(s) for s in raw_nearby[: payload.nearby_limit]]
        except Exception as exc:
            logger.warning("home/bundle nearby lookup failed: %s", type(exc).__name__)

    target_stops: list[str] = list(payload.stop_codes)
    if payload.include_nearby_arrivals:
        seen = set(target_stops)
        for s in nearby_items[: min(payload.nearby_limit, 5)]:
            code = str(s.get("stop_code") or "").strip()
            if code and code not in seen and len(target_stops) < _MAX_TOTAL_STOPS_HYDRATED:
                seen.add(code)
                target_stops.append(code)

    async def _hydrate_stop(dcode: str) -> tuple[str, HomeStopBundleItem]:
        async with sem:
            detail_dict: dict[str, Any] | None = None
            arrivals_list: list[dict[str, Any]] = []
            arrivals_updated_at: str | None = None
            err_msg: str | None = None

            # Fast path from warm in-memory stop catalogue (0 upstream calls)
            mem_info = get_stop_info_by_code(dcode)
            if mem_info and mem_info.get("stop_name"):
                detail_dict = {
                    "dcode": dcode,
                    "name": mem_info["stop_name"],
                    "latitude": mem_info.get("latitude"),
                    "longitude": mem_info.get("longitude"),
                    "direction": mem_info.get("direction"),
                }
            else:
                try:
                    detail_dict = await stops_router.fetch_stop_detail_data(dcode)
                except Exception as exc:
                    err_msg = type(exc).__name__

            # Each concurrent stop needs its own timestamp, including stale cache hits.
            stamp: dict[str, float] = {}
            token = cache_hit_time.set(stamp)
            try:
                raw_arrivals = await stops_router.fetch_stop_arrivals_data(
                    dcode, via=None, force=False
                )
                arrivals_list = [_dump(a) for a in raw_arrivals[:20]]
                if "hit_time" in stamp:
                    arrivals_updated_at = datetime.datetime.fromtimestamp(
                        stamp["hit_time"], datetime.timezone.utc
                    ).isoformat()
            except Exception as exc:
                err_msg = type(exc).__name__
            finally:
                cache_hit_time.reset(token)

            return dcode, HomeStopBundleItem(
                detail=detail_dict,
                arrivals=arrivals_list,
                arrivals_updated_at=arrivals_updated_at,
                error=err_msg,
            )

    async def _hydrate_route(hat_kodu: str) -> tuple[str, HomeRouteBundleItem]:
        async with sem:
            metadata_list: list[dict[str, Any]] = []
            schedule_list: list[dict[str, Any]] = []
            err_msg: str | None = None
            try:
                meta_res, sched_res = await asyncio.gather(
                    routes_router.get_route_metadata(hat_kodu),
                    routes_router.fetch_route_schedule_data(hat_kodu),
                    return_exceptions=True,
                )
                if isinstance(meta_res, BaseException):
                    err_msg = type(meta_res).__name__
                else:
                    metadata_list = [_dump(m) for m in meta_res]
                if isinstance(sched_res, BaseException):
                    err_msg = type(sched_res).__name__
                else:
                    schedule_list = [_dump(d) for d in sched_res]
            except Exception as exc:
                err_msg = type(exc).__name__
            return hat_kodu, HomeRouteBundleItem(
                metadata=metadata_list,
                schedule=schedule_list,
                error=err_msg,
            )

    async def _fetch_notices() -> list[dict[str, Any]]:
        if not payload.include_global_notices:
            return []
        notices = await cache_get_stale_ok(GLOBAL_NOTICES_CACHE_KEY)
        return [_dump(n) for n in (notices or [])]

    async def _fetch_official() -> dict[str, Any] | None:
        if not payload.include_official_announcements:
            return None
        try:
            session = get_session()
            res = await cache_get_or_fetch(
                "announcements:official:0",
                3600,
                lambda: fetch_official_announcements(page=0, session=session),
                stale_ttl=86400,
            )
            return _dump(res) if res is not None else None
        except Exception as exc:
            logger.warning("home/bundle official announcements failed: %s", type(exc).__name__)
            return None

    stop_results, route_results, global_notices, official_announcements = await asyncio.gather(
        asyncio.gather(*(_hydrate_stop(code) for code in target_stops)),
        asyncio.gather(*(_hydrate_route(code) for code in payload.route_codes)),
        _fetch_notices(),
        _fetch_official(),
    )

    return HomeBundleResponse(
        server_time=_build_server_time(),
        stops={code: item for code, item in stop_results},
        nearby=nearby_items,
        routes={code: item for code, item in route_results},
        global_notices=global_notices,
        official_announcements=official_announcements,
    )
