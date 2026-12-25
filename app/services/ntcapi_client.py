"""Client for the ntcapi.iett.istanbul private API.

All service calls go to POST /service with an {"alias": ..., "data": ...}
body, authenticated with a Bearer token obtained via OAuth2 client_credentials.

Token is cached in-process and refreshed automatically when within 60 s of
expiry.
"""

from __future__ import annotations

import asyncio
import contextvars
import datetime
import json
import logging
import math
import re
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any, Literal

import aiohttp

from app.config import settings
from app.services.normalizers.plate import normalize_plate
from app.utils.http import read_bounded_text
from app.utils.lock import LazyLock

if TYPE_CHECKING:
    from app.models.bus import BusPosition

logger = logging.getLogger(__name__)

_NTC_BASE = "https://ntcapi.iett.istanbul"
_TOKEN_URL = f"{_NTC_BASE}/oauth2/v2/auth"
_SERVICE_URL = f"{_NTC_BASE}/service"
_MAX_TOKEN_BODY_BYTES = 64 * 1024
_MAX_SERVICE_BODY_BYTES = 10 * 1024 * 1024

# ── in-process token cache & global outbound rate governor ─────────────────
_token: str | None = None
_token_expiry: float = 0.0  # monotonic timestamp
_token_lock = LazyLock()

_gov_lock = LazyLock()
_gov_history: deque[float] = deque()
_gov_throttle_events: deque[float] = deque(maxlen=2000)
_gov_429_events: deque[float] = deque(maxlen=2000)
_gov_403_events: deque[float] = deque(maxlen=2000)
_gov_queue_timeout_events: deque[float] = deque(maxlen=2000)
_gov_last_call: float = 0.0
_gov_blocked_until: float = 0.0
_gov_cooldown_reason: str | None = None
_gov_total_blocks: int = 0
_gov_consecutive_timeouts: int = 0
_gov_sem_loop: asyncio.AbstractEventLoop | None = None
_gov_sem: asyncio.Semaphore | None = None
_gov_sem_limit: int = 0

request_surface: contextvars.ContextVar[Literal["pwa", "external"]] = contextvars.ContextVar(
    "request_surface", default="pwa"
)
_ext_history: deque[float] = deque()
_ext_throttle_events: deque[float] = deque(maxlen=2000)
_ext_sem_loop: asyncio.AbstractEventLoop | None = None
_ext_sem: asyncio.Semaphore | None = None
_ext_sem_limit: int = 0


def reset_rate_governor() -> None:
    """Reset global outbound NTCAPI limiter & cooldown state (for tests)."""
    global _gov_last_call, _gov_blocked_until, _gov_consecutive_timeouts  # noqa: PLW0603
    global _gov_cooldown_reason, _gov_total_blocks  # noqa: PLW0603
    global _gov_sem, _gov_sem_loop, _gov_sem_limit  # noqa: PLW0603
    global _ext_sem, _ext_sem_loop, _ext_sem_limit
    _ext_history.clear()
    _ext_throttle_events.clear()
    _ext_sem = None
    _ext_sem_loop = None
    _ext_sem_limit = 0
    _gov_history.clear()
    _gov_throttle_events.clear()
    _gov_429_events.clear()
    _gov_403_events.clear()
    _gov_queue_timeout_events.clear()
    _gov_last_call = 0.0
    _gov_blocked_until = 0.0
    _gov_cooldown_reason = None
    _gov_total_blocks = 0
    _gov_consecutive_timeouts = 0
    _gov_sem = None
    _gov_sem_loop = None
    _gov_sem_limit = 0


