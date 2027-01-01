"""iett-middle — main FastAPI application entry point."""

from __future__ import annotations

import asyncio
import datetime
import hmac
import json
import logging
import math
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import aiohttp
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import _find_route_handler, _should_exempt, async_check_limits
from starlette.datastructures import MutableHeaders

from app.config import settings
from app.deps import (
    cancel_fleet_refresh_task,
    close_session,
    drain_pending_stop_persistence,
    limiter,
    set_session,
)
from app.routers import (
    announcements,
    arac,
    fleet,
    garages,
    home,
    mcp,
    metrobus,
    routes,
    stops,
    traffic,
)

logger = logging.getLogger(__name__)
_outgoing = logging.getLogger("iett.outgoing")
_outgoing.setLevel(logging.INFO)

_LLMS_TXT_PATH = Path(__file__).resolve().parent.parent / "llms.txt"
_STATIC_DIR = Path(__file__).resolve().parent / "static"
_ICON_PNG_PATH = _STATIC_DIR / "icon-192.png"
_ICON_SVG_PATH = _STATIC_DIR / "logo.svg"
_LLMS_TXT_FALLBACK = (
    "# iett-middle\n\n"
    "Read-only Istanbul IETT transit gateway.\n"
    "MCP: https://iettapi.pcislocked.net/mcp (Streamable HTTP 2025-11-25 / 2025-06-18 / 2025-03-26)\n"
    "Policy: https://iettapi.pcislocked.net/v1/policy\n"
    "Contact: admin@pcislocked.net\n"
)


def _load_llms_txt() -> str:
    try:
        return _LLMS_TXT_PATH.read_text(encoding="utf-8")
    except OSError:
        return _LLMS_TXT_FALLBACK


def _load_static_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


_LLMS_TXT_CONTENT = _load_llms_txt()
_ICON_PNG_BYTES = _load_static_bytes(_ICON_PNG_PATH)
_ICON_SVG_BYTES = _load_static_bytes(_ICON_SVG_PATH)

_rate_limit_warn_last: float | None = None
_rate_limit_warn_suppressed: int = 0


def _log_throttled_rate_limit(method: str, path: str, client_key: str, detail: str) -> None:
    """Emit throttled 429 summary logs so high-volume bursts do not flood container stdout."""
    global _rate_limit_warn_last, _rate_limit_warn_suppressed  # noqa: PLW0603
    now = time.monotonic()
    interval = max(0.0, float(settings.rate_limit_log_interval_seconds))
    if (
        _rate_limit_warn_last is not None
        and interval > 0
        and (now - _rate_limit_warn_last) < interval
    ):
        _rate_limit_warn_suppressed += 1
        return
    suppressed = _rate_limit_warn_suppressed
    _rate_limit_warn_suppressed = 0
    _rate_limit_warn_last = now
    suffix = f" (+{suppressed} suppressed)" if suppressed else ""
    logger.warning(
        "\033[33m[RateLimit]\033[0m 429 Too Many Requests: %s %s from %s (%s)%s",
        method,
        path,
        client_key,
        detail,
        suffix,
    )


class _SuppressHighVolumeStatusFilter(logging.Filter):
    """Drop repetitive 403/429 access records and strip query strings in production."""

    def filter(self, record: logging.LogRecord) -> bool:
        if settings.environment.lower() != "production":
            return True
        args = record.args
        if isinstance(args, tuple) and len(args) >= 5:
            if args[4] in (403, 429):
                return False
            path_arg = args[2]
            if isinstance(path_arg, str) and "?" in path_arg:
                scrubbed = path_arg.split("?", 1)[0]
                record.args = (*args[:2], scrubbed, *args[3:])
        return True


class _AppStdoutHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """Marker StreamHandler emitting `app.*` INFO records to container stdout."""


