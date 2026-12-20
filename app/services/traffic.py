"""IBB Traffic API client (trafik.ibb.gov.tr)."""

from __future__ import annotations

import asyncio
import json
import logging
import time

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
                text = await read_bounded_text(resp)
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
            router = soap_router_mod.soap_router
            excluded: set[str] = set()
            max_attempts = min(_TRAFFIC_MAX_PROXY_ATTEMPTS, len(proxy_urls))
            for _ in range(max_attempts):
                if time.monotonic() < _traffic_throttled_until:
                    raise IettApiError("Traffic API rate limit in effect")
                remaining = deadline - time.monotonic()
                if remaining <= 0.5:
                    break
                try:
                    ep, wait_sec = await router.acquire_proxy(
                        proxy_urls,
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
                        text = await read_bounded_text(resp)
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
        data = await self._get_json("TrafficIndex_Sc1_Cont")
        if isinstance(data, bool) or not isinstance(data, (int, float, str)):
            raise IettApiError("Traffic API returned invalid index")
        try:
            value = float(data)
        except (ValueError, OverflowError) as exc:
            raise IettApiError("Traffic API returned non-numeric index") from exc
        if not 0 <= value <= 100:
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
    def _parse_segments(data: list) -> list[TrafficSegment]:
        result: list[TrafficSegment] = []
        for r in data:
            if not isinstance(r, dict):
                continue
            try:
                seg_raw = r["S"]
                spd_raw = r.get("V", 0)
                cong_raw = r.get("C", 6)
                if (
                    isinstance(seg_raw, bool)
                    or isinstance(spd_raw, bool)
                    or isinstance(cong_raw, bool)
                ):
                    continue
                seg_id = int(seg_raw)
                speed_kmh = int(spd_raw)
                congestion = int(cong_raw)
                if seg_id <= 0 or not (0 <= speed_kmh <= 250) or congestion not in _CONGESTION_LABELS:
                    continue
                ts_raw = r.get("D", "")
                ts = ts_raw if isinstance(ts_raw, str) else ""
                result.append(
                    TrafficSegment(
                        segment_id=seg_id,
                        speed_kmh=speed_kmh,
                        congestion=congestion,
                        timestamp=ts,
                    )
                )
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        return result