def get_governor_status(
    *, window_seconds: float | None = None, now_mono: float | None = None
) -> dict[str, Any]:
    """Return a read-only snapshot of outbound NTCAPI governor telemetry for health/watchdog."""
    now = time.monotonic() if now_mono is None else now_mono
    throttle_window = (
        float(settings.watchdog_ntcapi_throttle_window_seconds)
        if window_seconds is None
        else max(1.0, float(window_seconds))
    )
    throttle_cutoff = now - throttle_window
    recent_throttles = sum(1 for ts in _gov_throttle_events if ts >= throttle_cutoff)
    rolling_5m_cutoff = now - 300.0
    http_429_5m = sum(1 for ts in _gov_429_events if ts >= rolling_5m_cutoff)
    http_403_5m = sum(1 for ts in _gov_403_events if ts >= rolling_5m_cutoff)
    queue_timeouts_5m = sum(1 for ts in _gov_queue_timeout_events if ts >= rolling_5m_cutoff)

    rate_window = max(1.0, float(settings.ntcapi_window_seconds))
    rate_cutoff = now - rate_window
    in_window_requests = sum(1 for ts in _gov_history if ts > rate_cutoff)

    cooldown_remaining = max(0.0, _gov_blocked_until - now)
    cooldown_active = cooldown_remaining > 0.0
    return {
        "cooldown_active": cooldown_active,
        "cooldown_remaining_seconds": round(cooldown_remaining, 1),
        "cooldown_reason": _gov_cooldown_reason if cooldown_active else None,
        "recent_throttles": recent_throttles,
        "throttle_window_seconds": int(throttle_window),
        "in_window_requests": in_window_requests,
        "max_per_window": max(1, int(settings.ntcapi_max_per_window)),
        "burst_size": max(1, int(settings.ntcapi_burst_size)),
        "external_in_window_requests": sum(ts > rate_cutoff for ts in _ext_history),
        "external_max_per_window": max(1, int(settings.external_ntcapi_max_per_window)),
        "external_recent_throttles": sum(ts >= throttle_cutoff for ts in _ext_throttle_events),
        "window_seconds": rate_window,
        "consecutive_timeouts": _gov_consecutive_timeouts,
        "total_blocks": _gov_total_blocks,
        "http_429_5m": http_429_5m,
        "http_403_5m": http_403_5m,
        "queue_timeouts_5m": queue_timeouts_5m,
    }


def _get_concurrency_semaphore() -> asyncio.Semaphore:
    global _gov_sem, _gov_sem_loop, _gov_sem_limit  # noqa: PLW0603
    loop = asyncio.get_running_loop()
    limit = max(1, int(settings.ntcapi_max_concurrency))
    if _gov_sem is None or _gov_sem_loop is not loop or _gov_sem_limit != limit:
        _gov_sem = asyncio.Semaphore(limit)
        _gov_sem_loop = loop
        _gov_sem_limit = limit
    return _gov_sem


def _get_external_semaphore() -> asyncio.Semaphore:
    global _ext_sem, _ext_sem_loop, _ext_sem_limit
    loop = asyncio.get_running_loop()
    limit = max(1, int(settings.external_ntcapi_max_concurrency))
    if _ext_sem is None or _ext_sem_loop is not loop or _ext_sem_limit != limit:
        _ext_sem = asyncio.Semaphore(limit)
        _ext_sem_loop = loop
        _ext_sem_limit = limit
    return _ext_sem


def _parse_retry_after(raw: str | None) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return min(600.0, val)


def _record_upstream_block(status: int, retry_after_header: str | None = None) -> None:
    global _gov_blocked_until, _gov_consecutive_timeouts  # noqa: PLW0603
    global _gov_cooldown_reason, _gov_total_blocks  # noqa: PLW0603
    now = time.monotonic()
    _gov_consecutive_timeouts = 0
    _gov_total_blocks += 1
    if status == 429:
        _gov_429_events.append(now)
    elif status == 403:
        _gov_403_events.append(now)
    base_cooldown = max(1.0, float(settings.ntcapi_ban_cooldown_seconds))
    retry_after = _parse_retry_after(retry_after_header)
    cooldown = max(base_cooldown, retry_after) if retry_after is not None else base_cooldown
    until = now + cooldown
    if until > _gov_blocked_until:
        _gov_blocked_until = until
        _gov_cooldown_reason = f"HTTP {status}"
    rate_window = max(1.0, float(settings.ntcapi_window_seconds))
    in_window = sum(1 for ts in _gov_history if ts > now - rate_window)
    recent_5m = sum(1 for ts in _gov_throttle_events if ts >= now - 300.0)
    logger.warning(
        "%s",
        json.dumps(
            {
                "event": "ntcapi_upstream_block",
                "status": status,
                "retry_after_s": retry_after,
                "cooldown_s": round(cooldown, 1),
                "in_window_requests": in_window,
                "max_per_window": max(1, int(settings.ntcapi_max_per_window)),
                "recent_throttles_5m": recent_5m,
            },
            separators=(",", ":"),
        ),
    )


def _record_upstream_success() -> None:
    global _gov_consecutive_timeouts  # noqa: PLW0603
    _gov_consecutive_timeouts = 0


def _record_connect_or_timeout_failure(exc: BaseException) -> None:
    """Trip direct cooldown after consecutive connect/timeout errors (e.g., TCP blackhole)."""
    global _gov_consecutive_timeouts, _gov_blocked_until  # noqa: PLW0603
    global _gov_cooldown_reason, _gov_total_blocks  # noqa: PLW0603
    _gov_consecutive_timeouts += 1
    threshold = max(1, int(settings.ntcapi_consecutive_timeout_threshold))
    if _gov_consecutive_timeouts >= threshold:
        cooldown = max(1.0, float(settings.ntcapi_ban_cooldown_seconds))
        until = time.monotonic() + cooldown
        _gov_total_blocks += 1
        if until > _gov_blocked_until:
            _gov_blocked_until = until
            _gov_cooldown_reason = f"{_gov_consecutive_timeouts} consecutive {type(exc).__name__}"
        logger.warning(
            "ntcapi: %d consecutive connect/timeout failures (%s) — pausing direct outbound calls for %.0fs",
            _gov_consecutive_timeouts,
            type(exc).__name__,
            cooldown,
        )
        _gov_consecutive_timeouts = 0


