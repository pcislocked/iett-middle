"""iett-middle — main FastAPI application entry point."""

from __future__ import annotations

import asyncio
import datetime
import hmac
import logging
import sys
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import aiohttp
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from app.config import settings
from app.deps import cancel_fleet_refresh_task, close_session, limiter, set_session
from app.routers import announcements, arac, fleet, garages, routes, stops, traffic

logger = logging.getLogger(__name__)
_outgoing = logging.getLogger("iett.outgoing")
_outgoing.setLevel(logging.INFO)

# ---------------------------------------------------------------------------
# aiohttp trace hooks — prints every outgoing IETT request in the terminal
# ---------------------------------------------------------------------------


def _scrub_trace_value(val: object) -> str:
    """Redact bot tokens and inline credentials before emitting outgoing trace logs."""
    from app.services.telegram_reporter import redact_secrets  # noqa: PLC0415

    return redact_secrets(str(val))


async def _on_request_start(
    session: aiohttp.ClientSession,
    ctx: SimpleNamespace,
    params: aiohttp.TraceRequestStartParams,
) -> None:
    ctx.start_ts = time.monotonic()
    action = params.headers.get("SOAPAction", "")
    suffix = f"  {action}" if action else ""
    _outgoing.info(
        "\033[36m→\033[0m %s %s%s", params.method, _scrub_trace_value(params.url), suffix
    )


async def _on_request_end(
    session: aiohttp.ClientSession,
    ctx: SimpleNamespace,
    params: aiohttp.TraceRequestEndParams,
) -> None:
    elapsed_ms = (time.monotonic() - getattr(ctx, "start_ts", time.monotonic())) * 1000
    status = params.response.status
    size_kb = params.response.content_length
    size_str = f" {size_kb / 1024:.1f}kb" if size_kb else ""
    color = "\033[32m" if status < 400 else "\033[31m"
    safe_url = _scrub_trace_value(params.url)
    if status == 429:
        _outgoing.warning(
            "\033[33m[Upstream RateLimit]\033[0m HTTP 429 received from %s",
            safe_url,
        )
    _outgoing.info(
        "%s←\033[0m %s %s%s  \033[2m%.0fms\033[0m",
        color,
        status,
        safe_url,
        size_str,
        elapsed_ms,
    )


async def _on_request_exception(
    session: aiohttp.ClientSession,
    ctx: SimpleNamespace,
    params: aiohttp.TraceRequestExceptionParams,
) -> None:
    from app.services.soap_router import _sanitize_exception  # noqa: PLC0415

    elapsed_ms = (time.monotonic() - getattr(ctx, "start_ts", time.monotonic())) * 1000
    _outgoing.warning(
        "\033[31m✗\033[0m %s %s  \033[2m%.0fms\033[0m  %s",
        params.method,
        _scrub_trace_value(params.url),
        elapsed_ms,
        _sanitize_exception(params.exception),
    )


def _make_trace_config() -> aiohttp.TraceConfig:
    tc = aiohttp.TraceConfig()
    cast(list[Any], tc.on_request_start).append(_on_request_start)
    cast(list[Any], tc.on_request_end).append(_on_request_end)
    cast(list[Any], tc.on_request_exception).append(_on_request_exception)
    return tc