class _StructuredStdoutFormatter(logging.Formatter):
    """Emit pure single-line JSON when the log message is a JSON object, else delegate/format."""

    def __init__(
        self,
        fmt: str | None = None,
        datefmt: str | None = None,
        *,
        base_formatter: logging.Formatter | None = None,
    ) -> None:
        super().__init__(fmt, datefmt)
        self._base_formatter = base_formatter

    def format(self, record: logging.LogRecord) -> str:
        msg = record.getMessage()
        stripped = msg.strip()
        if stripped.startswith("{") and stripped.endswith("}") and "\n" not in stripped:
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    parsed.setdefault("level", record.levelname.lower())
                    parsed.setdefault("logger", record.name)
                    return json.dumps(parsed, ensure_ascii=False)
            except Exception:
                pass
        if self._base_formatter is not None:
            return self._base_formatter.format(record)
        return super().format(record)


def _is_console_stream_handler(handler: logging.Handler) -> bool:
    if isinstance(handler, _AppStdoutHandler):
        return True
    if not isinstance(handler, logging.StreamHandler) or isinstance(handler, logging.FileHandler):
        return False
    return getattr(handler, "stream", None) in (sys.stdout, sys.stderr)


def _configure_app_stdout_logging() -> None:
    """Ensure `app.*` INFO logs (e.g. home_bundle_complete, watchdog_incident) reach stdout as JSON."""
    app_logger = logging.getLogger("app")
    if app_logger.level == logging.NOTSET or app_logger.level > logging.INFO:
        app_logger.setLevel(logging.INFO)
    root_logger = logging.getLogger()
    console_handlers = [
        h for h in (*app_logger.handlers, *root_logger.handlers) if _is_console_stream_handler(h)
    ]
    if not console_handlers:
        handler = _AppStdoutHandler(sys.stdout)
        handler.setLevel(logging.INFO)
        handler.setFormatter(_StructuredStdoutFormatter("%(levelname)s:%(name)s:%(message)s"))
        app_logger.addHandler(handler)
    else:
        for handler in console_handlers:
            if not isinstance(handler.formatter, _StructuredStdoutFormatter):
                handler.setFormatter(
                    _StructuredStdoutFormatter(
                        "%(levelname)s:%(name)s:%(message)s",
                        base_formatter=handler.formatter,
                    )
                )