def _record_throttle_event(now: float | None = None) -> None:
    _gov_throttle_events.append(time.monotonic() if now is None else now)


def _is_connect_or_timeout_error(exc: BaseException) -> bool:
    return isinstance(
        exc,
        (
            TimeoutError,
            asyncio.TimeoutError,
            aiohttp.ClientConnectorError,
            aiohttp.ServerTimeoutError,
            aiohttp.ClientOSError,
            aiohttp.ClientPayloadError,
        ),
    )


def _ntcapi_timeout() -> aiohttp.ClientTimeout:
    connect = max(0.5, float(settings.ntcapi_connect_timeout))
    total = max(connect, float(settings.ntcapi_total_timeout))
    return aiohttp.ClientTimeout(total=total, connect=connect, sock_connect=connect)


def _ntcapi_base_headers() -> dict[str, str]:
    headers = {"User-Agent": settings.ntcapi_effective_user_agent()}
    headers.update(settings.contact_headers())
    return headers


def _check_dispatch_budget(now: float, window: float, is_external: bool) -> None:
    """Check under _gov_lock, both before queuing and immediately before dispatch."""
    while _ext_history and now - _ext_history[0] >= window:
        _ext_history.popleft()
    if now < _gov_blocked_until:
        remaining = max(1.0, _gov_blocked_until - now)
        raise NtcApiError(
            f"ntcapi outbound calls paused during upstream cooldown ({remaining:.0f}s remaining)"
        )
    if is_external and len(_ext_history) >= max(1, int(settings.external_ntcapi_max_per_window)):
        _ext_throttle_events.append(now)
        raise ExternalNtcApiBudgetError("ntcapi external rate limit budget exhausted")


@asynccontextmanager
async def _acquire_ntcapi_slot() -> AsyncIterator[None]:
    """Share one queue deadline and charge both windows only on dispatch."""
    global _gov_last_call
    is_external = request_surface.get() == "external"
    max_queue_wait = max(0.0, float(settings.ntcapi_max_queue_wait))
    deadline = time.monotonic() + max_queue_wait if max_queue_wait else None
    window = max(1.0, float(settings.ntcapi_window_seconds))
    max_per_window = max(1, int(settings.ntcapi_max_per_window))
    min_interval = max(0.0, float(settings.ntcapi_min_interval))

    async with _gov_lock:
        _check_dispatch_budget(time.monotonic(), window, is_external)

    # The stack releases every acquired slot, including on cancellation between queues.
    async with AsyncExitStack() as slots:
        for external_queue in (True, False) if is_external else (False,):
            sem = _get_external_semaphore() if external_queue else _get_concurrency_semaphore()
            remaining = deadline - time.monotonic() if deadline is not None else None
            try:
                if remaining is not None and remaining <= 0:
                    raise TimeoutError
                async with asyncio.timeout(remaining):
                    await slots.enter_async_context(sem)
            except TimeoutError as exc:
                if external_queue:
                    _ext_throttle_events.append(time.monotonic())
                    raise ExternalNtcApiBudgetError(
                        "ntcapi external concurrency queue congested"
                    ) from exc
                _record_throttle_event()
                _gov_queue_timeout_events.append(time.monotonic())
                raise NtcApiError(
                    f"ntcapi outbound concurrency queue congested (exceeded {max_queue_wait:.1f}s cap)"
                ) from exc

        pwa_burst = max(1, int(settings.ntcapi_burst_size))
        while True:
            async with _gov_lock:
                now = time.monotonic()
                while _gov_history and now - _gov_history[0] >= window:
                    _gov_history.popleft()
                _check_dispatch_budget(now, window, is_external)
                if len(_gov_history) >= max_per_window:
                    _record_throttle_event(now)
                    raise NtcApiError(
                        f"ntcapi outbound rate limit budget exhausted ({max_per_window} req / {window:.0f}s)"
                    )

                if min_interval > 0.0:
                    pwa_floor = now - (pwa_burst * min_interval)
                    prev_slot = (
                        pwa_floor if _gov_last_call == 0.0 else max(_gov_last_call, pwa_floor)
                    )
                    next_bucket_slot = prev_slot + min_interval
                    if is_external:
                        last_actual = _gov_history[-1] if _gov_history else None
                        ready_at = max(
                            next_bucket_slot,
                            (last_actual + min_interval) if last_actual is not None else 0.0,
                            (_gov_last_call + min_interval)
                            if _gov_last_call > now - min_interval
                            else 0.0,
                        )
                        wait_sec = ready_at - now
                    else:
                        wait_sec = next_bucket_slot - now
                    scheduled_at = next_bucket_slot
                else:
                    scheduled_at = now
                    wait_sec = 0.0

                if deadline is not None and now + max(0.0, wait_sec) > deadline:
                    _record_throttle_event(now)
                    _gov_queue_timeout_events.append(now)
                    raise NtcApiError(
                        f"ntcapi outbound pacing queue congested (exceeded {max_queue_wait:.1f}s cap)"
                    )
                if wait_sec <= 0.0:
                    _gov_last_call = scheduled_at
                    _gov_history.append(now)
                    if is_external:
                        _ext_history.append(now)
                    break
            await asyncio.sleep(wait_sec)

        yield


