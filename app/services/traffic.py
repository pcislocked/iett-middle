"""IBB Traffic API client (trafik.ibb.gov.tr)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import aiohttp

from app.config import settings
from app.models.traffic import TrafficIndex, TrafficSegment
from app.services import soap_router as soap_router_mod
from app.services.iett_client import IettApiError
from app.services.soap_router import parse_retry_after
from app.utils.http import read_bounded_text

logger = logging.getLogger(__name__)

_CONGESTION_LABELS = {
    1: "Free",
    2: "Open",
    3: "Moderate",
    4: "Dense",
    5: "Very Dense",
    6: "No Data",
    7: "Closed",
}

_TRAFFIC_TOTAL_TIMEOUT_SEC = 15.0
_TRAFFIC_DIRECT_TIMEOUT_SEC = 8.0
_TRAFFIC_CONNECT_TIMEOUT_SEC = 2.5
_TRAFFIC_MAX_PROXY_ATTEMPTS = 2
_traffic_throttled_until: float = 0.0


def reset_traffic_throttle() -> None:
    """Reset traffic upstream throttle timer (for tests)."""
    global _traffic_throttled_until
    _traffic_throttled_until = 0.0


class _TrafficThrottled(Exception):
    """Raised when trafik.ibb.gov.tr returns HTTP 429."""


class TrafficClient:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def _get_json(self, path: str) -> list | dict | int | float | str:
        try:
            return await asyncio.wait_for(
                self._get_json_inner(path),
                timeout=_TRAFFIC_TOTAL_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError as exc:
            raise IettApiError("Traffic API GET timed out") from exc

    async def _get_json_inner(self, path: str) -> list | dict | int | float | str:
        global _traffic_throttled_until
        now = time.monotonic()
        if now < _traffic_throttled_until:
            raise IettApiError("Traffic API rate limit in effect")

        url = f"{settings.trafik_base}/{path}"
        deadline = now + _TRAFFIC_TOTAL_TIMEOUT_SEC
        last_exc: Exception | None = None

        direct_budget = min(_TRAFFIC_DIRECT_TIMEOUT_SEC, max(0.5, deadline - time.monotonic()))
        try:
            async with self._session.get(
                url,
                headers={"User-Agent": settings.user_agent(via_proxy=False)},
                timeout=aiohttp.ClientTimeout(
                    total=direct_budget,
                    connect=min(_TRAFFIC_CONNECT_TIMEOUT_SEC, direct_budget),
                    sock_connect=min(_TRAFFIC_CONNECT_TIMEOUT_SEC, direct_budget),
                ),
            ) as resp:
                if resp.status == 429:
                    delay = parse_retry_after(resp.headers.get("Retry-After"))
                    _traffic_throttled_until = max(
                        _traffic_throttled_until, time.monotonic() + delay
                    )
                    raise _TrafficThrottled(f"Traffic API 429 (Retry-After={delay:.0f}s)")
                resp.raise_for_status()
                text = await read_bounded_text(resp, errors="strict")
            return await asyncio.to_thread(json.loads, text)
        except _TrafficThrottled as exc:
            raise IettApiError("Traffic API rate limit exceeded") from exc
        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            ValueError,
            LookupError,
            RecursionError,
        ) as exc:
            last_exc = exc

        # Optional proxy fallback reusing shared SoapRouteManager quotas & cooldowns
        proxy_urls = settings.effective_soap_proxy_urls
        if proxy_urls:
            from app.services.soap_router import _detect_ambiguous_proxy_tokens

            ambiguous_urls = _detect_ambiguous_proxy_tokens(proxy_urls)
            valid_proxy_urls = [u for u in proxy_urls if u not in ambiguous_urls]
            if ambiguous_urls and not valid_proxy_urls:
                last_exc = ValueError("Invalid proxy configuration")
            router = soap_router_mod.soap_router
            excluded: set[str] = set()
            max_attempts = min(_TRAFFIC_MAX_PROXY_ATTEMPTS, len(valid_proxy_urls))
            for _ in range(max_attempts):
                if time.monotonic() < _traffic_throttled_until:
                    raise IettApiError("Traffic API rate limit in effect")
                remaining = deadline - time.monotonic()
                if remaining <= 0.5:
                    break
                try:
                    ep, wait_sec = await router.acquire_proxy(
                        valid_proxy_urls,
                        excluded,
                        max_wait=max(0.0, remaining - 0.5),
                    )
                except IettApiError as quota_exc:
                    last_exc = quota_exc
                    break
                excluded.add(ep.url)

                if wait_sec > 0:
                    await asyncio.sleep(wait_sec)
                    if time.monotonic() < _traffic_throttled_until:
                        raise IettApiError("Traffic API rate limit in effect")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.5:
                        break

                # Recheck gateway availability right before dispatch in case another
                # request put this proxy into cooldown during our spacing wait.
                if not ep.is_available():
                    continue

                dispatch_gen = ep.failure_gen
                attempt_budget = min(6.0, remaining)
                try:
                    async with self._session.get(
                        url,
                        proxy=ep.url,
                        headers={"User-Agent": settings.user_agent(via_proxy=True)},
                        timeout=aiohttp.ClientTimeout(
                            total=attempt_budget,
                            connect=min(_TRAFFIC_CONNECT_TIMEOUT_SEC, attempt_budget),
                            sock_connect=min(_TRAFFIC_CONNECT_TIMEOUT_SEC, attempt_budget),
                        ),
                    ) as resp:
                        if resp.status == 429:
                            ep.mark_success(expected_gen=dispatch_gen)
                            delay = parse_retry_after(resp.headers.get("Retry-After"))
                            _traffic_throttled_until = max(
                                _traffic_throttled_until, time.monotonic() + delay
                            )
                            raise _TrafficThrottled(
                                f"Traffic API 429 via proxy (Retry-After={delay:.0f}s)"
                            )
                        resp.raise_for_status()
                        text = await read_bounded_text(resp, errors="strict")
                        ep.mark_success(expected_gen=dispatch_gen)
                    return await asyncio.to_thread(json.loads, text)
                except _TrafficThrottled as exc:
                    raise IettApiError("Traffic API rate limit exceeded") from exc
                except aiohttp.ClientHttpProxyError as proxy_exc:
                    if proxy_exc.status == 429:
                        delay = parse_retry_after(
                            proxy_exc.headers.get("Retry-After") if proxy_exc.headers else None
                        )
                        ep.mark_connect_throttled(delay)
                        _traffic_throttled_until = max(
                            _traffic_throttled_until, time.monotonic() + delay
                        )
                        raise IettApiError("Traffic API rate limit exceeded") from proxy_exc
                    ep.mark_failure()
                    last_exc = proxy_exc
                    logger.warning(
                        "Traffic API proxy tunnel failed for %s: %s",
                        path,
                        proxy_exc.status,
                    )
                except aiohttp.ClientResponseError as resp_exc:
                    last_exc = resp_exc
                    if resp_exc.status == 403:
                        ep.mark_failure()
                        logger.warning(
                            "Traffic API proxy blocked (HTTP 403) for %s; trying next proxy.",
                            path,
                        )
                    else:
                        # Healthy tunnel reached upstream; do not cascade across proxies on upstream error
                        ep.mark_success(expected_gen=dispatch_gen)
                        logger.warning(
                            "Traffic API upstream HTTP %s via proxy for %s; not retrying pool.",
                            resp_exc.status,
                            path,
                        )
                        break
                except (
                    aiohttp.ClientError,
                    asyncio.TimeoutError,
                    ValueError,
                    LookupError,
                    RecursionError,
                ) as proxy_exc:
                    if isinstance(proxy_exc, (aiohttp.ClientError, asyncio.TimeoutError)):
                        ep.mark_failure()
                    last_exc = proxy_exc
                    logger.warning(
                        "Traffic API proxy fallback failed for %s: %s",
                        path,
                        type(proxy_exc).__name__,
                    )

        raise IettApiError("Traffic API GET failed") from last_exc

    async def get_traffic_index(self) -> TrafficIndex:
        """City-wide congestion percentage."""
        import math

        data = await self._get_json("TrafficIndex_Sc1_Cont")
        if isinstance(data, bool) or not isinstance(data, (int, float, str)):
            raise IettApiError("Traffic API returned invalid index")
        if isinstance(data, str) and len(data.strip()) > 64:
            raise IettApiError("Traffic API returned oversized index value")
        try:
            value = float(data)
        except (ValueError, OverflowError) as exc:
            raise IettApiError("Traffic API returned non-numeric index") from exc
        if not math.isfinite(value) or not (0.0 <= value <= 100.0):
            raise IettApiError("Traffic API index outside percentage range")
        percent = int(value)
        level = min(7, max(1, round(percent / 16)))
        return TrafficIndex(percent=percent, description=_CONGESTION_LABELS.get(level, "Unknown"))

    async def get_traffic_segments(self) -> list[TrafficSegment]:
        """Per-road segment speeds and congestion levels."""
        data = await self._get_json("SegmentData")
        if not isinstance(data, list):
            raise IettApiError(
                f"Traffic API returned invalid segments payload ({type(data).__name__})"
            )
        segments = await asyncio.to_thread(self._parse_segments, data)
        if data and not segments:
            raise IettApiError("Traffic API returned nonempty segments list with no usable records")
        return segments

    @staticmethod
    def _parse_strict_int(raw: Any) -> int | None:
        import math
        import re

        if raw is None or isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            return raw
        if isinstance(raw, float):
            if not math.isfinite(raw) or not raw.is_integer():
                return None
            try:
                return int(raw)
            except (ValueError, OverflowError):
                return None
        if isinstance(raw, str):
            s = raw.strip()
            # Guard against Python's integer string conversion digit limit (DoS / ValueError)
            if not s or len(s) > 18 or not re.fullmatch(r"[+-]?\d+", s):
                return None
            try:
                return int(s)
            except ValueError:
                return None
        return None

    @staticmethod
    def _parse_strict_speed(raw: Any) -> int | None:
        import math

        if raw is None or isinstance(raw, bool):
            return None
        if not isinstance(raw, (int, float, str)):
            return None
        if isinstance(raw, str) and len(raw.strip()) > 64:
            return None
        try:
            val = float(raw)
        except (ValueError, OverflowError):
            return None
        if not math.isfinite(val) or not (0.0 <= val <= 250.0):
            return None
        return round(val)

    @staticmethod
    def _parse_segments(data: list) -> list[TrafficSegment]:
        from app.services.iett_parser import is_utf8_encodable

        result: list[TrafficSegment] = []
        for r in data:
            if not isinstance(r, dict):
                continue
            if "S" not in r:
                continue
            seg_id = TrafficClient._parse_strict_int(r["S"])
            speed_kmh = TrafficClient._parse_strict_speed(r.get("V", 0))
            congestion = TrafficClient._parse_strict_int(r.get("C", 6))
            if (
                seg_id is None
                or seg_id <= 0
                or speed_kmh is None
                or congestion is None
                or congestion not in _CONGESTION_LABELS
            ):
                continue
            ts_raw = r.get("D", "")
            if ts_raw is None:
                ts = ""
            elif isinstance(ts_raw, str):
                if not is_utf8_encodable(ts_raw):
                    continue
                ts = ts_raw
            else:
                continue
            result.append(
                TrafficSegment(
                    segment_id=seg_id,
                    speed_kmh=speed_kmh,
                    congestion=congestion,
                    timestamp=ts,
                )
            )
        return result