def _configure_high_volume_log_suppression() -> None:
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _SuppressHighVolumeStatusFilter) for f in access_logger.filters):
        access_logger.addFilter(_SuppressHighVolumeStatusFilter())
    logging.getLogger("slowapi").setLevel(logging.ERROR)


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
    elapsed_ms = (time.monotonic() - getattr(ctx, "start_ts", time.monotonic())) * 1000
    _outgoing.warning(
        "\033[31m✗\033[0m %s %s  \033[2m%.0fms\033[0m  %s",
        params.method,
        _scrub_trace_value(params.url),
        elapsed_ms,
        _scrub_trace_value(params.exception),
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

    from app.services import route_cache  # noqa: PLC0415
    from app.services.betterstack_ips import betterstack_ip_refresh_loop  # noqa: PLC0415
    from app.services.cache import sweep_forever  # noqa: PLC0415
    from app.services.external_policy import init_external_policy  # noqa: PLC0415
    from app.services.fleet_poller import refresh_fleet_forever  # noqa: PLC0415
    from app.services.notice_poller import notice_poll_loop  # noqa: PLC0415
    from app.services.stop_indexer import index_stops_forever  # noqa: PLC0415
    from app.services.watchdog import (  # noqa: PLC0415
        RingBufferLogHandler,
        WatchdogMonitor,
        watchdog_loop,
    )

    app.state.start_time = time.time()
    _configure_app_stdout_logging()
    _configure_high_volume_log_suppression()
    init_external_policy()
    if settings.enable_external_api_surface and settings.environment.lower() == "production":
        if (
            not (settings.internal_api_token or "").strip()
            or not settings.trusted_proxy_ips.strip()
        ):
            raise RuntimeError(
                "Unsafe hosted external configuration: ENABLE_EXTERNAL_API_SURFACE=true in "
                "production requires explicit INTERNAL_API_TOKEN and TRUSTED_PROXY_IPS."
            )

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
    logger.info("HTTP session started")

    try:
        route_preload = await asyncio.to_thread(route_cache.preload_in_memory)
        logger.info("Preloaded persistent route cache: %s", route_preload)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to preload persistent route cache: %s", exc)

    try:
        from app.services import vehicle_cache as _vc_preload  # noqa: PLC0415

        vehicle_preload = await asyncio.to_thread(_vc_preload.preload_in_memory)
        logger.info("Preloaded persistent vehicle cache: %d mappings", vehicle_preload)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to preload persistent vehicle cache: %s", exc)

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
    route_trickle_task: asyncio.Task[Any] | None = (
        asyncio.create_task(route_cache.route_trickle_loop())
        if settings.enable_route_cache_trickle
        else None
    )

    bg_tasks: dict[str, asyncio.Task[Any]] = {
        "fleet_refresher": fleet_refresher,
        "stop_indexer": stop_indexer,
        "cache_sweeper": cache_sweeper,
        "notice_poller": notice_poller,
        "watchdog": watchdog_task,
        "betterstack_ip_refresher": betterstack_ip_refresher,
    }
    if route_trickle_task is not None:
        bg_tasks["route_trickle"] = route_trickle_task
    app.state.bg_tasks = bg_tasks

    yield

    if route_trickle_task is not None:
        route_trickle_task.cancel()
        try:
            await route_trickle_task
        except asyncio.CancelledError:
            pass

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
    from app.routers.home import cancel_home_stream_bg_tasks  # noqa: PLC0415
    from app.routers.stops import cancel_plate_enrichment_tasks  # noqa: PLC0415
    from app.services.cache import cancel_background_tasks  # noqa: PLC0415

    await cancel_home_stream_bg_tasks()
    await cancel_plate_enrichment_tasks()
    await cancel_background_tasks()
    await drain_pending_stop_persistence()
    await close_session()
    from app.services import stop_cache, vehicle_cache  # noqa: PLC0415

    await asyncio.to_thread(route_cache.close_all_connections)
    await asyncio.to_thread(vehicle_cache.close_connection)
    await asyncio.to_thread(stop_cache.close_connection)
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
    from app.deps import get_rate_limit_key  # noqa: PLC0415

    client_key = get_rate_limit_key(request)
    _log_throttled_rate_limit(request.method, request.url.path, client_key, str(exc.detail))
    response = _rate_limit_exceeded_handler(request, exc)
    if "retry-after" not in response.headers:
        view_rate_limit = getattr(request.state, "view_rate_limit", None)
        if view_rate_limit is not None:
            try:
                stats = request.app.state.limiter.limiter.get_window_stats(
                    view_rate_limit[0], *view_rate_limit[1]
                )
                retry_after = max(1, math.ceil(stats.reset_time - time.time()))
                response.headers["Retry-After"] = str(retry_after)
            except Exception:
                pass
    return response


def _external_budget_handler(request: Request, exc: Exception):  # noqa: ARG001
    from app.services.external_policy import build_rate_limit_429_response  # noqa: PLC0415

    return build_rate_limit_429_response(
        retry_after=60,
        message=(
            "External live-data upstream budget is temporarily exhausted to protect PWA "
            "reliability. Wait 60 seconds before retrying."
        ),
    )


from app.services.ntcapi_client import ExternalNtcApiBudgetError  # noqa: E402

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)  # pyright: ignore[reportArgumentType]
app.add_exception_handler(ExternalNtcApiBudgetError, _external_budget_handler)