def _normalize_kapino(raw: Any) -> str:
    k = str(raw or "").strip()
    m = re.match(r"^([A-Za-z]{1,2})(\d+)$", k)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return k


async def _ensure_token(session: aiohttp.ClientSession) -> str:
    """Return a valid Bearer token, refreshing if needed."""
    global _token, _token_expiry
    # Fast path: token valid for at least another 60 s
    if _token and time.monotonic() < _token_expiry - 60:
        return _token

    async with _token_lock:
        # Re-check inside the lock (another coroutine may have refreshed)
        if _token and time.monotonic() < _token_expiry - 60:
            return _token

        payload = {
            "client_id": settings.ntcapi_client_id,
            "client_secret": settings.ntcapi_client_secret,
            "grant_type": "client_credentials",
            "scope": settings.ntcapi_scope,
        }
        try:
            async with _acquire_ntcapi_slot():
                async with session.post(
                    _TOKEN_URL,
                    json=payload,
                    headers=_ntcapi_base_headers(),
                    timeout=_ntcapi_timeout(),
                ) as resp:
                    if resp.status in (403, 429):
                        _record_upstream_block(resp.status, resp.headers.get("Retry-After"))
                        text = await read_bounded_text(resp, max_bytes=_MAX_TOKEN_BODY_BYTES)
                        raise NtcApiRateLimitError(
                            f"Token fetch blocked {resp.status}: {text[:200]}"
                        )
                    if resp.status != 200:
                        text = await read_bounded_text(resp, max_bytes=_MAX_TOKEN_BODY_BYTES)
                        _record_upstream_success()
                        raise NtcApiError(f"Token fetch failed {resp.status}: {text[:200]}")
                    raw_body = await read_bounded_text(resp, max_bytes=_MAX_TOKEN_BODY_BYTES)
                    try:
                        data = json.loads(raw_body)
                    except ValueError as exc:
                        raise NtcApiError(f"Token response is not valid JSON: {exc}") from exc
                    _record_upstream_success()
                    if not isinstance(data, dict):
                        raise NtcApiError(
                            f"Token response is not a JSON object: {type(data).__name__}"
                        )
                    access_token = data.get("access_token")
                    if not isinstance(access_token, str) or not access_token:
                        raise NtcApiError(f"Token response missing access_token: {data}")

                    raw_expires_in = data.get("expires_in")
                    raw_expire_date = data.get("expire_date")
                    expires_in_sec = 3600.0
                    if isinstance(raw_expires_in, (int, float)) and not isinstance(
                        raw_expires_in, bool
                    ):
                        if 0 < raw_expires_in <= 86400:
                            expires_in_sec = float(raw_expires_in)
                    elif isinstance(raw_expires_in, str):
                        try:
                            parsed_exp = float(raw_expires_in.strip())
                            if 0 < parsed_exp <= 86400:
                                expires_in_sec = parsed_exp
                        except ValueError:
                            pass
                    elif isinstance(raw_expire_date, (int, float)) and not isinstance(
                        raw_expire_date, bool
                    ):
                        candidate = (float(raw_expire_date) / 1000.0) - time.time()
                        if 60 <= candidate <= 86400:
                            expires_in_sec = candidate

                    _token = access_token
                    _token_expiry = time.monotonic() + expires_in_sec
        except NtcApiError:
            raise
        except Exception as exc:
            if _is_connect_or_timeout_error(exc):
                _record_connect_or_timeout_failure(exc)
            raise NtcApiError(f"Token request failed: {exc}") from exc
        logger.debug("ntcapi: new token obtained, expires at monotonic %s", _token_expiry)
        return str(_token)


