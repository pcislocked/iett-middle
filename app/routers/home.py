"""Consolidated Home Bundle router — POST /v1/home/bundle & POST /v1/home/bundle/stream.

Replaces 30-70 concurrent Home/Favorites fan-out requests with a single bounded
round-trip (or progressive NDJSON stream), isolating per-stop/per-route failures
and keeping full canonical payloads warm in RAM/SQLite caches while projecting
slim frames on the wire.
"""

from __future__ import annotations

import asyncio
import datetime
import inspect
import json
import logging
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.config import settings
from app.deps import get_session, get_stop_info_by_code, limiter
from app.models.home import (
    HomeBundleRequest,
    HomeBundleResponse,
    HomeRouteBundleItem,
    HomeStopBundleItem,
)
from app.routers import routes as routes_router
from app.routers import stops as stops_router
from app.services import ntcapi_client
from app.services.cache import (
    MAX_BG_REFRESH_TASKS,
    cache_get_or_fetch,
    cache_get_stale_ok,
    cache_hit_time,
    cache_is_warm,
    cache_set,
)
from app.services.iett_scraper import fetch_official_announcements
from app.services.notice_poller import GLOBAL_NOTICES_CACHE_KEY

logger = logging.getLogger(__name__)
router = APIRouter()

_MAX_TOTAL_STOPS_HYDRATED = 25
_SLIM_STOP_ARRIVALS_LIMIT = 4

# ── Global active stream cap & rolling 5-minute observability counters ──────
_active_streams: int = 0
_detached_warm_tasks: set[asyncio.Task[Any]] = set()
# Entries: (mono_ts, aborted, timed_out_items, ttfl_ms, ttlb_ms)
_stream_history: deque[tuple[float, bool, int, float, float]] = deque(maxlen=2000)
_stream_busy_rejects: deque[float] = deque(maxlen=2000)


def reset_home_bundle_stats() -> None:
    """Reset active stream counter and rolling metrics (for tests)."""
    global _active_streams  # noqa: PLW0603
    _active_streams = 0
    _stream_history.clear()
    _stream_busy_rejects.clear()


async def cancel_home_stream_bg_tasks() -> None:
    """Cancel any detached in-flight cache-warming tasks on shutdown / test teardown."""
    tasks = list(_detached_warm_tasks)
    for t in tasks:
        t.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _detached_warm_tasks.clear()


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 1)


def get_bundle_stream_stats(*, now_mono: float | None = None) -> dict[str, Any]:
    """Return rolling 5-minute Home bundle stream telemetry for /health & watchdogs."""
    now = time.monotonic() if now_mono is None else now_mono
    cutoff = now - 300.0
    recent = [entry for entry in _stream_history if entry[0] >= cutoff]
    busy_5m = sum(1 for ts in _stream_busy_rejects if ts >= cutoff)
    aborted_5m = sum(1 for _, aborted, _, _, _ in recent if aborted)
    timed_out_items_5m = sum(timed_out for _, _, timed_out, _, _ in recent)
    ttfl_vals = [ttfl for _, _, _, ttfl, _ in recent]
    ttlb_vals = [ttlb for _, _, _, _, ttlb in recent]
    return {
        "active_streams": _active_streams,
        "max_active_streams": max(1, int(settings.bundle_max_active_streams)),
        "streams_5m": len(recent),
        "aborted_5m": aborted_5m,
        "busy_rejects_5m": busy_5m,
        "timed_out_items_5m": timed_out_items_5m,
        "ttfl_p95_ms": _percentile(ttfl_vals, 95.0),
        "ttlb_p95_ms": _percentile(ttlb_vals, 95.0),
    }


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


_fetch_arrivals_sig_cache: tuple[Any, bool] = (None, False)