class _SafeSlowAPIASGIMiddleware:
    """Streaming-safe pure ASGI SlowAPI middleware.

    Avoids Starlette BaseHTTPMiddleware stream piping and slowapi's built-in
    SlowAPIASGIMiddleware bug where http.response.start is re-emitted on every
    http.response.body chunk for multi-chunk streaming responses.
    """

    def __init__(self, app_asgi: Any) -> None:
        self._app = app_asgi

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        _app = scope["app"]
        app_limiter = _app.state.limiter
        if not app_limiter.enabled:
            await self._app(scope, receive, send)
            return

        handler = _find_route_handler(_app.routes, scope)
        if _should_exempt(app_limiter, handler):
            await self._app(scope, receive, send)
            return

        request = Request(scope, receive=receive, send=send)
        error_response, should_inject_headers = await async_check_limits(
            app_limiter, request, handler, _app
        )
        if error_response is not None:
            await error_response(scope, receive, send)
            return

        if not should_inject_headers:
            await self._app(scope, receive, send)
            return

        headers_injected = False

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal headers_injected
            if not headers_injected and message.get("type") == "http.response.start":
                headers_injected = True
                headers = MutableHeaders(scope=message)
                view_rate_limit = getattr(request.state, "view_rate_limit", None)
                if view_rate_limit is not None:
                    app_limiter._inject_asgi_headers(headers, view_rate_limit)
            await send(message)

        await self._app(scope, receive, send_wrapper)