@asynccontextmanager
async def lifespan(app: FastAPI):  # noqa: ARG001
    import asyncio  # noqa: PLC0415

    from app.services.betterstack_ips import betterstack_ip_refresh_loop  # noqa: PLC0415
    from app.services.cache import sweep_forever  # noqa: PLC0415
    from app.services.fleet_poller import refresh_fleet_forever  # noqa: PLC0415
    from app.services.notice_poller import notice_poll_loop  # noqa: PLC0415
    from app.services.stop_indexer import index_stops_forever  # noqa: PLC0415
    from app.services.watchdog import (  # noqa: PLC0415
        RingBufferLogHandler,
        WatchdogMonitor,
        watchdog_loop,
    )

    app.state.start_time = time.time()

    connector = aiohttp.TCPConnector(
        resolver=aiohttp.ThreadedResolver() if sys.platform == "win32" else None,
        limit=50,
    )
    trace_configs = [_make_trace_config()] if settings.enable_outgoing_trace else []
    http_session = aiohttp.ClientSession(
        connector=connector,
        trace_configs=trace_configs,
        timeout=aiohttp.ClientTimeout(total=20),
        headers={
            "User-Agent": settings.user_agent(via_proxy=False),
            **settings.contact_headers(),
        },
    )
    set_session(http_session)
    from app.deps import reopen_plate_writes, reopen_stop_writes  # noqa: PLC0415
    from app.services import stop_cache, vehicle_cache  # noqa: PLC0415

    vehicle_cache.reopen_connection()
    stop_cache.reopen_connection()
    reopen_plate_writes()
    reopen_stop_writes()
    logger.info("HTTP session started")

    watchdog_handler = RingBufferLogHandler(maxlen=settings.watchdog_log_buffer_lines)
    logging.getLogger().addHandler(watchdog_handler)
    watchdog_monitor = WatchdogMonitor(watchdog_handler)
    app.state.watchdog = watchdog_monitor

    # Keep fleet refreshed in the background. The cadence is derived from the
    # maximum tolerated staleness so the coupling stays explicit.
    fleet_refresh_interval = settings.fleet_cache_max_age
    fleet_refresher = asyncio.create_task(refresh_fleet_forever(fleet_refresh_interval))
    stop_indexer = asyncio.create_task(index_stops_forever())
    cache_sweeper = asyncio.create_task(sweep_forever())
    notice_poller = asyncio.create_task(notice_poll_loop())
    watchdog_task = asyncio.create_task(watchdog_loop(app, watchdog_monitor))
    betterstack_ip_refresher = asyncio.create_task(betterstack_ip_refresh_loop(http_session))

    app.state.bg_tasks = {
        "fleet_refresher": fleet_refresher,
        "stop_indexer": stop_indexer,
        "cache_sweeper": cache_sweeper,
        "notice_poller": notice_poller,
        "watchdog": watchdog_task,
        "betterstack_ip_refresher": betterstack_ip_refresher,
    }

    yield

    betterstack_ip_refresher.cancel()
    try:
        await betterstack_ip_refresher
    except asyncio.CancelledError:
        pass

    watchdog_task.cancel()
    try:
        await watchdog_task
    except asyncio.CancelledError:
        pass
    logging.getLogger().removeHandler(watchdog_handler)

    cache_sweeper.cancel()
    try:
        await cache_sweeper
    except asyncio.CancelledError:
        pass

    notice_poller.cancel()
    try:
        await notice_poller
    except asyncio.CancelledError:
        pass

    fleet_refresher.cancel()
    try:
        await fleet_refresher
    except asyncio.CancelledError:
        pass

    stop_indexer.cancel()
    try:
        await stop_indexer
    except asyncio.CancelledError:
        pass

    await cancel_fleet_refresh_task()
    from app.deps import shutdown_plate_writes, shutdown_stop_writes  # noqa: PLC0415
    from app.services.cache import cancel_background_tasks  # noqa: PLC0415

    await cancel_background_tasks()
    await shutdown_plate_writes()
    await shutdown_stop_writes()
    await close_session()
    from app.services import stop_cache, vehicle_cache  # noqa: PLC0415

    await asyncio.to_thread(vehicle_cache.close_connection, disallow_reopen=True)
    await asyncio.to_thread(stop_cache.close_connection, disallow_reopen=True)
    logger.info("HTTP session and database connections closed")


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
app = FastAPI(
    title="iett-middle",
    description="Smart caching proxy for IETT Istanbul public transit APIs.",
    version=settings.app_version,
    lifespan=lifespan,
)


def _rate_limit_handler(request: Request, exc: RateLimitExceeded):
    from app.deps import get_real_ip  # noqa: PLC0415

    client_ip = get_real_ip(request)
    logger.warning(
        "\033[33m[RateLimit]\033[0m 429 Too Many Requests: %s %s from %s (%s)",
        request.method,
        request.url.path,
        client_ip,
        exc.detail,
    )
    return _rate_limit_exceeded_handler(request, exc)


app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)  # pyright: ignore[reportArgumentType]
app.add_middleware(SlowAPIMiddleware)


