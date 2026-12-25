"""Adaptive SOAP request router with direct-first priority, multi-proxy pool, and per-proxy rate limiting.

Manages routing between direct upstream connections and an optional pool of forward proxies
provided via environment variables / configuration (e.g. SOAP_PROXY_URLS or SOAP_PROXY_URL).

Guiding Principles:
1. Direct connection is ALWAYS preferred whenever reachable.
2. Proxy pool is NEVER hardwired; it is only invoked when direct connection fails.
3. If no proxies are configured, or if all proxies are down/failing, fails gracefully
   so downstream fallbacks (NTCAPI, in-memory cache) can take over.
4. Periodically probes direct connectivity (default 1h; configurable via
   SOAP_DIRECT_PROBE_INTERVAL) to switch back to direct as soon as reachable.
5. Strictly throttles requests PER PROXY (minimum 2.0s interval + 45 req / 120s sliding window)
   to protect each fallback relay gateway IP from upstream rate-limits or bans.
6. Automatically balances load across available proxies (least-recently-used rotation)
   and isolates failing proxies with exponential cooldown (60s -> 180s -> 600s) without
   penalizing the pool on upstream 5xx responses over established TLS tunnels.
"""

from __future__ import annotations

import asyncio
import logging
import time
from email.utils import parsedate_to_datetime

import aiohttp

from app.config import settings
from app.utils.http import ResponseTooLargeError, read_bounded_text
from app.utils.lock import LazyLock

logger = logging.getLogger(__name__)


class _UpstreamThrottled(aiohttp.ClientError):
    """The SOAP gateway explicitly asked us to slow down."""


_MIN_THROTTLE_SECONDS = 1.0
_MAX_THROTTLE_SECONDS = 300.0


def _fmt_exc(exc: BaseException) -> str:
    """Format an exception safely so bare TimeoutError() never logs an empty string."""
    msg = str(exc)
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def _retry_delay(header: str | None) -> float:
    """Parse Retry-After delay seconds or HTTP date, clamped to [1s, 300s], defaulting to 60s."""
    if isinstance(header, str):
        cleaned = header.strip()
        if cleaned:
            try:
                if cleaned.isascii() and cleaned.isdecimal():
                    raw_delay = float(int(cleaned))
                    return min(_MAX_THROTTLE_SECONDS, max(_MIN_THROTTLE_SECONDS, raw_delay))
                retry_at = parsedate_to_datetime(cleaned)
                if retry_at.tzinfo is not None:
                    raw_delay = retry_at.timestamp() - time.time()
                    return min(_MAX_THROTTLE_SECONDS, max(_MIN_THROTTLE_SECONDS, raw_delay))
            except (ValueError, TypeError, OverflowError, OSError):
                pass
    return 60.0