class _SecurityAndCacheHeadersASGIMiddleware:
    """Pure ASGI middleware attaching security headers and X-IETT-Updated-At without stream buffering."""

    def __init__(self, app_asgi: Any) -> None:
        self._app = app_asgi

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        from app.services.cache import cache_hit_time  # noqa: PLC0415

        container: dict[str, Any] = {}
        token = cache_hit_time.set(container)

        async def send_wrapper(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                hit_time = container.get("hit_time")
                if hit_time is None:
                    val = cache_hit_time.get()
                    if isinstance(val, (int, float)):
                        hit_time = val
                if hit_time is not None:
                    iso_time = datetime.datetime.fromtimestamp(
                        hit_time, tz=datetime.timezone.utc
                    ).isoformat()
                    headers["X-IETT-Updated-At"] = iso_time
            await send(message)

        try:
            await self._app(scope, receive, send_wrapper)
        finally:
            cache_hit_time.reset(token)


_HEALTH_PATHS = frozenset({"/health", "/healthz", "/v1/health"})
_DOCS_PATHS = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"})
_PUBLIC_DISCOVERY_PATHS = frozenset(
    {"/", "/llms.txt", "/v1/policy", "/icon.png", "/icon.svg", "/favicon.ico"}
)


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
    """Verify privileged PWA/internal API access (requires trusted proxy peer when token is set)."""
    from app.deps import is_trusted_pwa_proxy_peer  # noqa: PLC0415

    # Requests explicitly presenting X-API-Key on an external-enabled deployment must always
    # be evaluated by the external policy engine rather than silently inheriting PWA priority.
    if settings.enable_external_api_surface and "x-api-key" in request.headers:
        return False

    expected_token = (settings.internal_api_token or "").strip()
    peer_host = request.client.host if request.client else None
    if settings.trusted_pwa_proxy_ips.strip() and not is_trusted_pwa_proxy_peer(peer_host):
        return False
    if expected_token:
        if not is_trusted_pwa_proxy_peer(peer_host):
            return False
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


class _InternalApiAccessASGIMiddleware:
    """Pure ASGI middleware partitioning PWA vs external API/MCP surfaces, hiding prod docs, and guarding /health*."""

    def __init__(self, app_asgi: Any) -> None:
        self._app = app_asgi

    async def __call__(  # noqa: C901, PLR0911
        self, scope: dict[str, Any], receive: Any, send: Any
    ) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        from app.deps import get_client_country, get_real_ip  # noqa: PLC0415
        from app.services import external_policy  # noqa: PLC0415
        from app.services.betterstack_ips import is_health_client_allowed  # noqa: PLC0415
        from app.services.ntcapi_client import request_surface  # noqa: PLC0415

        request = Request(scope, receive=receive)
        path = request.url.path
        surface_token = request_surface.set("pwa")
        try:
            # 0. Hide OpenAPI / Swagger endpoints in production unless explicitly enabled
            if (
                path in _DOCS_PATHS
                and settings.environment.lower() == "production"
                and not settings.enable_docs
            ):
                await JSONResponse(status_code=404, content={"detail": "Not Found"})(
                    scope, receive, send
                )
                return

            # 1. Health endpoints: continuously refreshed Better Stack probe IPs + private/internal IPs only
            if path in _HEALTH_PATHS:
                client_ip = get_real_ip(request)
                if not is_health_client_allowed(client_ip):
                    await JSONResponse(status_code=403, content={"detail": "Forbidden"})(
                        scope, receive, send
                    )
                    return
                await self._app(scope, receive, send)
                return

            # 2. Public zero-upstream discovery endpoints
            if path in _PUBLIC_DISCOVERY_PATHS and request.method in {"GET", "HEAD"}:
                await self._app(scope, receive, send)
                return

            # 3. Streamable HTTP MCP surface (handled directly by app.routers.mcp)
            if path == "/mcp":
                request_surface.set("external")
                request.state.surface = "external"
                await self._app(scope, receive, send)
                return

            # 4. API endpoints (/v1/* and /time): PWA priority surface vs controlled external surface
            if path.startswith("/v1/") or path == "/time":
                if _is_authorized_pwa_api_request(request):
                    request.state.surface = "pwa"
                    request.state.rate_limit_key = get_real_ip(request)
                    await self._app(scope, receive, send)
                    return

                if not settings.enable_external_api_surface:
                    await external_policy.build_generic_403_response()(scope, receive, send)
                    return

                request_surface.set("external")
                request.state.surface = "external"
                client_ip = get_real_ip(request)
                country = get_client_country(request)

                principal, deny_status = external_policy.resolve_external_auth(
                    request,
                    client_ip=client_ip,
                    country=country,
                    transport="rest",
                )
                if deny_status == 429:
                    await external_policy.build_rate_limit_429_response(
                        retry_after=60,
                        message="Too many failed authentication attempts. Wait 60 seconds before retrying.",
                    )(scope, receive, send)
                    return
                if deny_status is not None or principal is None:
                    await external_policy.build_generic_403_response()(scope, receive, send)
                    return

                if not external_policy.is_external_rest_path_allowed(
                    request.method, path, request.query_params
                ):
                    await external_policy.build_generic_403_response()(scope, receive, send)
                    return

                canonical_routes = external_policy.extract_canonical_routes_from_path(
                    path, request.query_params
                )
                if not external_policy.is_path_allowed_for_principal(
                    principal, path, canonical_routes
                ):
                    await external_policy.build_generic_403_response()(scope, receive, send)
                    return

                if canonical_routes:
                    from app.deps import check_routes_cardinality  # noqa: PLC0415

                    if not check_routes_cardinality(
                        principal.principal_id,
                        canonical_routes,
                        limit=principal.distinct_routes_5m,
                    ):
                        _log_throttled_rate_limit(
                            request.method,
                            path,
                            principal.principal_id,
                            f"{principal.distinct_routes_5m} distinct routes/5m",
                        )
                        await external_policy.build_rate_limit_429_response(
                            retry_after=60,
                            message="Too many distinct routes queried in a short window. Wait before retrying.",
                        )(scope, receive, send)
                        return

                if not external_policy.check_principal_rpm(principal.principal_id, principal.rpm):
                    _log_throttled_rate_limit(
                        request.method, path, principal.principal_id, f"{principal.rpm}/minute"
                    )
                    await external_policy.build_rate_limit_429_response(
                        retry_after=60,
                        message="External API rate limit exceeded. Wait 60 seconds before retrying.",
                    )(scope, receive, send)
                    return

                request.state.external_principal = principal
                request.state.rate_limit_key = principal.principal_id
                if principal.auth_mode == "legacy_grace":

                    async def legacy_send_wrapper(message: dict[str, Any]) -> None:
                        if message.get("type") == "http.response.start":
                            external_policy.apply_legacy_deprecation_headers(
                                MutableHeaders(scope=message), principal
                            )
                        await send(message)

                    await self._app(scope, receive, legacy_send_wrapper)
                    return

                await self._app(scope, receive, send)
                return

            await self._app(scope, receive, send)
        finally:
            request_surface.reset(surface_token)


# Register pure ASGI middleware stack (Starlette add_middleware is LIFO, so execution order
# outermost -> innermost is: _RestOnlyCORSMiddleware -> _InternalApiAccessASGIMiddleware ->
# _SecurityAndCacheHeadersASGIMiddleware -> _SafeSlowAPIASGIMiddleware -> Router).
app.add_middleware(_SafeSlowAPIASGIMiddleware)  # pyright: ignore[reportArgumentType]
app.add_middleware(_SecurityAndCacheHeadersASGIMiddleware)  # pyright: ignore[reportArgumentType]
app.add_middleware(_InternalApiAccessASGIMiddleware)  # pyright: ignore[reportArgumentType]


class _RestOnlyCORSMiddleware:
    """Apply global REST CORS while letting /mcp manage its own strict Origin/preflight policy."""

    def __init__(self, app_asgi: Any, **cors_kwargs: Any) -> None:
        self._app = app_asgi
        self._cors = CORSMiddleware(app_asgi, **cors_kwargs)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and scope.get("path") == "/mcp":
            await self._app(scope, receive, send)
            return
        await self._cors(scope, receive, send)


# Register REST-only CORSMiddleware outermost so CORS headers attach to REST 429s
# without intercepting /mcp browser preflight requests.
app.add_middleware(
    _RestOnlyCORSMiddleware,  # pyright: ignore[reportArgumentType]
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
        "X-IETT-Stream",
        "X-IETT-Gov-State",
        "X-IETT-Stream-Busy",
    ],
)