@app.middleware("http")
async def add_cache_timestamp_header(request: Request, call_next):
    import datetime

    from app.services.cache import cache_hit_time

    container = {}
    token = cache_hit_time.set(container)
    try:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        hit_time = container.get("hit_time")
        if hit_time is None:
            val = cache_hit_time.get()
            if isinstance(val, (int, float)):
                hit_time = val
        if hit_time is not None:
            iso_time = datetime.datetime.fromtimestamp(
                hit_time, tz=datetime.timezone.utc
            ).isoformat()
            response.headers["X-IETT-Updated-At"] = iso_time
        return response
    finally:
        cache_hit_time.reset(token)


_HEALTH_PATHS = frozenset({"/health", "/healthz", "/v1/health"})
_DOCS_PATHS = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"})


def _has_same_origin_browser_signal(request: Request) -> bool:
    """Verify request carries same-origin Fetch Metadata or a matching same-origin Referer.

    Blocks headerless scripts/scrapers that merely copy X-IETT-Client: iett-pwa while
    preserving compatibility for older browsers (e.g. Safari <16.4) via same-origin Referer.
    """
    from urllib.parse import urlparse  # noqa: PLC0415

    sec_fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
    if sec_fetch_site:
        return sec_fetch_site == "same-origin"

    referer = request.headers.get("Referer", "").strip()
    if not referer:
        return False
    try:
        parsed = urlparse(referer)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    ref_host = parsed.hostname.lower()
    req_host = (request.headers.get("Host", "").split(":", 1)[0]).strip().lower()
    if req_host and ref_host == req_host:
        return True
    return ref_host in settings.effective_allowed_referer_hosts


def _is_authorized_pwa_api_request(request: Request) -> bool:
    """Centralized PWA/internal API access check (extensible for scoped consumers in v0.5.0.3)."""
    expected_token = (settings.internal_api_token or "").strip()
    if expected_token:
        supplied_token = request.headers.get("X-IETT-Internal-Token", "")
        if not hmac.compare_digest(supplied_token, expected_token):
            return False

    if settings.require_pwa_client_header:
        if request.headers.get("Sec-Fetch-Mode", "").lower() == "navigate":
            return False
        if request.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
            return False
        if request.headers.get("X-IETT-Client", "") != "iett-pwa":
            return False
        if settings.require_same_origin_browser_signal and not _has_same_origin_browser_signal(
            request
        ):
            return False

    return True


@app.middleware("http")
async def enforce_internal_api_access(request: Request, call_next):
    """Restrict /v1/* to iett-pwa clients, hide docs in prod, and guard /health* via Better Stack + internal IPs."""
    from app.deps import get_real_ip  # noqa: PLC0415
    from app.services.betterstack_ips import is_health_client_allowed  # noqa: PLC0415

    path = request.url.path

    # 0. Hide OpenAPI / Swagger endpoints in production unless explicitly enabled
    if (
        path in _DOCS_PATHS
        and settings.environment.lower() == "production"
        and not settings.enable_docs
    ):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})

    # 1. Health endpoints: continuously refreshed Better Stack probe IPs + private/internal IPs only
    if path in _HEALTH_PATHS:
        client_ip = get_real_ip(request)
        if not is_health_client_allowed(client_ip):
            return JSONResponse(status_code=403, content={"detail": "Forbidden"})
        return await call_next(request)

    # 2. API endpoints (/v1/* and /time): require optional shared internal token + iett-pwa client signals
    if path.startswith("/v1/") or path == "/time":
        if not _is_authorized_pwa_api_request(request):
            return JSONResponse(status_code=403, content={"detail": "Forbidden"})

    return await call_next(request)


# Register CORSMiddleware last so it executes outermost and attaches CORS headers even on 429s.
# Default allow_origins is empty (same-origin via iett-pwa nginx proxy; no public wildcard CORS).
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.effective_cors_allow_origins,
    allow_methods=["GET", "POST"],
    allow_headers=[
        "Content-Type",
        "Accept",
        "Cache-Control",
        "X-IETT-Client",
        "X-Arac-Session-Key",
    ],
    expose_headers=[
        "X-IETT-Updated-At",
        "X-IETT-Fleet-Snapshot",
        "X-IETT-Announcements-Degraded",
    ],
)


