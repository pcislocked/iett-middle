"""Tests for v0.5.1 backend fixes (BUG-5, BUG-6, ntcapi UA, traffic resilience)."""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aioresponses import aioresponses
from fastapi.testclient import TestClient

import app.routers.routes as routes_mod
import app.services.ntcapi_client as ntc_mod
from app.config import settings
from app.main import app
from app.services import stop_cache, vehicle_cache
from app.services.cache import _store
from app.services.iett_client import IettApiError
from app.services.traffic import TrafficClient


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def reset_state() -> None:
    _store.clear()
    routes_mod._global_anns_negative_until = 0.0
    ntc_mod._token = None
    ntc_mod._token_expiry = 0.0


@pytest.fixture()
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    connector = aiohttp.TCPConnector(
        resolver=aiohttp.ThreadedResolver() if sys.platform == "win32" else None
    )
    s = aiohttp.ClientSession(connector=connector)
    yield s
    await s.close()


class TestAnnouncementsHonestErrors:
    def test_stop_announcements_returns_502_when_both_sources_fail(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def mock_get_routes(*args, **kwargs):
            return ["500T"]

        async def mock_fetch_filtered(*args, **kwargs):
            raise IettApiError("SOAP down")

        async def mock_get_stop_anns(*args, **kwargs):
            raise RuntimeError("Mobiett down")

        monkeypatch.setattr("app.routers.stops.get_routes_at_stop", mock_get_routes)
        monkeypatch.setattr("app.routers.routes.fetch_filtered_announcements", mock_fetch_filtered)
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_get_stop_anns,
        )
        monkeypatch.setattr("app.routers.stops.get_session", lambda: None)

        r = client.get("/v1/stops/225652/announcements")
        assert r.status_code == 502
        assert "stops:announcements:225652" not in _store

    def test_stop_announcements_returns_502_when_global_fails_and_mobiett_empty(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def mock_get_routes(*args, **kwargs):
            return ["500T"]

        async def mock_fetch_filtered(*args, **kwargs):
            raise IettApiError("SOAP 500 Policy Falsified")

        async def mock_get_stop_anns(*args, **kwargs):
            return []

        monkeypatch.setattr("app.routers.stops.get_routes_at_stop", mock_get_routes)
        monkeypatch.setattr("app.routers.routes.fetch_filtered_announcements", mock_fetch_filtered)
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_get_stop_anns,
        )
        monkeypatch.setattr("app.routers.stops.get_session", lambda: None)

        r = client.get("/v1/stops/225652/announcements")
        assert r.status_code == 502
        assert "stops:announcements:225652" not in _store

    def test_stop_announcements_sets_degraded_header_on_partial_success_and_skips_cache(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def mock_get_routes(*args, **kwargs):
            return ["500T"]

        async def mock_fetch_filtered(*args, **kwargs):
            raise IettApiError("SOAP down")

        async def mock_get_stop_anns(*args, **kwargs):
            return [{"HAT": "500T", "BILGI": "Trafik yoğunluğu"}]

        monkeypatch.setattr("app.routers.stops.get_routes_at_stop", mock_get_routes)
        monkeypatch.setattr("app.routers.routes.fetch_filtered_announcements", mock_fetch_filtered)
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_get_stop_anns,
        )
        monkeypatch.setattr("app.routers.stops.get_session", lambda: None)

        r = client.get("/v1/stops/225652/announcements")
        assert r.status_code == 200
        assert r.headers.get("X-IETT-Announcements-Degraded") == "partial"
        assert len(r.json()) == 1
        assert "stops:announcements:225652" not in _store

    def test_batch_negative_cache_does_not_mask_stop_announcement_error(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mock_client = MagicMock()
        mock_client.get_announcements = AsyncMock(side_effect=IettApiError("SOAP 500"))

        async def mock_get_routes(*args, **kwargs):
            return ["500T"]

        async def mock_get_stop_anns(*args, **kwargs):
            return []

        monkeypatch.setattr("app.routers.stops.get_routes_at_stop", mock_get_routes)
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_get_stop_anns,
        )
        monkeypatch.setattr("app.routers.stops.get_session", lambda: None)

        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=mock_client),
        ):
            r_batch = client.get("/v1/routes/announcements/batch?routes=500T")
            assert r_batch.status_code == 200
            assert r_batch.json() == []

            r_stop = client.get("/v1/stops/225652/announcements")
            assert r_stop.status_code == 502

    def test_route_announcements_returns_502_when_upstream_fails(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def mock_fetch_filtered(*args, **kwargs):
            raise IettApiError("SOAP down")

        async def mock_get_route_stops(*args, **kwargs):
            raise RuntimeError("stops down")

        monkeypatch.setattr("app.routers.routes.fetch_filtered_announcements", mock_fetch_filtered)
        monkeypatch.setattr("app.routers.routes.get_route_stops", mock_get_route_stops)

        r = client.get("/v1/routes/500T/announcements")
        assert r.status_code == 502


class TestPersistentCacheDiagnosticsAndSuggestSource:
    def test_health_exposes_persistent_cache_diagnostics(self, client: TestClient) -> None:
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert "persistent_caches" in body
        for key in ("vehicles", "stops"):
            info = body["persistent_caches"][key]
            assert info["backend"] in ("sqlite", "memory")
            assert "configured_path" in info
            assert "active_path" in info
            assert isinstance(info["is_fallback"], bool)
            assert isinstance(info["count"], int)
            assert info["count"] >= 0

    def test_vehicle_and_stop_cache_info_counts_records(self, monkeypatch: pytest.MonkeyPatch) -> None:
        vehicle_cache.close_connection()
        stop_cache.close_connection()
        monkeypatch.setattr(settings, "vehicle_cache_path", ":memory:")
        monkeypatch.setattr(settings, "stop_cache_path", ":memory:")
        try:
            vehicle_cache.upsert_vehicle("C-466", "34 HO 3200")
            v_info = vehicle_cache.get_cache_info()
            assert v_info["backend"] == "memory"
            assert v_info["is_fallback"] is False
            assert v_info["count"] == 1

            stop_cache.upsert_stop(
                stop_code="225652",
                stop_name="KOZYATAĞI METRO",
                latitude=40.97,
                longitude=29.10,
            )
            s_info = stop_cache.get_cache_info()
            assert s_info["backend"] == "memory"
            assert s_info["is_fallback"] is False
            assert s_info["count"] == 1
        finally:
            vehicle_cache.close_connection()
            stop_cache.close_connection()

    def test_suggest_reports_arac_and_cache_sources(self, client: TestClient) -> None:
        from app.services.arac_client import AracApiError

        mock_arac = MagicMock()
        mock_arac._post_json = AsyncMock(
            return_value={
                "isSuccess": True,
                "data": [{"doorNumber": "C-466", "plate": "34 HO 3200"}],
            }
        )
        with patch("app.routers.arac.AracClient", return_value=mock_arac):
            r_live = client.get("/v1/arac/suggest?q=466")
        assert r_live.status_code == 200
        assert r_live.json() == [{"doorNumber": "C-466", "plate": "34 HO 3200", "source": "arac"}]

        mock_arac._post_json = AsyncMock(side_effect=AracApiError("down", status_code=502))
        with (
            patch("app.routers.arac.AracClient", return_value=mock_arac),
            patch(
                "app.services.vehicle_cache.search_vehicles",
                return_value=[{"door_number": "C-466", "plate": "34 HO 3200"}],
            ),
        ):
            r_cache = client.get("/v1/arac/suggest?q=466")
        assert r_cache.status_code == 200
        assert r_cache.json() == [{"doorNumber": "C-466", "plate": "34 HO 3200", "source": "cache"}]


class TestNtcapiUserAgentAndTrafficResilience:
    async def test_ntcapi_uses_standardized_user_agent_by_default(
        self, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "ntcapi_user_agent", None)
        expected_ua = settings.user_agent(via_proxy=False)

        with aioresponses() as m:
            m.post(
                "https://ntcapi.iett.istanbul/oauth2/v2/auth",
                payload={"access_token": "tok-ua", "expires_in": 3600},
            )
            m.post("https://ntcapi.iett.istanbul/service", payload=[])
            await ntc_mod.get_stop_arrivals("301341", session)

            token_calls = m.requests[("POST", aiohttp.client.URL("https://ntcapi.iett.istanbul/oauth2/v2/auth"))]
            svc_calls = m.requests[("POST", aiohttp.client.URL("https://ntcapi.iett.istanbul/service"))]
            assert token_calls[0].kwargs["headers"]["User-Agent"] == expected_ua
            assert svc_calls[0].kwargs["headers"]["User-Agent"] == expected_ua

    async def test_ntcapi_honors_custom_user_agent_override(
        self, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "ntcapi_user_agent", "custom-ntc-ua/1.0")
        with aioresponses() as m:
            m.post(
                "https://ntcapi.iett.istanbul/oauth2/v2/auth",
                payload={"access_token": "tok-custom", "expires_in": 3600},
            )
            m.post("https://ntcapi.iett.istanbul/service", payload=[])
            await ntc_mod.get_stop_arrivals("301341", session)

            token_calls = m.requests[("POST", aiohttp.client.URL("https://ntcapi.iett.istanbul/oauth2/v2/auth"))]
            assert token_calls[0].kwargs["headers"]["User-Agent"] == "custom-ntc-ua/1.0"

    async def test_traffic_client_falls_back_to_proxy_on_direct_failure(
        self, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "soap_proxy_urls", "http://10.147.20.49:8888")
        tc = TrafficClient(session)
        url = f"{settings.trafik_base}/TrafficIndex_Sc1_Cont"
        with aioresponses() as m:
            m.get(url, status=403)
            m.get(url, payload=64)
            res = await tc.get_traffic_index()
            assert res.percent == 64
            calls = m.requests[("GET", aiohttp.client.URL(url))]
            assert len(calls) == 2
            assert calls[0].kwargs.get("proxy") is None
            assert calls[1].kwargs.get("proxy") == "http://10.147.20.49:8888"
            assert calls[1].kwargs["headers"]["User-Agent"] == settings.user_agent(via_proxy=True)

    def test_traffic_router_uses_extended_stale_ttl(self, client: TestClient) -> None:
        assert settings.cache_stale_ttl_traffic == 600
        with patch("app.routers.traffic.cache_get_or_fetch", new_callable=AsyncMock) as mock_cache:
            mock_cache.return_value = {"percent": 42, "description": "Moderate"}
            r = client.get("/v1/traffic/index")
            assert r.status_code == 200
            assert mock_cache.call_args.kwargs["stale_ttl"] == 600