app.include_router(stops.router, prefix="/v1/stops", tags=["stops"])
app.include_router(routes.router, prefix="/v1/routes", tags=["routes"])
app.include_router(fleet.router, prefix="/v1/fleet", tags=["fleet"])
app.include_router(arac.router, prefix="/v1/arac", tags=["arac"])
app.include_router(garages.router, prefix="/v1/garages", tags=["garages"])
app.include_router(traffic.router, prefix="/v1/traffic", tags=["traffic"])
app.include_router(announcements.router, prefix="/v1/announcements", tags=["announcements"])
app.include_router(home.router, prefix="/v1/home", tags=["home"])
app.include_router(metrobus.router, prefix="/v1/metrobus", tags=["metrobus"])
app.include_router(mcp.router, tags=["mcp"])


@app.api_route("/llms.txt", methods=["GET", "HEAD"], include_in_schema=False)
@limiter.limit("60/minute")
async def get_llms_txt(request: Request) -> PlainTextResponse:
    """Serve canonical LLM/agent discovery and usage guide (zero upstream calls)."""
    base = settings.external_public_base_url.rstrip("/")
    return PlainTextResponse(
        content=_LLMS_TXT_CONTENT,
        media_type="text/plain; charset=utf-8",
        headers={
            "Cache-Control": "public, max-age=3600",
            "Link": f'<{base}/llms.txt>; rel="canonical"',
        },
    )


@app.api_route("/icon.png", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
@limiter.limit("120/minute")
async def get_brand_icon_png(request: Request) -> Response:
    """Serve same-origin 192x192 PNG brand icon for MCP clients and favicons."""
    if not _ICON_PNG_BYTES:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return Response(
        content=_ICON_PNG_BYTES if request.method == "GET" else b"",
        media_type="image/png",
        headers={
            "Cache-Control": "public, max-age=86400",
            "Access-Control-Allow-Origin": "*",
            "Content-Length": str(len(_ICON_PNG_BYTES)),
        },
    )


@app.api_route("/icon.svg", methods=["GET", "HEAD"], include_in_schema=False)
@limiter.limit("120/minute")
async def get_brand_icon_svg(request: Request) -> Response:
    """Serve same-origin SVG brand icon for MCP clients."""
    if not _ICON_SVG_BYTES:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return Response(
        content=_ICON_SVG_BYTES if request.method == "GET" else b"",
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "public, max-age=86400",
            "Access-Control-Allow-Origin": "*",
            "Content-Length": str(len(_ICON_SVG_BYTES)),
        },
    )


