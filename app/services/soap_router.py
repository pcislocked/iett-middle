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
   to protect each OpenWrt/residential gateway IP from upstream rate-limits or bans.
6. Automatically balances load across available proxies (least-recently-used rotation)
   and isolates failing proxies with exponential cooldown (60s -> 180s -> 600s) without
   penalizing the pool on upstream 5xx responses over established TLS tunnels.
"""

from __future__ import annotations

import asyncio
import logging
import time
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from app.config import settings
from app.utils.http import ResponseTooLargeError, read_bounded_text
from app.utils.lock import LazyLock

logger = logging.getLogger(__name__)

_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks4", "socks5", "socks5h"})


def _redact_proxy_url(url: str) -> str:
    """Fail-closed proxy URL redactor: logs only validated scheme/host/port, never raw credentials."""
    if not isinstance(url, str) or not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return "<redacted-proxy>"
    # Forward proxy URLs must not contain fragments, queries, backslashes, or multiple scheme markers.
    if "#" in url or "?" in url or "\\" in url or url.count("://") != 1:
        return "<redacted-proxy>"
    scheme_part, rest = url.split("://", 1)
    if scheme_part.lower() not in _ALLOWED_PROXY_SCHEMES or not rest:
        return "<redacted-proxy>"
    # Reject ambiguous paths and embedded delimiters across the ENTIRE URL (e.g. unescaped '/' or '@' in password).
    # Only an optional single trailing slash after the authority is permitted.
    if rest.count("@") > 1:
        return "<redacted-proxy>"
    if "/" in rest:
        if not rest.endswith("/") or rest.count("/") > 1:
            return "<redacted-proxy>"
        authority = rest[:-1]
    else:
        authority = rest
    if not authority:
        return "<redacted-proxy>"
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme not in _ALLOWED_PROXY_SCHEMES:
            return "<redacted-proxy>"
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            return "<redacted-proxy>"
        host = parts.hostname or ""
        if (
            not host
            or "@" in host
            or "/" in host
            or "#" in host
            or "?" in host
            or "\\" in host
            or any(c.isspace() or ord(c) < 32 for c in host)
        ):
            return "<redacted-proxy>"
        # Accessing parts.port validates numeric 0..65535 range and raises ValueError on bad ports
        port_num = parts.port
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{port_num}" if port_num is not None else ""
        if parts.username is not None or parts.password is not None or "@" in authority:
            return urlunsplit((scheme, f"***@{host}{port}", "", "", ""))
        return urlunsplit((scheme, f"{host}{port}", "", "", ""))
    except Exception:
        return "<redacted-proxy>"


def _detect_ambiguous_proxy_tokens(proxy_urls: list[str]) -> set[str]:
    """Identify malformed proxy URLs and tokens likely created by delimiter-splitting a credential.

    For example, 'http://user:1234,pass@proxy.local:8080' splits into
    ['http://user:1234', 'pass@proxy.local:8080']. Because token[1] lacks '://',
    BOTH token[0] and token[1] are rejected before any aiohttp dispatch.
    """
    rejected: set[str] = set()
    for idx, url in enumerate(proxy_urls):
        if "://" not in url:
            rejected.add(url)
            if idx > 0:
                rejected.add(proxy_urls[idx - 1])
            continue
        if _redact_proxy_url(url) == "<redacted-proxy>":
            rejected.add(url)
    return rejected


def _sanitize_exception(exc: BaseException | None) -> str:
    """Fail-closed exception formatter: never echoes raw exception text or malformed URLs."""
    if exc is None:
        return "none"
    status = getattr(exc, "status", None)
    if isinstance(status, int):
        return f"{type(exc).__name__}(status={status})"
    return type(exc).__name__


class _UpstreamThrottled(aiohttp.ClientError):
    """The SOAP gateway explicitly asked us to slow down."""


def _retry_delay(header: str | None) -> float:
    """Parse Retry-After delay seconds or HTTP date, defaulting to one minute."""
    if isinstance(header, str):
        try:
            if header.isascii() and header.isdecimal():
                return float(int(header))
            retry_at = parsedate_to_datetime(header)
            if retry_at.tzinfo is not None:
                return max(0.0, retry_at.timestamp() - time.time())
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return 60.0


def parse_retry_after(header: str | None) -> float:
    """Public helper to parse Retry-After delay seconds or HTTP date."""
    return _retry_delay(header)


class ProxyEndpoint:
    """Tracks health, spacing, and sliding-window quota for an individual proxy gateway."""

    MAX_COOLDOWN_SECONDS = 600.0

    def __init__(self, url: str) -> None:
        self.url: str = url
        self.is_healthy: bool = True
        self.last_failure: float = 0.0
        self.consecutive_failures: int = 0
        self.failure_gen: int = 0
        self.throttled_until: float = 0.0
        self.last_call: float = 0.0
        self.history: list[float] = []

    def effective_cooldown(self, base_cooldown: float = 60.0) -> float:
        """Compute exponential backoff cooldown for repeated proxy connection failures."""
        exponent = min(max(0, self.consecutive_failures - 1), 10)
        return min(self.MAX_COOLDOWN_SECONDS, base_cooldown * (3**exponent))

    def mark_success(self, expected_gen: int | None = None) -> None:
        """Mark proxy healthy unless a newer failure or throttle occurred after dispatch."""
        if expected_gen is not None and self.failure_gen != expected_gen:
            return
        self.is_healthy = True
        self.consecutive_failures = 0

    def mark_failure(self, base_cooldown: float = 60.0) -> float:
        """Mark proxy degraded and return applied cooldown seconds."""
        self.is_healthy = False
        self.last_failure = time.monotonic()
        self.consecutive_failures += 1
        self.failure_gen += 1
        return self.effective_cooldown(base_cooldown)

    def mark_connect_throttled(self, delay: float) -> None:
        """Record a gateway-level CONNECT 429 throttle shared across SOAP and Traffic callers."""
        self.throttled_until = max(self.throttled_until, time.monotonic() + max(0.0, delay))
        self.failure_gen += 1

    def is_available(self, cooldown: float | None = None) -> bool:
        """Check if endpoint is healthy, not CONNECT-throttled, and past its failure cooldown."""
        now = time.monotonic()
        if now < self.throttled_until:
            return False
        if not self.is_healthy:
            wait = self.effective_cooldown() if cooldown is None else cooldown
            if (now - self.last_failure) < wait:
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
        self._throttled_until = 0.0
        self._endpoints: dict[str, ProxyEndpoint] = {}
        self._lock = LazyLock()

    @property
    def is_direct_healthy(self) -> bool:
        """Return True if direct upstream is currently assumed healthy."""
        return self._direct_healthy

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

    async def _select_available_proxy(
        self,
        candidate_urls: list[str],
        excluded_urls: set[str],
        *,
        max_wait: float | None = None,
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
                    "Protecting residential gateways."
                )

            # Among candidates with quota, pick the least-recently-used (coldest gateway)
            # Break ties with smallest required spacing wait
            best_ep, best_wait = min(
                ready_candidates, key=lambda pair: (pair[1], pair[0].last_call)
            )
            if max_wait is not None and best_wait > max_wait:
                from app.services.iett_client import IettApiError

                logger.warning(
                    "SOAP proxy pool congested (best wait %.2fs > caller budget %.2fs); failing fast.",
                    best_wait,
                    max_wait,
                )
                raise IettApiError(
                    f"SOAP proxy pool congested: spacing wait ({best_wait:.2f}s) exceeds caller budget ({max_wait:.2f}s)."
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

    async def acquire_proxy(
        self,
        candidate_urls: list[str],
        excluded_urls: set[str],
        *,
        max_wait: float | None = None,
    ) -> tuple[ProxyEndpoint, float]:
        """Atomically reserve an available proxy endpoint respecting shared gateway quotas."""
        return await self._select_available_proxy(candidate_urls, excluded_urls, max_wait=max_wait)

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
            raise _UpstreamThrottled("SOAP upstream rate limit exceeded")
        resp.raise_for_status()
        return await read_bounded_text(resp, errors="strict")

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
            except (UnicodeDecodeError, ResponseTooLargeError, LookupError):
                # Payload decoding/size failures came over a healthy transport; propagate directly
                # without degrading direct health or cascading across the proxy pool.
                raise
            except Exception as exc:
                self._direct_healthy = False
                self._last_direct_failure = time.monotonic()
                direct_exc = exc
                logger.warning("SOAP direct failed (%s). Attempting proxy pool fallback.", exc)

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

        proxy_labels = {u: f"proxy#{idx + 1}" for idx, u in enumerate(proxy_urls)}
        ambiguous_urls = _detect_ambiguous_proxy_tokens(proxy_urls)
        valid_proxy_urls = [u for u in proxy_urls if u not in ambiguous_urls]
        if ambiguous_urls:
            for bad_url in ambiguous_urls:
                safe_proxy = proxy_labels.get(bad_url, "<redacted-proxy>")
                logger.warning(
                    "SOAP proxy %s rejected due to invalid/ambiguous configuration.",
                    safe_proxy,
                )
            if not valid_proxy_urls:
                last_proxy_exc = ValueError("Invalid proxy configuration")

        while len(excluded_urls) < len(valid_proxy_urls) and attempts < max_attempts:
            attempts += 1
            try:
                ep, wait_sec = await self._select_available_proxy(valid_proxy_urls, excluded_urls)
            except Exception as select_exc:
                from app.services.iett_client import IettApiError

                if isinstance(select_exc, IettApiError) and last_proxy_exc is None:
                    raise
                last_proxy_exc = select_exc
                break

            excluded_urls.add(ep.url)
            # Use opaque gateway labels in logs so malformed/comma-split credentials in
            # SOAP_PROXY_URLS can never render as apparent hosts or ports.
            safe_proxy = proxy_labels.get(ep.url, "<redacted-proxy>")

            if wait_sec > 0:
                logger.debug("Spacing requests for proxy %s by %.2fs", safe_proxy, wait_sec)
                await asyncio.sleep(wait_sec)

            self._check_throttle()
            # Recheck cooldown right before dispatch in case another request degraded this proxy during sleep.
            if not ep.is_available():
                logger.debug(
                    "SOAP proxy %s entered cooldown during spacing wait; skipping.", safe_proxy
                )
                continue

            dispatch_gen = ep.failure_gen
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
                    ep.mark_success(expected_gen=dispatch_gen)
                    return text
            except _UpstreamThrottled:
                raise
            except (UnicodeDecodeError, ResponseTooLargeError, LookupError):
                # Upstream document corruption/oversize is a payload error, not a proxy fault.
                ep.mark_success(expected_gen=dispatch_gen)
                raise
            except aiohttp.ClientHttpProxyError as proxy_exc:
                if proxy_exc.status == 429:
                    delay = _retry_delay(
                        proxy_exc.headers.get("Retry-After") if proxy_exc.headers else None
                    )
                    ep.mark_connect_throttled(delay)
                    self._throttled_until = max(self._throttled_until, time.monotonic() + delay)
                    raise _UpstreamThrottled(
                        f"SOAP proxy CONNECT rate limit exceeded (Retry-After={delay:.0f}s)"
                    ) from proxy_exc
                cooldown = ep.mark_failure()
                last_proxy_exc = proxy_exc
                logger.warning(
                    "SOAP proxy %s tunnel failed (%s). Marked degraded for %.0fs; trying next proxy in pool.",
                    safe_proxy,
                    proxy_exc.status,
                    cooldown,
                )
            except aiohttp.ClientResponseError as resp_exc:
                if resp_exc.status == 403:
                    cooldown = ep.mark_failure()
                    last_proxy_exc = resp_exc
                    logger.warning(
                        "SOAP proxy %s rate-limited/blocked by upstream (HTTP %s). Marked degraded for %.0fs; trying next proxy in pool.",
                        safe_proxy,
                        resp_exc.status,
                        cooldown,
                    )
                else:
                    ep.mark_success(expected_gen=dispatch_gen)
                    logger.warning(
                        "SOAP upstream returned HTTP %s via proxy %s; not retrying pool.",
                        resp_exc.status,
                        safe_proxy,
                    )
                    raise
            except Exception as proxy_exc:
                cooldown = ep.mark_failure()
                last_proxy_exc = proxy_exc
                logger.warning(
                    "SOAP proxy %s failed (%s). Marked degraded for %.0fs; trying next proxy in pool.",
                    safe_proxy,
                    type(proxy_exc).__name__,
                    cooldown,
                )

        from app.services.iett_client import IettApiError

        safe_direct = _sanitize_exception(direct_exc)
        safe_proxy_err = _sanitize_exception(last_proxy_exc)
        err_msg = (
            f"SOAP upstream unavailable (direct: {safe_direct}, proxies: {safe_proxy_err})"
            if direct_exc
            else f"SOAP proxy call failed: {safe_proxy_err}"
        )
        raise IettApiError(err_msg)


# Global singleton instance
soap_router = SoapRouteManager()