async def _call_fetch_stop_arrivals(dcode: str) -> Any:
    """Invoke fetch_stop_arrivals_data with bundle_fast=True when supported (mock-safe)."""
    global _fetch_arrivals_sig_cache  # noqa: PLW0603
    fn = stops_router.fetch_stop_arrivals_data
    target = getattr(fn, "side_effect", None)
    sig_fn = target if callable(target) else fn
    cached_fn, supports_fast = _fetch_arrivals_sig_cache
    if sig_fn is not cached_fn:
        try:
            sig = inspect.signature(sig_fn)
            supports_fast = "bundle_fast" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            supports_fast = False
        _fetch_arrivals_sig_cache = (sig_fn, supports_fast)
    if supports_fast:
        return await fn(dcode, via=None, force=False, bundle_fast=True)
    return await fn(dcode, via=None, force=False)


def _project_slim_stop_data(
    detail_dict: dict[str, Any] | None,
    raw_arrivals: list[Any],
    arrivals_updated_at: str | None,
    err_msg: str | None,
) -> dict[str, Any]:
    """Build a compact wire payload (~220 B) for Home PinnedStopRow without trimming server cache."""
    slim_detail = None
    if detail_dict:
        slim_detail = {
            "dcode": detail_dict.get("dcode"),
            "name": detail_dict.get("name"),
            "direction": detail_dict.get("direction"),
            "latitude": detail_dict.get("latitude"),
            "longitude": detail_dict.get("longitude"),
        }
    slim_arrivals: list[dict[str, Any]] = []
    for raw in raw_arrivals[:_SLIM_STOP_ARRIVALS_LIMIT]:
        dumped = _dump(raw)
        slim_arrivals.append(
            {
                "route_code": dumped.get("route_code", ""),
                "destination": "",
                "eta_minutes": dumped.get("eta_minutes"),
                "eta_raw": dumped.get("eta_raw", ""),
                "plate": None,
                "kapino": None,
                "amenities": None,
            }
        )
    return {
        "detail": slim_detail,
        "arrivals": slim_arrivals,
        "arrivals_updated_at": arrivals_updated_at,
        "total_arrivals": len(raw_arrivals),
        "error": err_msg,
    }


def _project_slim_route_data(
    metadata_list: list[dict[str, Any]],
    schedule_list: list[Any],
    err_msg: str | None,
) -> dict[str, Any]:
    """Build a compact wire payload (~300 B) for Home RouteTickerRow from full cached schedule."""
    return {
        "metadata": metadata_list,
        "schedule": routes_router.project_schedule_lite(schedule_list),
        "error": err_msg,
    }