app.include_router(stops.router, prefix="/v1/stops", tags=["stops"])
app.include_router(routes.router, prefix="/v1/routes", tags=["routes"])
app.include_router(fleet.router, prefix="/v1/fleet", tags=["fleet"])
app.include_router(arac.router, prefix="/v1/arac", tags=["arac"])
app.include_router(garages.router, prefix="/v1/garages", tags=["garages"])
app.include_router(traffic.router, prefix="/v1/traffic", tags=["traffic"])
app.include_router(announcements.router, prefix="/v1/announcements", tags=["announcements"])


@app.get("/v1/time", tags=["system"])
@app.get("/time", tags=["system"], include_in_schema=False)
@limiter.limit("120/minute")
async def get_server_time(request: Request):
    """Return the current server time synchronized via NTP (TÜBİTAK UME)."""
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    turkey_tz = datetime.timezone(datetime.timedelta(hours=3))
    now_tr = now_utc.astimezone(turkey_tz)
    now_ts = now_utc.timestamp()
    return {
        "status": "ok",
        "iso": now_utc.isoformat(),
        "time": now_tr.strftime("%H:%M:%S"),
        "date": now_tr.strftime("%Y-%m-%d"),
        "timestamp": int(now_ts),
        "timestamp_ms": int(now_ts * 1000),
        "timezone": "Europe/Istanbul",
        "source": "TÜBİTAK UME NTP",
    }


@app.get("/health", tags=["health"])
@app.get("/healthz", tags=["health"], include_in_schema=False)
@app.get("/v1/health", tags=["health"], include_in_schema=False)
async def health(request: Request):
    import time

    from app.deps import get_fleet_snapshot, get_fleet_updated_at
    from app.services.cache import get_cache_stats

    start_time = getattr(request.app.state, "start_time", time.time())
    uptime_seconds = int(time.time() - start_time)
    bg_tasks = getattr(request.app.state, "bg_tasks", {})

    tasks_status = {}
    is_healthy = True
    for name, task in bg_tasks.items():
        if task.cancelled():
            tasks_status[name] = "cancelled"
        elif task.done():
            exc = task.exception()
            if exc:
                logger.error("Background task %s errored: %s", name, exc)
                tasks_status[name] = "errored"
                is_healthy = False
            else:
                tasks_status[name] = "stopped"
        else:
            tasks_status[name] = "running"

    fleet_updated = get_fleet_updated_at()
    status_str = "ok" if is_healthy else "degraded"

    from app.deps import run_tracked_stop_read, run_tracked_vehicle_read  # noqa: PLC0415
    from app.services import stop_cache, vehicle_cache  # noqa: PLC0415
    from app.services.telegram_reporter import TelegramReporter  # noqa: PLC0415

    vehicle_cache_info, stop_cache_info = await asyncio.gather(
        run_tracked_vehicle_read(vehicle_cache.get_cache_info),
        run_tracked_stop_read(stop_cache.get_cache_info),
    )

    watchdog_monitor = getattr(request.app.state, "watchdog", None)
    watchdog_status = (
        watchdog_monitor.get_status()
        if watchdog_monitor is not None
        else {
            "enabled": bool(settings.enable_telegram_reporter),
            "telegram_configured": TelegramReporter().is_enabled(),
            "active_incidents": [],
            "recent_errors": 0,
            "last_check_at": None,
        }
    )

    return {
        "status": status_str,
        "version": app.version,
        "uptime_seconds": uptime_seconds,
        "fleet": {
            "bus_count": len(get_fleet_snapshot()),
            "updated_at": fleet_updated.isoformat() if fleet_updated else None,
        },
        "background_tasks": tasks_status,
        "cache": get_cache_stats(),
        "persistent_caches": {
            "vehicles": vehicle_cache_info,
            "stops": stop_cache_info,
        },
        "watchdog": watchdog_status,
    }


@app.get("/", include_in_schema=False)
@limiter.limit("60/minute")
async def root(request: Request):
    return {"service": "iett-middle", "docs": "/docs"}