@app.get("/v1/policy", tags=["system"])
@app.head("/v1/policy", tags=["system"], include_in_schema=False)
@limiter.limit("60/minute")
async def get_usage_policy(request: Request) -> JSONResponse:
    """Return static machine-readable external access and MCP usage policy."""
    base = settings.external_public_base_url.rstrip("/")
    contact = (settings.contact_email or "admin@pcislocked.net").strip()
    return JSONResponse(
        {
            "service": "iett-middle",
            "version": app.version,
            "llms_txt": f"{base}/llms.txt",
            "usage_policy_url": settings.usage_policy_url,
            "proxy_notice_url": settings.proxy_notice_url,
            "contact": contact,
            "rest_access": {
                "auth_header": "X-API-Key",
                "key_required": True,
                "how_to_request": f"Email {contact} with app name, expected req/min, and target routes/stops.",
            },
            "mcp": {
                "enabled": bool(settings.enable_mcp),
                "endpoint": f"{base}/mcp",
                "transport": "streamable-http-stateless",
                "protocol_version": mcp.MCP_PROTOCOL_VERSION,
                "supported_protocol_versions": list(mcp.MCP_SUPPORTED_PROTOCOL_VERSIONS),
                "public_limits": {
                    "tr_rpm": settings.mcp_public_rpm_tr,
                    "tr_distinct_routes_5m": settings.mcp_public_distinct_routes_tr,
                    "foreign_rpm": settings.mcp_public_rpm_foreign,
                    "foreign_distinct_routes_5m": settings.mcp_public_distinct_routes_foreign,
                    "foreign_global_pool_rpm": settings.mcp_public_global_foreign_rpm,
                    "foreign_api_key_required": bool(settings.mcp_require_api_key_for_foreign),
                },
            },
            "attribution": "Contains public sector information licensed under IBB Open Data CC BY 4.0.",
        },
        headers={
            "Cache-Control": "public, max-age=3600",
            "Link": f'<{base}/llms.txt>; rel="describedby"',
        },
    )


@app.get("/v1/time", tags=["system"])
@app.get("/time", tags=["system"], include_in_schema=False)
@limiter.limit("600/minute")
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

    from app.routers.home import get_bundle_stream_stats  # noqa: PLC0415
    from app.services import ntcapi_client, route_cache, stop_cache, vehicle_cache  # noqa: PLC0415
    from app.services.telegram_reporter import TelegramReporter  # noqa: PLC0415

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

    if watchdog_status.get("active_incidents"):
        is_healthy = False
    status_str = "ok" if is_healthy else "degraded"

    try:
        vehicle_cache_info = await asyncio.to_thread(vehicle_cache.get_cache_info)
    except Exception as exc:
        logger.warning("vehicle_cache.get_cache_info failed: %s", type(exc).__name__)
        vehicle_cache_info = {"error": type(exc).__name__}

    try:
        stop_cache_info = await asyncio.to_thread(stop_cache.get_cache_info)
    except Exception as exc:
        logger.warning("stop_cache.get_cache_info failed: %s", type(exc).__name__)
        stop_cache_info = {"error": type(exc).__name__}

    try:
        route_cache_info = await asyncio.to_thread(route_cache.get_cache_stats)
    except Exception as exc:
        logger.warning("route_cache.get_cache_stats failed: %s", type(exc).__name__)
        route_cache_info = {"error": type(exc).__name__}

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
            "routes": route_cache_info,
        },
        "watchdog": watchdog_status,
        "ntcapi_governor": ntcapi_client.get_governor_status(),
        "bundle_stream": get_bundle_stream_stats(),
        "mcp": mcp.get_mcp_stats(),
    }


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
@limiter.limit("60/minute")
async def root(request: Request):
    base = settings.external_public_base_url.rstrip("/")
    return JSONResponse(
        {
            "service": "iett-middle",
            "version": app.version,
            "docs": "/docs" if settings.enable_docs else "/llms.txt",
            "llms_txt": "/llms.txt",
            "policy": "/v1/policy",
            "mcp": "/mcp" if settings.enable_mcp else None,
        },
        headers={
            "Cache-Control": "public, max-age=3600",
            "Link": f'<{base}/llms.txt>; rel="describedby"',
        },
    )