def _encode_ndjson_line(frame: dict[str, Any]) -> bytes:
    return (json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


async def _resolve_nearby_and_targets(
    payload: HomeBundleRequest,
) -> tuple[list[dict[str, Any]], list[str]]:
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
        seen = set(target_stops) | set(payload.exclude_stop_codes)
        for s in nearby_items[: min(payload.nearby_limit, 5)]:
            code = str(s.get("stop_code") or "").strip()
            if code and code not in seen and len(target_stops) < _MAX_TOTAL_STOPS_HYDRATED:
                seen.add(code)
                target_stops.append(code)
    return nearby_items, target_stops


async def _fetch_global_notices_if_enabled(include: bool) -> list[dict[str, Any]]:
    if not include:
        return []
    notices = await cache_get_stale_ok(GLOBAL_NOTICES_CACHE_KEY)
    return [_dump(n) for n in (notices or [])]


async def _fetch_official_announcements_data() -> dict[str, Any] | None:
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


@router.post("/bundle", response_model=HomeBundleResponse)
@limiter.limit("240/minute")
async def get_home_bundle(request: Request, payload: HomeBundleRequest) -> HomeBundleResponse:
    """Return pinned/favorite/recent stops, nearby stops, route tickers, and notices in 1 request."""
    sem = asyncio.Semaphore(max(1, int(settings.bundle_max_concurrency)))
    nearby_items, target_stops = await _resolve_nearby_and_targets(payload)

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
                raw_arrivals = await _call_fetch_stop_arrivals(dcode)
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

    async def _fetch_official() -> dict[str, Any] | None:
        if not payload.include_official_announcements:
            return None
        return await _fetch_official_announcements_data()

    stop_results, route_results, global_notices, official_announcements = await asyncio.gather(
        asyncio.gather(*(_hydrate_stop(code) for code in target_stops)),
        asyncio.gather(*(_hydrate_route(code) for code in payload.route_codes)),
        _fetch_global_notices_if_enabled(payload.include_global_notices),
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


class _TrackedBundleStreamResponse(StreamingResponse):
    """StreamingResponse that guarantees active-stream slot release across the full ASGI lifecycle."""

    def __init__(self, *args: Any, on_release: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._on_release = on_release

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._on_release()

    def __del__(self) -> None:
        try:
            self._on_release()
        except Exception:
            pass


@router.post("/bundle/stream")
@limiter.limit("240/minute")
async def stream_home_bundle(request: Request, payload: HomeBundleRequest):  # noqa: C901
    """Stream viewport Home bundle items progressively as NDJSON lines.

    Emits `meta` immediately (~15-25 ms), then streams `stop`, `route`, and
    optional `official` frames in completion order while warming full canonical
    server caches for instant follow-up StopPage / RoutePage clicks.
    """
    global _active_streams  # noqa: PLW0603

    max_streams = max(1, int(settings.bundle_max_active_streams))
    if _active_streams >= max_streams:
        _stream_busy_rejects.append(time.monotonic())
        return JSONResponse(
            status_code=503,
            content={"detail": "Home bundle stream capacity temporarily saturated."},
            headers={"Retry-After": "2", "X-IETT-Stream-Busy": "1"},
        )

    _active_streams += 1
    slot_released = False

    def _release_slot() -> None:
        nonlocal slot_released
        global _active_streams  # noqa: PLW0603
        if not slot_released:
            slot_released = True
            _active_streams = max(0, _active_streams - 1)

    req_id = uuid.uuid4().hex[:12]
    gov_status = ntcapi_client.get_governor_status()
    gov_state = "cooldown" if gov_status.get("cooldown_active") else "ok"

    async def _stream() -> AsyncIterator[bytes]:
        t0 = time.monotonic()
        deadline = t0 + max(1.0, float(settings.bundle_stream_deadline_seconds))
        sem = asyncio.Semaphore(max(1, int(settings.bundle_max_concurrency)))

        ok_count = 0
        error_count = 0
        cache_hits = 0
        ntcapi_calls = 0
        timed_out_count = 0
        aborted = False
        ttfl_ms = 0.0
        first_stop_ms: float | None = None
        nearby_hydrated = 0

        # Track tasks that have genuinely entered an uncached upstream fetch so disconnect
        # cancels queued/detail/unstarted tasks immediately and only shields active leaders.
        task_in_upstream: dict[asyncio.Task[tuple[dict[str, Any], bool, bool]], bool] = {}

        def _on_detached_done(done_t: asyncio.Task[Any]) -> None:
            _detached_warm_tasks.discard(done_t)
            if not done_t.cancelled():
                done_t.exception()

        def _cleanup_pending(pending: set[asyncio.Task[tuple[dict[str, Any], bool, bool]]]) -> None:
            for t in pending:
                if not task_in_upstream.get(t, False):
                    t.cancel()
                elif len(_detached_warm_tasks) < MAX_BG_REFRESH_TASKS:
                    _detached_warm_tasks.add(t)
                    t.add_done_callback(_on_detached_done)
                else:
                    t.cancel()

        pending_tasks: set[asyncio.Task[tuple[dict[str, Any], bool, bool]]] = set()

        try:
            meta_timeout = max(0.2, min(4.0, deadline - time.monotonic()))
            try:
                nearby_items, target_stops = await asyncio.wait_for(
                    _resolve_nearby_and_targets(payload),
                    timeout=meta_timeout,
                )
            except (TimeoutError, asyncio.TimeoutError):
                logger.warning(
                    "home/bundle/stream nearby metadata timed out after %.1fs", meta_timeout
                )
                nearby_items = []
                target_stops = list(payload.stop_codes)

            nearby_hydrated = max(0, len(target_stops) - len(payload.stop_codes))
            global_notices = await _fetch_global_notices_if_enabled(payload.include_global_notices)

            meta_frame = {
                "type": "meta",
                "req_id": req_id,
                "server_time": _build_server_time(),
                "nearby": nearby_items,
                "global_notices": global_notices,
            }
            ttfl_ms = round((time.monotonic() - t0) * 1000.0, 1)
            yield _encode_ndjson_line(meta_frame)

            async def _run_stop(dcode: str) -> tuple[dict[str, Any], bool, bool]:
                async with sem:
                    was_warm = cache_is_warm(f"stops:arrivals:{dcode}")
                    detail_dict: dict[str, Any] | None = None
                    raw_arrivals: list[Any] = []
                    arrivals_updated_at: str | None = None
                    err_msg: str | None = None

                    mem_info = get_stop_info_by_code(dcode)
                    if mem_info and mem_info.get("stop_name"):
                        detail_dict = {
                            "dcode": dcode,
                            "name": mem_info["stop_name"],
                            "latitude": mem_info.get("latitude"),
                            "longitude": mem_info.get("longitude"),
                            "direction": mem_info.get("direction"),
                            "district": mem_info.get("district"),
                        }
                        # Warm stops:detail:{dcode} only when coordinates are valid so StopPage
                        # never caches a coordinate-less entry for 24h.
                        if (
                            detail_dict.get("latitude") not in (None, 0.0)
                            and detail_dict.get("longitude") not in (None, 0.0)
                            and not cache_is_warm(f"stops:detail:{dcode}")
                        ):
                            await cache_set(
                                f"stops:detail:{dcode}",
                                detail_dict,
                                settings.cache_ttl_stops,
                                settings.cache_stale_ttl,
                                jitter=True,
                            )
                    else:
                        if await request.is_disconnected():
                            raise asyncio.CancelledError
                        try:
                            detail_dict = await stops_router.fetch_stop_detail_data(dcode)
                        except Exception as exc:
                            err_msg = type(exc).__name__

                    if not was_warm:
                        if await request.is_disconnected():
                            raise asyncio.CancelledError
                        current = asyncio.current_task()
                        if current is not None:
                            task_in_upstream[current] = True  # type: ignore[index]

                    stamp: dict[str, float] = {}
                    token = cache_hit_time.set(stamp)
                    try:
                        raw_arrivals = list(await _call_fetch_stop_arrivals(dcode))
                        if "hit_time" in stamp:
                            arrivals_updated_at = datetime.datetime.fromtimestamp(
                                stamp["hit_time"], datetime.timezone.utc
                            ).isoformat()
                    except Exception as exc:
                        err_msg = type(exc).__name__
                    finally:
                        cache_hit_time.reset(token)

                    frame = {
                        "type": "stop",
                        "code": dcode,
                        "cached": was_warm,
                        "data": _project_slim_stop_data(
                            detail_dict, raw_arrivals, arrivals_updated_at, err_msg
                        ),
                    }
                    return frame, was_warm, err_msg is not None

            async def _run_route(hat_kodu: str) -> tuple[dict[str, Any], bool, bool]:
                async with sem:
                    was_warm = cache_is_warm(f"routes:schedule:{hat_kodu}") and cache_is_warm(
                        f"routes:meta:{hat_kodu}"
                    )
                    if not was_warm:
                        if await request.is_disconnected():
                            raise asyncio.CancelledError
                        current = asyncio.current_task()
                        if current is not None:
                            task_in_upstream[current] = True  # type: ignore[index]

                    metadata_list: list[dict[str, Any]] = []
                    schedule_list: list[Any] = []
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
                            schedule_list = list(sched_res)
                    except Exception as exc:
                        err_msg = type(exc).__name__

                    frame = {
                        "type": "route",
                        "code": hat_kodu,
                        "cached": was_warm,
                        "data": _project_slim_route_data(metadata_list, schedule_list, err_msg),
                    }
                    return frame, was_warm, err_msg is not None

            async def _run_official() -> tuple[dict[str, Any], bool, bool]:
                was_warm = cache_is_warm("announcements:official:0")
                if not was_warm:
                    if await request.is_disconnected():
                        raise asyncio.CancelledError
                    current = asyncio.current_task()
                    if current is not None:
                        task_in_upstream[current] = True  # type: ignore[index]
                data = await _fetch_official_announcements_data()
                frame = {"type": "official", "cached": was_warm, "data": data}
                return frame, was_warm, data is None

            for code in target_stops:
                t = asyncio.create_task(_run_stop(code))
                task_in_upstream[t] = False
                pending_tasks.add(t)

            for code in payload.route_codes:
                t = asyncio.create_task(_run_route(code))
                task_in_upstream[t] = False
                pending_tasks.add(t)

            if payload.include_official_announcements:
                t = asyncio.create_task(_run_official())
                task_in_upstream[t] = False
                pending_tasks.add(t)

            while pending_tasks:
                if await request.is_disconnected():
                    aborted = True
                    break

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out_count = len(pending_tasks)
                    break

                done, pending_tasks = await asyncio.wait(
                    pending_tasks,
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    timed_out_count = len(pending_tasks)
                    break

                for finished in done:
                    try:
                        frame, was_warm, had_error = finished.result()
                    except asyncio.CancelledError:
                        continue
                    except Exception as exc:
                        error_count += 1
                        logger.warning("home/bundle/stream task error: %s", type(exc).__name__)
                        continue

                    if was_warm:
                        cache_hits += 1
                    elif frame.get("type") in ("stop", "route"):
                        ntcapi_calls += 1

                    if had_error:
                        error_count += 1
                    else:
                        ok_count += 1

                    if frame.get("type") == "stop" and first_stop_ms is None:
                        first_stop_ms = round((time.monotonic() - t0) * 1000.0, 1)

                    yield _encode_ndjson_line(frame)

            if not aborted:
                elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
                done_frame = {
                    "type": "done",
                    "req_id": req_id,
                    "ok": ok_count,
                    "errors": error_count,
                    "cached": cache_hits,
                    "timed_out": timed_out_count,
                    "elapsed_ms": elapsed_ms,
                }
                yield _encode_ndjson_line(done_frame)
        except (asyncio.CancelledError, GeneratorExit):
            aborted = True
            raise
        finally:
            if pending_tasks:
                _cleanup_pending(pending_tasks)
            _release_slot()
            ttlb_ms = round((time.monotonic() - t0) * 1000.0, 1)
            _stream_history.append((time.monotonic(), aborted, timed_out_count, ttfl_ms, ttlb_ms))
            logger.info(
                "%s",
                json.dumps(
                    {
                        "event": "home_bundle_complete",
                        "req_id": req_id,
                        "mode": "stream",
                        "stops_req": len(payload.stop_codes),
                        "nearby_hydrated": nearby_hydrated,
                        "routes_req": len(payload.route_codes),
                        "cache_hits": cache_hits,
                        "ntcapi_calls": ntcapi_calls,
                        "ttfl_ms": ttfl_ms,
                        "first_stop_ms": first_stop_ms,
                        "ttlb_ms": ttlb_ms,
                        "timed_out": timed_out_count,
                        "aborted": aborted,
                        "errors": error_count,
                    },
                    separators=(",", ":"),
                ),
            )

    return _TrackedBundleStreamResponse(
        _stream(),
        on_release=_release_slot,
        media_type="application/x-ndjson; charset=utf-8",
        headers={
            "Cache-Control": "no-cache, no-store, no-transform",
            "X-Accel-Buffering": "no",
            "X-Request-ID": req_id,
            "X-IETT-Stream": "ndjson-v1",
            "X-IETT-Gov-State": gov_state,
        },
    )