class ProxyEndpoint:
    """Tracks health, spacing, and sliding-window quota for an individual proxy gateway."""

    MAX_COOLDOWN_SECONDS = 600.0
    UPSTREAM_TIMEOUT_COOLDOWN_SECONDS = 30.0

    def __init__(self, url: str) -> None:
        self.url: str = url
        self.is_healthy: bool = True
        self.last_failure: float = 0.0
        self.consecutive_failures: int = 0
        self._active_cooldown: float = 0.0
        self.last_call: float = 0.0
        self.history: list[float] = []

    def effective_cooldown(self, base_cooldown: float = 60.0) -> float:
        """Compute exponential backoff cooldown for repeated proxy connection failures."""
        exponent = min(max(0, self.consecutive_failures - 1), 10)
        return min(self.MAX_COOLDOWN_SECONDS, base_cooldown * (3**exponent))

    def mark_success(self) -> None:
        """Mark proxy healthy after an upstream TLS session succeeded."""
        self.is_healthy = True
        self.consecutive_failures = 0
        self._active_cooldown = 0.0

    def mark_failure(self, base_cooldown: float = 60.0) -> float:
        """Mark proxy degraded with exponential backoff and return applied cooldown seconds."""
        self.is_healthy = False
        self.last_failure = time.monotonic()
        self.consecutive_failures += 1
        applied = self.effective_cooldown(base_cooldown)
        self._active_cooldown = applied
        return applied

    def mark_upstream_timeout(
        self, cooldown_seconds: float = UPSTREAM_TIMEOUT_COOLDOWN_SECONDS
    ) -> float:
        """Apply a short bounded cooldown for upstream read timeouts/disconnects.

        Does NOT increment ``consecutive_failures`` so an unresponsive upstream
        endpoint cannot escalate healthy residential proxies to 600s lockouts.
        """
        applied = min(self.UPSTREAM_TIMEOUT_COOLDOWN_SECONDS, max(0.0, float(cooldown_seconds)))
        self.is_healthy = False
        self.last_failure = time.monotonic()
        self._active_cooldown = applied
        return applied

    def is_available(self, cooldown: float | None = None) -> bool:
        """Check if endpoint is healthy or past its failure cooldown."""
        if not self.is_healthy:
            if cooldown is not None:
                wait = cooldown
            elif self._active_cooldown > 0.0:
                wait = self._active_cooldown
            else:
                wait = self.effective_cooldown()
            if (time.monotonic() - self.last_failure) < wait:
                return False
        return True

    def evaluate_rate_limit(
        self,
        min_interval: float,
        max_per_window: int,
        window_seconds: float,
    ) -> tuple[bool, float]:
        """Check rate limits for this endpoint.

        Returns (can_proceed, wait_seconds).
        - If quota is exceeded, returns (False, wait_seconds_until_slot_freed).
        - If quota is available but spacing requires wait, returns (True, spacing_wait).
        - If ready immediately, returns (True, 0.0).
        """
        now = time.monotonic()
        # 1. Purge entries outside window
        self.history = [t for t in self.history if now - t < window_seconds]

        # 2. Check window capacity
        if len(self.history) >= max_per_window:
            oldest = self.history[0]
            slot_wait = max(0.0, window_seconds - (now - oldest))
            return False, slot_wait

        # 3. Check minimum spacing
        elapsed = now - self.last_call
        if elapsed < min_interval:
            return True, min_interval - elapsed

        return True, 0.0

    def record_call(self) -> None:
        """Record successful invocation timestamp."""
        now = time.monotonic()
        self.last_call = now
        self.history.append(now)


