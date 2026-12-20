"""Tests for app.services.traffic — TrafficClient HTTP calls + parsing."""

from __future__ import annotations

import sys
import time
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from aioresponses import aioresponses

from app.services.iett_client import IettApiError
from app.services.soap_router import soap_router
from app.services.traffic import TrafficClient


@pytest.fixture()
async def tc() -> AsyncIterator[TrafficClient]:
    import aiohttp as _aiohttp

    connector = _aiohttp.TCPConnector(
        resolver=_aiohttp.ThreadedResolver() if sys.platform == "win32" else None
    )
    session = _aiohttp.ClientSession(connector=connector)
    yield TrafficClient(session)
    await session.close()


class TestTrafficClient:
    @pytest.mark.parametrize("payload", [{}, [], True, -0.5, 101, "NaN", "inf"])
    async def test_invalid_index_is_not_cached_as_zero(
        self, tc: TrafficClient, payload: object
    ) -> None:
        from app.config import settings

        with aioresponses() as m:
            m.get(f"{settings.trafik_base}/TrafficIndex_Sc1_Cont", payload=payload)
            with pytest.raises(IettApiError):
                await tc.get_traffic_index()

    async def test_oversized_traffic_response_is_rejected(self, tc: TrafficClient) -> None:
        from app.config import settings
        from app.utils.http import MAX_UPSTREAM_RESPONSE_BYTES

        with aioresponses() as m:
            m.get(
                f"{settings.trafik_base}/SegmentData",
                body="[]",
                headers={"Content-Length": str(MAX_UPSTREAM_RESPONSE_BYTES + 1)},
            )
            with pytest.raises(IettApiError):
                await tc.get_traffic_segments()

    async def test_get_traffic_index_parses_tkm_json_object(self, tc: TrafficClient) -> None:
        from app.config import settings

        assert "tkmservices.ibb.gov.tr" in settings.trafik_base
        url = f"{settings.trafik_base}/TrafficIndex_Sc1_Cont"
        with aioresponses() as m:
            m.get(url, payload={"TI": 54, "TI_An": 62, "TI_Av": 51})
            result = await tc.get_traffic_index()
        assert result.percent == 54
        assert result.anatolia_percent == 62
        assert result.europe_percent == 51
        assert result.description == "Moderate"

    async def test_get_traffic_index_ignores_invalid_optional_side_fields(
        self, tc: TrafficClient
    ) -> None:
        from app.config import settings

        url = f"{settings.trafik_base}/TrafficIndex_Sc1_Cont"
        with aioresponses() as m:
            m.get(url, payload={"TI": 54, "TI_An": "bad", "TI_Av": 150})
            result = await tc.get_traffic_index()
        assert result.percent == 54
        assert result.anatolia_percent is None
        assert result.europe_percent is None

    async def test_get_traffic_index_returns_percent_and_description(
        self, tc: TrafficClient
    ) -> None:
        from app.config import settings

        url = f"{settings.trafik_base}/TrafficIndex_Sc1_Cont"
        with aioresponses() as m:
            m.get(url, payload=48)
            result = await tc.get_traffic_index()
        assert result.percent == 48
        assert result.description  # should map to a label string

    async def test_get_traffic_index_zero_percent(self, tc: TrafficClient) -> None:
        from app.config import settings

        url = f"{settings.trafik_base}/TrafficIndex_Sc1_Cont"
        with aioresponses() as m:
            m.get(url, payload=0)
            result = await tc.get_traffic_index()
        assert result.percent == 0

    async def test_get_traffic_index_raises_on_http_error(self, tc: TrafficClient) -> None:
        from app.config import settings

        url = f"{settings.trafik_base}/TrafficIndex_Sc1_Cont"
        with aioresponses() as m:
            m.get(url, status=503)
            with pytest.raises(IettApiError):
                await tc.get_traffic_index()

    async def test_get_traffic_segments_parses_list(self, tc: TrafficClient) -> None:
        from app.config import settings

        url = f"{settings.trafik_base}/SegmentData"
        segment_data = [
            {"S": "1001", "V": "45", "C": "3", "D": "2026-03-02T01:00:00"},
            {"S": "1002", "V": "20", "C": "5", "D": "2026-03-02T01:00:00"},
        ]
        with aioresponses() as m:
            m.get(url, payload=segment_data)
            result = await tc.get_traffic_segments()
        assert len(result) == 2
        assert result[0].segment_id == 1001
        assert result[0].speed_kmh == 45
        assert result[0].congestion == 3
        assert result[1].segment_id == 1002

    async def test_get_traffic_segments_returns_empty_on_non_list(self, tc: TrafficClient) -> None:
        from app.config import settings

        url = f"{settings.trafik_base}/SegmentData"
        with aioresponses() as m:
            m.get(url, payload={"error": "unavailable"})
            result = await tc.get_traffic_segments()
        assert result == []

    async def test_get_traffic_segments_skips_malformed_entry(self, tc: TrafficClient) -> None:
        from app.config import settings

        url = f"{settings.trafik_base}/SegmentData"
        segment_data = [
            {"S": "not-an-int", "V": "xx", "C": "y"},  # malformed
            {"S": "2001", "V": "60", "C": "2", "D": "ts"},
        ]
        with aioresponses() as m:
            m.get(url, payload=segment_data)
            result = await tc.get_traffic_segments()
        # Malformed entry is skipped; valid one retained
        assert len(result) == 1
        assert result[0].segment_id == 2001

    async def test_get_traffic_segments_raises_on_http_error(self, tc: TrafficClient) -> None:
        from app.config import settings

        url = f"{settings.trafik_base}/SegmentData"
        with aioresponses() as m:
            m.get(url, status=500)
            with pytest.raises(IettApiError):
                await tc.get_traffic_segments()

    async def test_congestion_labels_mapping(self, tc: TrafficClient) -> None:
        """Different percent values map to expected congestion description labels."""
        from app.config import settings

        url = f"{settings.trafik_base}/TrafficIndex_Sc1_Cont"
        # 48% → level ~3 → "Moderate"
        with aioresponses() as m:
            m.get(url, payload=48)
            result = await tc.get_traffic_index()
        assert result.percent == 48
        assert result.description == "Moderate"

    async def test_get_traffic_index_falls_back_to_proxy_pool_on_direct_timeout(self) -> None:
        from app.config import settings

        proxy_url = "http://proxy1.test:8888"
        proxy_resp = Mock()
        proxy_resp.status = 200
        proxy_resp.raise_for_status = Mock()
        proxy_resp.text = AsyncMock(return_value='{"TI": 37, "TI_An": 31, "TI_Av": 42}')

        session = AsyncMock(spec=aiohttp.ClientSession)
        session.get.side_effect = [
            TimeoutError("direct timed out"),
            AsyncMock(__aenter__=AsyncMock(return_value=proxy_resp), __aexit__=AsyncMock()),
            AsyncMock(__aenter__=AsyncMock(return_value=proxy_resp), __aexit__=AsyncMock()),
        ]

        tc = TrafficClient(session)
        with (
            patch.object(settings, "soap_proxy_urls", proxy_url),
            patch.object(settings, "soap_proxy_min_interval", 0.0),
        ):
            # SOAP Layer7 throttling must NOT block TKM traffic GET requests.
            soap_router._throttled_until = time.monotonic() + 120.0

            first = await tc.get_traffic_index()
            assert first.percent == 37
            assert first.anatolia_percent == 31
            assert first.europe_percent == 42
            assert soap_router.is_get_direct_healthy is False
            assert session.get.call_count == 2
            assert "proxy" not in session.get.call_args_list[0].kwargs
            assert session.get.call_args_list[1].kwargs["proxy"] == proxy_url

            # Subsequent call skips dead direct probe and routes straight through proxy.
            second = await tc.get_traffic_index()
            assert second.percent == 37
            assert session.get.call_count == 3
            assert session.get.call_args_list[2].kwargs["proxy"] == proxy_url

    async def test_get_traffic_index_raises_when_direct_and_proxies_fail(self) -> None:
        from app.config import settings

        session = AsyncMock(spec=aiohttp.ClientSession)
        session.get.side_effect = TimeoutError("all timed out")

        tc = TrafficClient(session)
        with (
            patch.object(settings, "soap_proxy_urls", "http://proxy1.test:8888"),
            patch.object(settings, "soap_proxy_min_interval", 0.0),
        ):
            with pytest.raises(IettApiError):
                await tc.get_traffic_index()
