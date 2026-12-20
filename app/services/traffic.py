"""IBB Traffic API client (tkmservices.ibb.gov.tr)."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from typing import Any

import aiohttp

from app.config import settings
from app.models.traffic import TrafficIndex, TrafficSegment
from app.services.iett_client import IettApiError
from app.services.soap_router import soap_router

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


def _parse_percent(raw: Any, *, required: bool) -> int | None:
    if raw is None and not required:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        if required:
            raise IettApiError("Traffic API returned invalid index")
        return None
    try:
        value = float(raw.strip() if isinstance(raw, str) else raw)
    except (ValueError, OverflowError) as exc:
        if required:
            raise IettApiError("Traffic API returned non-numeric index") from exc
        return None
    if not math.isfinite(value) or not 0 <= value <= 100:
        if required:
            raise IettApiError("Traffic API index outside percentage range")
        return None
    return int(value)


class TrafficClient:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def _get_json(self, path: str) -> list | dict | int | float | str:
        url = f"{settings.trafik_base.rstrip('/')}/{path}"
        try:
            text = await soap_router.get(
                self._session,
                url,
                headers={},
                timeout=aiohttp.ClientTimeout(total=15),
            )
            return await asyncio.to_thread(json.loads, text)
        except IettApiError:
            raise
        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            ValueError,
            LookupError,
            RecursionError,
        ) as exc:
            raise IettApiError(f"Traffic API GET failed ({type(exc).__name__})") from exc

    async def get_traffic_index(self) -> TrafficIndex:
        """City-wide congestion percentage (plus Anatolian/European breakdown when provided)."""
        data = await self._get_json("TrafficIndex_Sc1_Cont")
        anatolia_percent: int | None = None
        europe_percent: int | None = None
        if isinstance(data, dict):
            percent = _parse_percent(data.get("TI"), required=True)
            assert percent is not None
            anatolia_percent = _parse_percent(data.get("TI_An"), required=False)
            europe_percent = _parse_percent(data.get("TI_Av"), required=False)
        else:
            percent = _parse_percent(data, required=True)
            assert percent is not None
        level = min(7, max(1, round(percent / 16)))
        return TrafficIndex(
            percent=percent,
            description=_CONGESTION_LABELS.get(level, "Unknown"),
            anatolia_percent=anatolia_percent,
            europe_percent=europe_percent,
        )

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