class SoapRouteManager:
    """Manages adaptive direct-first routing and resilient proxy pool for IBB SOAP."""

    def __init__(self) -> None:
        self._direct_healthy: bool = True
        self._last_direct_failure: float = 0.0
        self._get_direct_healthy: bool = True
        self._last_get_direct_failure: float = 0.0
        self._throttled_until = 0.0
        self._endpoints: dict[str, ProxyEndpoint] = {}
        self._lock = LazyLock()

    @property
    def is_direct_healthy(self) -> bool:
        """Return True if direct upstream is currently assumed healthy."""
        return self._direct_healthy

    @property
    def is_get_direct_healthy(self) -> bool:
        """Return True if direct GET upstream is currently assumed healthy."""
        return self._get_direct_healthy

    def get_endpoint(self, url: str) -> ProxyEndpoint:
        """Get or initialize state tracker for a proxy URL."""
        if url not in self._endpoints:
            self._endpoints[url] = ProxyEndpoint(url)
        return self._endpoints[url]

    def should_probe_direct(self) -> bool:
        """Check if direct connection should be attempted."""
        if self._direct_healthy:
            return True
        if settings.soap_direct_probe_interval <= 0:
            return False
        now = time.monotonic()
        return (now - self._last_direct_failure) >= settings.soap_direct_probe_interval

    def should_probe_get_direct(self) -> bool:
        """Check if direct GET connection should be attempted."""
        if self._get_direct_healthy:
            return True
        if settings.soap_direct_probe_interval <= 0:
            return False
        now = time.monotonic()
        return (now - self._last_get_direct_failure) >= settings.soap_direct_probe_interval

    async def _select_available_proxy(
        self,
        candidate_urls: list[str],
        excluded_urls: set[str],
    ) -> tuple[ProxyEndpoint, float]:
        """Select the least-recently-used available proxy with per-proxy quota enforcement."""
        async with self._lock:
            available_eps: list[ProxyEndpoint] = []
            for url in candidate_urls:
                if url in excluded_urls:
                    continue
                ep = self.get_endpoint(url)
                if ep.is_available():
                    available_eps.append(ep)

            if not available_eps:
                from app.services.iett_client import IettApiError

                raise IettApiError(
                    "No healthy SOAP proxy available in pool (all degraded or cooling down)."
                )

            min_interval = max(0.0, settings.soap_proxy_min_interval)
            max_per_window = max(1, settings.soap_proxy_max_per_window)
            window_seconds = max(1.0, settings.soap_proxy_window_seconds)

            # Check which endpoints have capacity in their sliding window
            ready_candidates: list[tuple[ProxyEndpoint, float]] = []
            for ep in available_eps:
                can_proceed, wait_sec = ep.evaluate_rate_limit(
                    min_interval=min_interval,
                    max_per_window=max_per_window,
                    window_seconds=window_seconds,
                )
                if can_proceed:
                    ready_candidates.append((ep, wait_sec))

            if not ready_candidates:
                from app.services.iett_client import IettApiError

                logger.warning(
                    "All SOAP proxies in pool exceeded rate limit (%s req / %ss). Throttling proxy calls to protect gateways.",
                    max_per_window,
                    window_seconds,
                )
                raise IettApiError(
                    f"SOAP proxy pool rate limit exceeded ({max_per_window} req / {window_seconds:.0f}s per gateway). "
                    "Protecting fallback gateways."
                )

            # Among candidates with quota, pick the least-recently-used (coldest gateway)
            # Break ties with smallest required spacing wait
            best_ep, best_wait = min(
                ready_candidates, key=lambda pair: (pair[1], pair[0].last_call)
            )
            max_queue_wait = max(0.0, float(settings.soap_proxy_max_queue_wait))
            if max_queue_wait > 0 and best_wait > max_queue_wait:
                from app.services.iett_client import IettApiError

                logger.warning(
                    "SOAP proxy pool congested (best wait %.2fs > cap %.2fs); failing fast without queuing.",
                    best_wait,
                    max_queue_wait,
                )
                raise IettApiError(
                    f"SOAP proxy pool congested ({best_wait:.1f}s wait exceeds {max_queue_wait:.1f}s cap)."
                )
            # Reserve the rate-limit slot atomically under self._lock so concurrent
            # callers cannot observe stale last_call/history and stampede the same proxy.
            scheduled_at = time.monotonic() + best_wait
            best_ep.last_call = scheduled_at
            best_ep.history.append(scheduled_at)
            return best_ep, best_wait

    def _check_throttle(self) -> None:
        if time.monotonic() < self._throttled_until:
            raise _UpstreamThrottled("SOAP upstream rate limit in effect")

    async def _read_response(self, resp: aiohttp.ClientResponse) -> str:
        throttled = resp.status == 429
        # Layer7 can signal throttling as HTTP 500. Match both markers so
        # unrelated SOAP faults retain their normal HTTP error handling.
        if resp.status == 500:
            try:
                body = (await read_bounded_text(resp, max_bytes=64 * 1024)).lower()
            except (aiohttp.ClientError, TimeoutError, ValueError, LookupError):
                body = ""
            policy_fault = (
                "policy falsified" in str(resp.reason).lower() or "policy falsified" in body
            )
            throttled = policy_fault and "rate limit exceeded" in body
        if throttled:
            delay = _retry_delay(resp.headers.get("Retry-After"))
            self._throttled_until = max(self._throttled_until, time.monotonic() + delay)
            logger.warning(
                "SOAP upstream throttled (HTTP %s); pausing shared SOAP calls for %.1fs.",
                resp.status,
                delay,
            )
            raise _UpstreamThrottled("SOAP upstream rate limit exceeded")
        resp.raise_for_status()
        return await read_bounded_text(resp)

    async def post(
        self,
        session: aiohttp.ClientSession,
        url: str,
        data: bytes,
        headers: dict[str, str],
        timeout: aiohttp.ClientTimeout,
    ) -> str:
        """Execute SOAP POST request with direct-first priority and resilient multi-proxy fallback."""
        self._check_throttle()
        proxy_urls = settings.effective_soap_proxy_urls

        # Mode 1: No proxies configured — pure direct call
        if not proxy_urls:
            direct_headers = dict(headers)
            direct_headers.setdefault("User-Agent", settings.user_agent(via_proxy=False))
            for k, v in settings.contact_headers().items():
                direct_headers.setdefault(k, v)
            async with session.post(
                url, data=data, headers=direct_headers, timeout=timeout
            ) as resp:
                return await self._read_response(resp)

        # Mode 2: Direct connection attempt (preferred if healthy or due for periodic probe)
        direct_exc: Exception | None = None
        if self.should_probe_direct():
            is_probe = not self._direct_healthy
            conn_cap = 1.5 if is_probe else 2.5
            conn_timeout = conn_cap if timeout.connect is None else min(conn_cap, timeout.connect)
            sock_timeout = (
                conn_cap if timeout.sock_connect is None else min(conn_cap, timeout.sock_connect)
            )
            probe_limit = 3.0 if is_probe else 10.0
            probe_total = (
                min(timeout.total, probe_limit) if timeout.total is not None else probe_limit
            )
            direct_timeout = aiohttp.ClientTimeout(
                total=probe_total if is_probe else timeout.total,
                connect=conn_timeout,
                sock_connect=sock_timeout,
                sock_read=timeout.sock_read,
            )
            direct_headers = dict(headers)
            direct_headers["User-Agent"] = settings.user_agent(via_proxy=False)
            for k, v in settings.contact_headers().items():
                direct_headers.setdefault(k, v)
            try:
                async with session.post(
                    url,
                    data=data,
                    headers=direct_headers,
                    timeout=direct_timeout,
                ) as resp:
                    text = await self._read_response(resp)
                    if is_probe:
                        logger.info("SOAP direct connection restored! Resuming direct routing.")
                        self._direct_healthy = True
                    return text
            except _UpstreamThrottled:
                raise
            except Exception as exc:
                self._direct_healthy = False
                self._last_direct_failure = time.monotonic()
                direct_exc = exc
                logger.warning(
                    "SOAP direct failed (%s). Attempting proxy pool fallback.",
                    _fmt_exc(exc),
                )

        # Mode 3: Proxy pool fallback (bounded attempts to prevent cascading timeouts)
        excluded_urls: set[str] = set()
        last_proxy_exc: Exception | None = None
        proxy_conn_cap = 2.5 if timeout.connect is None else min(2.5, timeout.connect)
        proxy_sock_cap = 2.5 if timeout.sock_connect is None else min(2.5, timeout.sock_connect)
        proxy_timeout = aiohttp.ClientTimeout(
            total=timeout.total,
            connect=proxy_conn_cap,
            sock_connect=proxy_sock_cap,
            sock_read=timeout.sock_read,
        )
        max_attempts = max(1, int(settings.soap_proxy_max_attempts))
        attempts = 0

        while len(excluded_urls) < len(proxy_urls) and attempts < max_attempts:
            attempts += 1
            try:
                ep, wait_sec = await self._select_available_proxy(proxy_urls, excluded_urls)
            except Exception as select_exc:
                last_proxy_exc = select_exc
                break

            if wait_sec > 0:
                logger.debug("Spacing requests for proxy %s by %.2fs", ep.url, wait_sec)
                await asyncio.sleep(wait_sec)

            self._check_throttle()
            proxy_headers = dict(headers)
            proxy_headers["User-Agent"] = settings.user_agent(via_proxy=True)
            for k, v in settings.contact_headers().items():
                proxy_headers.setdefault(k, v)

            try:
                async with session.post(
                    url,
                    data=data,
                    headers=proxy_headers,
                    timeout=proxy_timeout,
                    proxy=ep.url,
                ) as resp:
                    text = await self._read_response(resp)
                    ep.mark_success()
                    return text
            except _UpstreamThrottled:
                raise
            except (
                aiohttp.ClientHttpProxyError,
                aiohttp.ClientProxyConnectionError,
                aiohttp.ClientConnectorError,
                aiohttp.ConnectionTimeoutError,
            ) as proxy_exc:
                cooldown = ep.mark_failure()
                excluded_urls.add(ep.url)
                last_proxy_exc = proxy_exc
                logger.warning(
                    "SOAP proxy %s tunnel failed (%s). Marked degraded for %.0fs; trying next proxy in pool.",
                    ep.url,
                    _fmt_exc(proxy_exc),
                    cooldown,
                )
            except (
                aiohttp.ServerTimeoutError,
                aiohttp.ServerDisconnectedError,
                asyncio.TimeoutError,
            ) as upstream_exc:
                cooldown = ep.mark_upstream_timeout()
                excluded_urls.add(ep.url)
                last_proxy_exc = upstream_exc
                logger.warning(
                    "SOAP proxy %s upstream timeout/disconnect (%s). Short cooldown %.0fs; trying next proxy in pool.",
                    ep.url,
                    _fmt_exc(upstream_exc),
                    cooldown,
                )
            except aiohttp.ClientResponseError as resp_exc:
                if resp_exc.status == 403:
                    cooldown = ep.mark_failure()
                    excluded_urls.add(ep.url)
                    last_proxy_exc = resp_exc
                    logger.warning(
                        "SOAP proxy %s rate-limited/blocked by upstream (HTTP %s). Marked degraded for %.0fs; trying next proxy in pool.",
                        ep.url,
                        resp_exc.status,
                        cooldown,
                    )
                else:
                    ep.mark_success()
                    logger.warning(
                        "SOAP upstream returned HTTP %s via proxy %s; not retrying pool.",
                        resp_exc.status,
                        ep.url,
                    )
                    raise
            except Exception as proxy_exc:
                cooldown = ep.mark_failure()
                excluded_urls.add(ep.url)
                last_proxy_exc = proxy_exc
                logger.warning(
                    "SOAP proxy %s failed (%s). Marked degraded for %.0fs; trying next proxy in pool.",
                    ep.url,
                    _fmt_exc(proxy_exc),
                    cooldown,
                )

        from app.services.iett_client import IettApiError

        proxy_err_str = _fmt_exc(last_proxy_exc) if last_proxy_exc is not None else "None"
        err_msg = (
            f"SOAP upstream unavailable (direct: {_fmt_exc(direct_exc)}, proxies: {proxy_err_str})"
            if direct_exc is not None
            else f"SOAP proxy call failed: {proxy_err_str}"
        )
        raise IettApiError(err_msg)

    async def get(
        self,
        session: aiohttp.ClientSession,
        url: str,
        headers: dict[str, str],
        timeout: aiohttp.ClientTimeout,
    ) -> str:
        """Execute GET request with direct-first priority and shared proxy-pool fallback.

        Uses independent direct-health tracking and does not share SOAP's Layer7
        throttle gate so unreachable IBB JSON endpoints (e.g. TKM traffic index)
        fail over quickly to the fallback relay pool.
        """
        proxy_urls = settings.effective_soap_proxy_urls

        # Mode 1: No proxies configured — pure direct call
        if not proxy_urls:
            direct_headers = dict(headers)
            direct_headers.setdefault("User-Agent", settings.user_agent(via_proxy=False))
            for k, v in settings.contact_headers().items():
                direct_headers.setdefault(k, v)
            async with session.get(url, headers=direct_headers, timeout=timeout) as resp:
                resp.raise_for_status()
                return await read_bounded_text(resp)

        # Mode 2: Direct connection attempt (preferred if healthy or due for periodic probe)
        direct_exc: Exception | None = None
        if self.should_probe_get_direct():
            is_probe = not self._get_direct_healthy
            conn_cap = 1.5 if is_probe else 2.5
            conn_timeout = conn_cap if timeout.connect is None else min(conn_cap, timeout.connect)
            sock_timeout = (
                conn_cap if timeout.sock_connect is None else min(conn_cap, timeout.sock_connect)
            )
            probe_limit = 3.0 if is_probe else 8.0
            probe_total = (
                min(timeout.total, probe_limit) if timeout.total is not None else probe_limit
            )
            direct_timeout = aiohttp.ClientTimeout(
                total=probe_total,
                connect=conn_timeout,
                sock_connect=sock_timeout,
                sock_read=timeout.sock_read,
            )
            direct_headers = dict(headers)
            direct_headers["User-Agent"] = settings.user_agent(via_proxy=False)
            for k, v in settings.contact_headers().items():
                direct_headers.setdefault(k, v)
            try:
                async with session.get(
                    url,
                    headers=direct_headers,
                    timeout=direct_timeout,
                ) as resp:
                    resp.raise_for_status()
                    text = await read_bounded_text(resp)
                    if is_probe:
                        logger.info(
                            "Direct GET connection restored for %s; resuming direct routing.",
                            url,
                        )
                        self._get_direct_healthy = True
                    return text
            except ResponseTooLargeError:
                raise
            except aiohttp.ClientResponseError as resp_exc:
                if resp_exc.status not in (403, 429):
                    raise
                self._get_direct_healthy = False
                self._last_get_direct_failure = time.monotonic()
                direct_exc = resp_exc
                logger.warning(
                    "Direct GET failed with HTTP %s; attempting proxy pool fallback.",
                    resp_exc.status,
                )
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                self._get_direct_healthy = False
                self._last_get_direct_failure = time.monotonic()
                direct_exc = exc
                logger.warning(
                    "Direct GET failed (%s); attempting proxy pool fallback.",
                    _fmt_exc(exc),
                )

        # Mode 3: Proxy pool fallback (reuses shared endpoint health & per-proxy pacing)
        excluded_urls: set[str] = set()
        last_proxy_exc: Exception | None = None
        proxy_conn_cap = 2.5 if timeout.connect is None else min(2.5, timeout.connect)
        proxy_sock_cap = 2.5 if timeout.sock_connect is None else min(2.5, timeout.sock_connect)
        proxy_timeout = aiohttp.ClientTimeout(
            total=timeout.total,
            connect=proxy_conn_cap,
            sock_connect=proxy_sock_cap,
            sock_read=timeout.sock_read,
        )
        max_attempts = max(1, int(settings.soap_proxy_max_attempts))
        attempts = 0

        while len(excluded_urls) < len(proxy_urls) and attempts < max_attempts:
            attempts += 1
            try:
                ep, wait_sec = await self._select_available_proxy(proxy_urls, excluded_urls)
            except Exception as select_exc:
                last_proxy_exc = select_exc
                break

            if wait_sec > 0:
                logger.debug("Spacing GET requests for proxy %s by %.2fs", ep.url, wait_sec)
                await asyncio.sleep(wait_sec)

            proxy_headers = dict(headers)
            proxy_headers["User-Agent"] = settings.user_agent(via_proxy=True)
            for k, v in settings.contact_headers().items():
                proxy_headers.setdefault(k, v)

            try:
                async with session.get(
                    url,
                    headers=proxy_headers,
                    timeout=proxy_timeout,
                    proxy=ep.url,
                ) as resp:
                    resp.raise_for_status()
                    text = await read_bounded_text(resp)
                    ep.mark_success()
                    return text
            except ResponseTooLargeError:
                ep.mark_success()
                raise
            except (
                aiohttp.ClientHttpProxyError,
                aiohttp.ClientProxyConnectionError,
                aiohttp.ClientConnectorError,
                aiohttp.ConnectionTimeoutError,
            ) as proxy_exc:
                cooldown = ep.mark_failure()
                excluded_urls.add(ep.url)
                last_proxy_exc = proxy_exc
                logger.warning(
                    "Proxy %s GET tunnel failed (%s). Marked degraded for %.0fs; trying next proxy.",
                    ep.url,
                    _fmt_exc(proxy_exc),
                    cooldown,
                )
            except (
                aiohttp.ServerTimeoutError,
                aiohttp.ServerDisconnectedError,
                asyncio.TimeoutError,
            ) as upstream_exc:
                cooldown = ep.mark_upstream_timeout()
                excluded_urls.add(ep.url)
                last_proxy_exc = upstream_exc
                logger.warning(
                    "Proxy %s GET upstream timeout/disconnect (%s). Short cooldown %.0fs; trying next proxy.",
                    ep.url,
                    _fmt_exc(upstream_exc),
                    cooldown,
                )
            except aiohttp.ClientResponseError as resp_exc:
                if resp_exc.status in (403, 429):
                    cooldown = ep.mark_failure()
                    excluded_urls.add(ep.url)
                    last_proxy_exc = resp_exc
                    logger.warning(
                        "Proxy %s GET blocked/rate-limited (HTTP %s). Marked degraded for %.0fs; trying next proxy.",
                        ep.url,
                        resp_exc.status,
                        cooldown,
                    )
                else:
                    ep.mark_success()
                    raise
            except Exception as proxy_exc:
                cooldown = ep.mark_failure()
                excluded_urls.add(ep.url)
                last_proxy_exc = proxy_exc
                logger.warning(
                    "Proxy %s GET failed (%s). Marked degraded for %.0fs; trying next proxy.",
                    ep.url,
                    _fmt_exc(proxy_exc),
                    cooldown,
                )

        from app.services.iett_client import IettApiError

        proxy_err_str = _fmt_exc(last_proxy_exc) if last_proxy_exc is not None else "None"
        err_msg = (
            f"HTTP GET upstream unavailable (direct: {_fmt_exc(direct_exc)}, proxies: {proxy_err_str})"
            if direct_exc is not None
            else f"HTTP GET proxy call failed: {proxy_err_str}"
        )
        raise IettApiError(err_msg)


# Global singleton instance
soap_router = SoapRouteManager()