async def _invalidate_token(rejected_token: str | None = None) -> None:
    """Clear the cached Bearer token only if it still matches *rejected_token* (or unconditionally if None)."""
    global _token, _token_expiry
    async with _token_lock:
        if rejected_token is None or _token == rejected_token:
            _token = None
            _token_expiry = 0.0


async def _call_service(
    session: aiohttp.ClientSession,
    alias: str,
    data: dict[str, Any],
    *,
    _retried: bool = False,
) -> Any:
    """POST /service with the given alias and data, returning parsed JSON."""
    token = await _ensure_token(session)
    body = {"alias": alias, "data": data}
    retry_401 = False
    try:
        service_headers = _ntcapi_base_headers()
        service_headers["Authorization"] = f"Bearer {token}"
        async with _acquire_ntcapi_slot():
            async with session.post(
                _SERVICE_URL,
                json=body,
                headers=service_headers,
                timeout=_ntcapi_timeout(),
            ) as resp:
                if resp.status == 401 and not _retried:
                    await read_bounded_text(resp, max_bytes=64 * 1024)
                    _record_upstream_success()
                    retry_401 = True
                elif resp.status in (403, 429):
                    _record_upstream_block(resp.status, resp.headers.get("Retry-After"))
                    text = await read_bounded_text(resp, max_bytes=64 * 1024)
                    raise NtcApiRateLimitError(
                        f"Service call '{alias}' blocked {resp.status}: {text[:200]}"
                    )
                elif resp.status != 200:
                    text = await read_bounded_text(resp, max_bytes=64 * 1024)
                    _record_upstream_success()
                    raise NtcApiError(f"Service call '{alias}' failed {resp.status}: {text[:200]}")
                else:
                    raw_body = await read_bounded_text(resp, max_bytes=_MAX_SERVICE_BODY_BYTES)
                    try:
                        parsed = (
                            await asyncio.to_thread(json.loads, raw_body)
                            if len(raw_body) > 32768
                            else json.loads(raw_body)
                        )
                    except ValueError as exc:
                        raise NtcApiError(
                            f"Service call '{alias}' returned invalid JSON: {exc}"
                        ) from exc
                    _record_upstream_success()
                    return parsed
    except NtcApiError:
        raise
    except Exception as exc:
        if _is_connect_or_timeout_error(exc):
            _record_connect_or_timeout_failure(exc)
        raise NtcApiError(f"Service call '{alias}' request failed: {exc}") from exc

    if retry_401:
        await _invalidate_token(token)
        return await _call_service(session, alias, data, _retried=True)


# ── public helpers ─────────────────────────────────────────────────────────


class NtcApiError(Exception):
    """Raised when an ntcapi call fails."""


class NtcApiRateLimitError(NtcApiError):
    """Raised when ntcapi blocks a request with HTTP 429 or 403."""


class ExternalNtcApiBudgetError(NtcApiError):
    """External-only dispatch capacity exhausted."""


async def get_stop_arrivals(
    dcode: str,
    session: aiohttp.ClientSession,
) -> list[dict[str, Any]]:
    """Fetch real-time arrivals at stop *dcode* via the ybs alias.

    Returns raw list of dicts with ybs field names (hatkodu, dakika, saat,
    kapino, son_konum, son_hiz, usb, wifi, klima, engelli …).
    Callers should pass each item through ``normalizers.arrivals.from_ntcapi_ybs``.
    """
    payload = {
        "data": {
            "password": settings.ntcapi_ybs_password,
            "username": settings.ntcapi_ybs_username,
        },
        "method": "POST",
        "path": ["real-time-information", "stop-arrivals", dcode],
    }
    raw: list[dict] = await _call_service(session, "ybs", payload)
    if not isinstance(raw, list):
        return []
    valid: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        if not (item.get("hatkodu") or item.get("saat")):
            logger.warning("ntcapi: skipping arrival item with no route/time: %r", item)
            continue
        valid.append(item)
    return valid


def _toggle_kapino_hyphen(kapino: str) -> str | None:
    """Return hyphen-toggled kapino variant ('M-4742' <-> 'M4742'), or None if unchanged."""
    cleaned = kapino.strip()
    if not cleaned:
        return None
    if "-" in cleaned:
        alt = cleaned.replace("-", "")
    else:
        alt = _normalize_kapino(cleaned)
    return alt if alt and alt != cleaned else None


_YBS_TZ_SUFFIX_RE = re.compile(r"(?:[Zz]|[+-]\d{2}:?\d{2})$")


