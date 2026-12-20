"""IBB Traffic API client (trafik.ibb.gov.tr)."""

from __future__ import annotations

import asyncio
import json
import logging

import aiohttp

from app.config import settings
from app.models.traffic import TrafficIndex, TrafficSegment
from app.services.iett_client import IettApiError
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


class TrafficClient:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def _get_json(self, path: str) -> list | dict | int | float | str:
        url = f"{settings.trafik_base}/{path}"
        try:
            async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                resp.raise_for_status()
                text = await read_bounded_text(resp)
            return await asyncio.to_thread(json.loads, text)
        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            ValueError,
            LookupError,
            RecursionError,
        ) as exc:
            raise IettApiError("Traffic API GET failed") from exc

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
            return []
        return await asyncio.to_thread(self._parse_segments, data)

    @staticmethod
    def _parse_segments(data: list) -> list[TrafficSegment]:
        result: list[TrafficSegment] = []
        for r in data:
            try:
                result.append(
                    TrafficSegment(
                        segment_id=int(r["S"]),
                        speed_kmh=int(r.get("V", 0)),
                        congestion=int(r.get("C", 6)),
                        timestamp=r.get("D", ""),
                    )
                )
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        return result