def _parse_ybs_local_dt(raw: Any) -> datetime.datetime | None:
    """Parse an IETT YBS timestamp in naive Istanbul local clock domain.

    IETT writes Istanbul local time with a bogus ``+0000`` / ``Z`` suffix on both
    ``SISTEMSAATI`` and ``H_GOREV_D_G_GECISZAMANI``. Stripping the trailing offset
    equally from both keeps both timestamps in the same clock domain for exact
    age subtraction.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    stripped = _YBS_TZ_SUFFIX_RE.sub("", text).strip()
    if not stripped:
        return None
    try:
        return datetime.datetime.fromisoformat(stripped.replace(" ", "T"))
    except ValueError:
        pass
    for fmt in ("%d.%m.%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S"):
        try:
            return datetime.datetime.strptime(stripped, fmt)
        except ValueError:
            continue
    return None


async def get_bus_location(
    kapino: str,
    session: aiohttp.ClientSession,
) -> dict[str, Any] | None:
    """Fetch live position + plate for a single bus by kapino.

    If the initial query returns an empty list, retries once with the hyphen
    toggled (``"M-4742"`` <-> ``"M4742"``) and normalises the returned ``kapino``.
    Returns a dict with keys: kapino, plate, lat, lon, speed, ts
    or None if the bus is not found.
    """
    query = kapino.strip()
    if not query:
        return None
    payload = {"AKYOLBILYENI.K_ARAC.KAPINUMARASI": query}
    raw: Any = await _call_service(session, "mainGetBusLocation_basic", payload)
    if not isinstance(raw, list) or not raw:
        alt = _toggle_kapino_hyphen(query)
        if alt:
            raw = await _call_service(
                session,
                "mainGetBusLocation_basic",
                {"AKYOLBILYENI.K_ARAC.KAPINUMARASI": alt},
            )
    if not isinstance(raw, list) or not raw:
        return None
    item = raw[0]
    if not isinstance(item, dict):
        return None
    raw_kapino = item.get("K_ARAC_KAPINUMARASI")
    return {
        "kapino": _normalize_kapino(raw_kapino if raw_kapino else query),
        "plate": normalize_plate(item.get("K_ARAC_PLAKA")),
        "lat": item.get("H_OTOBUSKONUM_ENLEM"),
        "lon": item.get("H_OTOBUSKONUM_BOYLAM"),
        "speed": item.get("H_OTOBUSKONUM_HIZ"),
        "ts": item.get("H_OTOBUSKONUM_KAYITZAMANI"),
    }


async def get_route_stops(
    hat_kodu: str,
    direction: str,
    session: aiohttp.ClientSession,
) -> list[dict[str, Any]]:
    """Ordered stop list for a route via mainGetRoute.

    `direction` maps to GUZERGAH_YON: pass the numeric value as a string
    (e.g. "119" for outbound, "120" for return) OR a letter ("G"/"D") which
    we translate to the canonical defaults (119/120 respectively).

    Returns list of dicts with keys:
      route_code, stop_code, stop_name, sequence, lat, lon, district, direction_letter
    """
    yon_map = {"G": "119", "D": "120"}
    yon = yon_map.get(direction.upper(), direction)
    payload = {
        "HATYONETIM.GUZERGAH.YON": yon,
        "HATYONETIM.HAT.HAT_KODU": hat_kodu,
    }
    raw: list[dict] = await _call_service(session, "mainGetRoute", payload)
    if not isinstance(raw, list):
        return []

    # Group all stops by their route variant code (e.g. "14M_G_D0", "14M_G_D1991", …).
    # ntcapi returns every service-pattern variant for this direction; we want only the
    # canonical one.  Selection priority:
    #   1. Variant whose code ends with "_D0"  (base/canonical service pattern)
    #   2. Variant with the most stops         (covers edge cases where _D0 is missing)
    from collections import defaultdict  # noqa: PLC0415

    variants: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_keys: set[tuple[str, str, int | None, int]] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        rc = item.get("GUZERGAH_GUZERGAH_KODU") or f"{hat_kodu}_{direction}_D0"
        dcode = str(item.get("DURAK_DURAK_KODU") or "")
        raw_durak_id = _safe_int(item.get("DURAK_ID"))
        durak_id = raw_durak_id if (raw_durak_id is not None and raw_durak_id > 0) else None
        raw_seq = _safe_int(item.get("GUZERGAH_SEGMENT_SIRA"))
        seq = raw_seq if raw_seq is not None else 0
        key = (rc, dcode, durak_id, seq)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        geoloc = item.get("DURAK_GEOLOC") or {}
        variants[rc].append(
            {
                "route_code": rc,
                "stop_code": dcode,
                "stop_name": item.get("DURAK_ADI") or "",
                "durak_id": durak_id,
                "sequence": seq,
                "lat": geoloc.get("y"),
                "lon": geoloc.get("x"),
                "district": item.get("ILCELER_ILCEADI"),
                "direction_letter": direction.upper(),
            }
        )

    if not variants:
        return []

    all_stops: list[dict[str, Any]] = []
    for variant_stops in variants.values():
        sorted_variant = [
            s
            for _, s in sorted(
                enumerate(variant_stops),
                key=lambda pair: (pair[1]["sequence"], pair[0]),
            )
        ]
        if sorted_variant and (
            len({s["sequence"] for s in sorted_variant}) < len(sorted_variant)
            or sorted_variant[0]["sequence"] == 0
        ):
            for idx, stop in enumerate(sorted_variant, start=1):
                stop["sequence"] = idx
        all_stops.extend(sorted_variant)
    return all_stops


async def get_route_metadata(
    hat_kodu: str,
    session: aiohttp.ClientSession,
) -> list[dict[str, Any]]:
    """Route variants list via mainGetLine_basic.

    Uses mainGetLine_basic (vs the older mainGetLine) so we also get HAT_ID,
    the numeric internal route identifier required for ybs point-passing calls.
    Returns list of dicts matching RouteMetadata shape.
    """
    payload_g = {
        "HATYONETIM.GUZERGAH.YON": "119",
        "HATYONETIM.HAT.HAT_KODU": hat_kodu,
    }
    payload_d = {
        "HATYONETIM.GUZERGAH.YON": "120",
        "HATYONETIM.HAT.HAT_KODU": hat_kodu,
    }
    raw_g, raw_d = await asyncio.gather(
        _call_service(session, "mainGetLine_basic", payload_g),
        _call_service(session, "mainGetLine_basic", payload_d),
        return_exceptions=True,
    )

    if isinstance(raw_g, ExternalNtcApiBudgetError):
        raise raw_g
    if isinstance(raw_d, ExternalNtcApiBudgetError):
        raise raw_d

    if isinstance(raw_g, Exception) and isinstance(raw_d, Exception):
        logger.error(f"ntcapi: Both route metadata calls failed: G={raw_g}, D={raw_d}")
        raise raw_g

    raw = []
    if isinstance(raw_g, list):
        raw.extend(raw_g)
    elif isinstance(raw_g, Exception):
        logger.warning(f"ntcapi: Outbound route metadata call failed: {raw_g}")

    if isinstance(raw_d, list):
        raw.extend(raw_d)
    elif isinstance(raw_d, Exception):
        logger.warning(f"ntcapi: Inbound route metadata call failed: {raw_d}")

    results = []
    seen: set[str] = set()
    for item in raw:
        code = item.get("GUZERGAH_GUZERGAH_KODU") or ""
        if code in seen:
            continue
        seen.add(code)
        yon = item.get("GUZERGAH_YON", 119)
        direction_letter = "D" if yon == 120 else "G"
        raw_direction = (item.get("GUZERGAH_GUZERGAH_ADI") or "").strip()
        direction_name = re.sub(r"\s+", " ", re.sub(r"\s*-\s*", " - ", raw_direction)).strip()
        results.append(
            {
                "direction_name": direction_name,
                "full_name": " ".join(
                    filter(
                        None,
                        [
                            str(item.get("GUZERGAH_DEPAR_NO") or ""),
                            direction_name,
                            "Gidiş" if direction_letter == "G" else "Dönüş",
                        ],
                    )
                ).strip(),
                "variant_code": code,
                "direction": 0 if direction_letter == "G" else 1,
                "depar_no": item.get("GUZERGAH_DEPAR_NO") or 0,
                "hat_id": item.get("HAT_ID"),
            }
        )
    return results


async def get_route_buses_ybs(
    hat_id: int | str,
    hat_kodu: str,
    session: aiohttp.ClientSession,
) -> list[BusPosition]:
    """Live bus positions for a route via ybs point-passing/{hat_id}.

    Uses the same ybs alias as stop arrivals but with the 'point-passing'
    path and the ntcapi internal HAT_ID (not the public hat_kodu string).
    Returns a list of BusPosition objects.
    """
    from app.models.bus import (
        BusPosition,  # noqa: PLC0415 — avoid circular at module level
    )

    payload = {
        "data": {
            "password": settings.ntcapi_ybs_password,
            "username": settings.ntcapi_ybs_username,
        },
        "method": "POST",
        "path": ["real-time-information", "point-passing", str(hat_id)],
    }
    raw: list[dict] = await _call_service(session, "ybs", payload)
    if not isinstance(raw, list):
        return []
    positions: list[BusPosition] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            lat = float(item["ENLEM"])
            lon = float(item["BOYLAM"])
        except (KeyError, TypeError, ValueError):
            continue
        variant = item.get("K_GUZERGAH_GUZERGAHKODU")
        guzergah = variant.strip() if isinstance(variant, str) else ""
        direction_letter: str | None = None
        for p in guzergah.split("_"):
            if p in ("G", "D"):
                direction_letter = p
                break
        seq = item.get("H_GOREV_DURAK_GECIS_SIRANO")
        try:
            stop_seq: int | None = int(seq) if seq is not None and str(seq).strip() else None
        except (ValueError, TypeError):
            stop_seq = None
        raw_durak_id = _safe_int(item.get("H_GOREV_DURAK_GECIS_DURAKID"))
        durak_id = raw_durak_id if (raw_durak_id is not None and raw_durak_id > 0) else None
        pass_dt = _parse_ybs_local_dt(item.get("H_GOREV_D_G_GECISZAMANI"))
        sys_dt = _parse_ybs_local_dt(item.get("SISTEMSAATI"))
        last_stop_passed_at = pass_dt.strftime("%Y-%m-%d %H:%M:%S") if pass_dt is not None else None
        last_stop_passed_age_s: int | None = None
        if pass_dt is not None and sys_dt is not None:
            last_stop_passed_age_s = max(0, int((sys_dt - pass_dt).total_seconds()))
        positions.append(
            BusPosition(
                kapino=_normalize_kapino(item.get("K_ARAC_KAPINUMARASI")),
                latitude=lat,
                longitude=lon,
                last_seen=item.get("SISTEMSAATI") or "",
                route_code=hat_kodu or None,
                route_variant=guzergah or None,
                direction_letter=direction_letter,
                stop_sequence=stop_seq,
                last_stop_passed_at=last_stop_passed_at,
                last_stop_passed_age_s=last_stop_passed_age_s,
                last_stop_durak_id=durak_id,
            )
        )
    return positions


async def get_timetable(
    hat_kodu: str,
    session: aiohttp.ClientSession,
) -> list[dict[str, Any]]:
    """Scheduled departures via akyolbilGetTimeTable.

    Returns raw list — callers parse K_ORER_* fields.
    """
    payload = {"HATYONETIM.GUZERGAH.HAT_KODU": hat_kodu}
    res = await _call_service(session, "akyolbilGetTimeTable", payload)
    return res if isinstance(res, list) else []


async def get_nearby_stops(
    lat: float,
    lon: float,
    radius_km: float,
    session: aiohttp.ClientSession,
) -> list[dict[str, Any]]:
    """Stops within radius_km of (lat, lon) via mainGetBusStopNearby.

    Returns list of dicts with keys: stop_code, stop_name, lat, lon, direction.
    """
    payload = {
        "HATYONETIM.DURAK.GEOLOC": {
            "fromSRID": "7932",
            "lat": str(lat),
            "long": str(lon),
            "r": str(radius_km),
        }
    }
    raw: list[dict] = await _call_service(session, "mainGetBusStopNearby", payload)
    if not isinstance(raw, list):
        return []
    stops = []
    for item in raw:
        geoloc = item.get("DURAK_GEOLOC") or {}
        stops.append(
            {
                "stop_code": str(item.get("DURAK_DURAK_KODU") or ""),
                "stop_name": item.get("DURAK_ADI") or "",
                "lat": geoloc.get("y"),
                "lon": geoloc.get("x"),
                "direction": item.get("DURAK_YON_BILGISI"),
            }
        )
    return stops


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_son_konum(value: Any) -> tuple[float | None, float | None]:
    """Parse 'lon,lat' or 'lon;lat' son_konum field into (lat, lon)."""
    if not value:
        return None, None
    try:
        parts = re.split(r"[;,]", str(value).strip())
        lon = float(parts[0].strip())
        lat = float(parts[1].strip())
        return lat, lon
    except (IndexError, ValueError):
        return None, None


async def get_global_notices(session: aiohttp.ClientSession) -> list[dict[str, Any]]:
    """Fetch global notices from the NTC API using otnGetNotice alias."""
    now_ms = str(math.floor(time.time() * 1000))
    data = {"did090101.notice.endtime": now_ms, "did090101.notice.starttime": now_ms}

    try:
        res = await _call_service(session, "otnGetNotice", data)
        # NTC API usually returns the data array directly for this endpoint
        if isinstance(res, list):
            return res
        elif isinstance(res, dict) and "data" in res:
            items = res.get("data")
            return items if isinstance(items, list) else []
        return []
    except ExternalNtcApiBudgetError:
        raise
    except Exception as e:
        logger.warning(f"ntcapi: Failed to fetch global notices: {e}", exc_info=True)
        raise
