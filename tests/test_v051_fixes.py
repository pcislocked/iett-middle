"""Tests for v0.5.1 backend fixes (BUG-5, BUG-6, ntcapi UA, traffic resilience)."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import httpx
import pytest
from aioresponses import aioresponses
from fastapi.testclient import TestClient

import app.routers.routes as routes_mod
import app.services.ntcapi_client as ntc_mod
import app.services.soap_router as soap_router_mod
from app.config import settings
from app.main import app
from app.models.traffic import TrafficIndex, TrafficSegment
from app.services import stop_cache, vehicle_cache
from app.services.cache import _store, cancel_background_tasks
from app.services.iett_client import IettApiError
from app.services.soap_router import SoapRouteManager
from app.services.traffic import TrafficClient, reset_traffic_throttle


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def reset_state() -> None:
    _store.clear()
    routes_mod._global_anns_negative_entry = None
    routes_mod._global_anns_last_neg_err = None
    routes_mod._global_anns_inflight = None
    ntc_mod._token = None
    ntc_mod._token_expiry = 0.0
    reset_traffic_throttle()
    soap_router_mod.soap_router = SoapRouteManager()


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
            assert "stops:announcements:225652" not in _store

    async def test_concurrent_batch_first_then_stop_does_not_leak_empty_on_soap_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_failing_soap():
            started.set()
            await release.wait()
            raise IettApiError("SOAP 500")

        mock_client = MagicMock()
        mock_client.get_announcements = AsyncMock(side_effect=slow_failing_soap)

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

        transport = httpx.ASGITransport(app=app)
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=mock_client),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                batch_task = asyncio.create_task(
                    ac.get("/v1/routes/announcements/batch?routes=500T")
                )
                await started.wait()
                stop_task = asyncio.create_task(ac.get("/v1/stops/225652/announcements"))
                await asyncio.sleep(0.05)
                release.set()
                r_batch, r_stop = await asyncio.gather(batch_task, stop_task)

        assert r_batch.status_code == 200
        assert r_batch.json() == []
        assert r_stop.status_code == 502
        assert "stops:announcements:225652" not in _store
        assert mock_client.get_announcements.await_count == 1

    async def test_concurrent_stop_first_then_batch_does_not_crash_batch_on_soap_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_failing_soap():
            started.set()
            await release.wait()
            raise IettApiError("SOAP 500")

        mock_client = MagicMock()
        mock_client.get_announcements = AsyncMock(side_effect=slow_failing_soap)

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

        transport = httpx.ASGITransport(app=app)
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=mock_client),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                stop_task = asyncio.create_task(ac.get("/v1/stops/225652/announcements"))
                await started.wait()
                batch_task = asyncio.create_task(
                    ac.get("/v1/routes/announcements/batch?routes=500T")
                )
                await asyncio.sleep(0.05)
                release.set()
                r_stop, r_batch = await asyncio.gather(stop_task, batch_task)

        assert r_stop.status_code == 502
        assert r_batch.status_code == 200
        assert r_batch.json() == []
        assert "stops:announcements:225652" not in _store
        assert mock_client.get_announcements.await_count == 1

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
        assert "routes:announcements:500T" not in _store

    def test_route_announcements_mixed_mobiett_failure_with_empty_global_returns_502_uncached(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def mock_fetch_filtered(*args, **kwargs):
            return []

        async def mock_get_route_stops(*args, **kwargs):
            return [
                {"stop_code": "100001", "direction": "G"},
                {"stop_code": "100002", "direction": "G"},
                {"stop_code": "100003", "direction": "G"},
            ]

        async def mock_get_stop_anns(self, dcode: str):
            if dcode == "100002":
                return []
            raise RuntimeError("Mobiett timeout")

        monkeypatch.setattr("app.routers.routes.fetch_filtered_announcements", mock_fetch_filtered)
        monkeypatch.setattr("app.routers.routes.get_route_stops", mock_get_route_stops)
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_get_stop_anns,
        )

        r = client.get("/v1/routes/500T/announcements")
        assert r.status_code == 502
        assert "routes:announcements:500T" not in _store

    def test_route_announcements_all_mobiett_fail_with_empty_global_returns_502(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def mock_fetch_filtered(*args, **kwargs):
            return []

        async def mock_get_route_stops(*args, **kwargs):
            return [
                {"stop_code": "100001", "direction": "G"},
                {"stop_code": "100002", "direction": "G"},
            ]

        async def mock_get_stop_anns(self, dcode: str):
            raise RuntimeError("Mobiett down")

        monkeypatch.setattr("app.routers.routes.fetch_filtered_announcements", mock_fetch_filtered)
        monkeypatch.setattr("app.routers.routes.get_route_stops", mock_get_route_stops)
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_get_stop_anns,
        )

        r = client.get("/v1/routes/500T/announcements")
        assert r.status_code == 502
        assert "routes:announcements:500T" not in _store

    async def test_concurrent_followers_receive_degraded_header_for_stop_and_route(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1) Stop announcements concurrent leader + follower
        stop_started = asyncio.Event()
        stop_release = asyncio.Event()
        stop_calls = 0

        async def mock_get_routes(*args, **kwargs):
            return ["500T"]

        async def mock_fetch_filtered_fail(*args, **kwargs):
            raise IettApiError("SOAP down")

        async def slow_mobiett_stop(self, dcode: str):
            nonlocal stop_calls
            stop_calls += 1
            stop_started.set()
            await stop_release.wait()
            return [{"HAT": "500T", "BILGI": "Köprü yoğunluğu"}]

        monkeypatch.setattr("app.routers.stops.get_routes_at_stop", mock_get_routes)
        monkeypatch.setattr(
            "app.routers.routes.fetch_filtered_announcements", mock_fetch_filtered_fail
        )
        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            slow_mobiett_stop,
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            t1 = asyncio.create_task(ac.get("/v1/stops/225652/announcements"))
            await stop_started.wait()
            t2 = asyncio.create_task(ac.get("/v1/stops/225652/announcements"))
            await asyncio.sleep(0.05)
            stop_release.set()
            r1, r2 = await asyncio.gather(t1, t2)

        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.headers.get("X-IETT-Announcements-Degraded") == "partial"
        assert r2.headers.get("X-IETT-Announcements-Degraded") == "partial"
        assert stop_calls == 1
        assert "stops:announcements:225652" not in _store

        # 2) Route announcements concurrent leader + follower with 1/2 Mobiett failing
        route_started = asyncio.Event()
        route_release = asyncio.Event()

        async def mock_fetch_filtered_ok(*args, **kwargs):
            return [
                {
                    "route_code": "500T",
                    "route_name": "TUZLA",
                    "type": "Güzergah",
                    "updated_at": "10:00",
                    "message": "Global notice",
                }
            ]

        async def mock_get_route_stops(*args, **kwargs):
            return [
                {"stop_code": "100001", "direction": "G"},
                {"stop_code": "100002", "direction": "G"},
                {"stop_code": "100003", "direction": "G"},
            ]

        async def slow_mixed_mobiett(self, dcode: str):
            route_started.set()
            await route_release.wait()
            if dcode == "100002":
                return []
            raise RuntimeError("Mobiett partial fail")

        monkeypatch.setattr(
            "app.routers.routes.fetch_filtered_announcements", mock_fetch_filtered_ok
        )
        monkeypatch.setattr("app.routers.routes.get_route_stops", mock_get_route_stops)
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            slow_mixed_mobiett,
        )

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            rt1 = asyncio.create_task(ac.get("/v1/routes/500T/announcements"))
            await route_started.wait()
            rt2 = asyncio.create_task(ac.get("/v1/routes/500T/announcements"))
            await asyncio.sleep(0.05)
            route_release.set()
            rr1, rr2 = await asyncio.gather(rt1, rt2)

        assert rr1.status_code == 200 and rr2.status_code == 200
        assert rr1.headers.get("X-IETT-Announcements-Degraded") == "partial"
        assert rr2.headers.get("X-IETT-Announcements-Degraded") == "partial"
        assert "routes:announcements:500T" not in _store

    def test_expired_cache_entries_do_not_suppress_502_for_announcements(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        past = time.monotonic() - 10.0
        _store["stops:announcements:225652"] = ([], past - 60.0, past, time.time() - 70.0)
        _store["routes:announcements:500T"] = ([], past - 60.0, past, time.time() - 70.0)
        # Also simulate an expired /batch negative cache sitting unswept in _store
        _store["routes:announcements:global"] = ([], past - 60.0, past, time.time() - 70.0)

        mock_client = MagicMock()
        mock_client.get_announcements = AsyncMock(side_effect=IettApiError("SOAP down"))

        async def mock_get_routes(*args, **kwargs):
            return ["500T"]

        async def mock_get_route_stops(*args, **kwargs):
            raise RuntimeError("stops down")

        async def mock_get_stop_anns(*args, **kwargs):
            return []

        monkeypatch.setattr("app.routers.stops.get_routes_at_stop", mock_get_routes)
        monkeypatch.setattr("app.routers.routes.get_route_stops", mock_get_route_stops)
        monkeypatch.setattr("app.routers.stops.get_session", lambda: None)
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_get_stop_anns,
        )

        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=mock_client),
        ):
            r_stop = client.get("/v1/stops/225652/announcements")
            assert r_stop.status_code == 502
            assert "stops:announcements:225652" not in _store

            r_route = client.get("/v1/routes/500T/announcements")
            assert r_route.status_code == 502
            assert "routes:announcements:500T" not in _store


class TestPersistentCacheDiagnosticsAndSuggestSource:
    def test_health_exposes_sanitized_persistent_cache_diagnostics(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vehicle_cache.close_connection()
        stop_cache.close_connection()
        monkeypatch.setattr(settings, "vehicle_cache_path", ":memory:")
        monkeypatch.setattr(settings, "stop_cache_path", ":memory:")
        try:
            resp = client.get("/health")
            assert resp.status_code == 200
            body = resp.json()
            assert "persistent_caches" in body
            for key in ("vehicles", "stops"):
                info = body["persistent_caches"][key]
                assert info["backend"] == "memory"
                assert info["storage"] == "memory"
                assert info["is_fallback"] is False
                assert isinstance(info["count"], int)
                assert info["count"] >= 0
                assert "configured_path" not in info
                assert "active_path" not in info
        finally:
            vehicle_cache.close_connection()
            stop_cache.close_connection()

    def test_vehicle_and_stop_cache_info_counts_records(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vehicle_cache.close_connection()
        stop_cache.close_connection()
        monkeypatch.setattr(settings, "vehicle_cache_path", ":memory:")
        monkeypatch.setattr(settings, "stop_cache_path", ":memory:")
        try:
            vehicle_cache.upsert_vehicle("C-466", "34 HO 3200")
            v_info = vehicle_cache.get_cache_info()
            assert v_info["backend"] == "memory"
            assert v_info["storage"] == "memory"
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
            assert s_info["storage"] == "memory"
            assert s_info["is_fallback"] is False
            assert s_info["count"] == 1
        finally:
            vehicle_cache.close_connection()
            stop_cache.close_connection()

    def test_worker_threads_pin_to_selected_sqlite_fallback_backend(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        configured_file = tmp_path / "configured_vehicles.db"
        fallback_file = tmp_path / "fallback_vehicles.db"

        vehicle_cache.close_connection()
        monkeypatch.setattr(settings, "vehicle_cache_path", str(configured_file))

        orig_open = vehicle_cache._open_vehicle_conn
        fail_configured = True

        def flaky_open(target: str, *, uri: bool = False):
            if target == str(configured_file) and fail_configured:
                raise OSError("transient permission denied")
            if target == "/tmp/vehicles.db":
                return orig_open(str(fallback_file), uri=False)
            return orig_open(target, uri=uri)

        monkeypatch.setattr(vehicle_cache, "_open_vehicle_conn", flaky_open)
        try:
            # First thread fails configured path and falls back to tmp_fallback
            vehicle_cache.upsert_vehicle("C-777", "34 PIN 777")
            info_main = vehicle_cache.get_cache_info()
            assert info_main["backend"] == "sqlite"
            assert info_main["storage"] == "tmp_fallback"
            assert info_main["is_fallback"] is True
            assert info_main["count"] == 1

            # Even if configured path becomes writable again, worker thread must stay pinned
            # to the initialized fallback database for this connection generation.
            fail_configured = False
            worker_result: dict[str, object] = {}

            def worker() -> None:
                worker_result["found"] = vehicle_cache.get_vehicle("C-777")
                worker_result["info"] = vehicle_cache.get_cache_info()

            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=5.0)
            assert not t.is_alive()
            found_vehicle = worker_result["found"]
            assert isinstance(found_vehicle, dict)
            assert found_vehicle["plate"] == "34 PIN 777"
            assert worker_result["info"] == {
                "backend": "sqlite",
                "storage": "tmp_fallback",
                "is_fallback": True,
                "count": 1,
            }
            assert not configured_file.exists()
        finally:
            vehicle_cache.close_connection()

    def test_stop_cache_worker_threads_pin_to_selected_sqlite_fallback_backend(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        configured_file = tmp_path / "configured_stops.db"
        fallback_file = tmp_path / "fallback_stops.db"

        stop_cache.close_connection()
        monkeypatch.setattr(settings, "stop_cache_path", str(configured_file))

        orig_open = stop_cache._open_stop_conn
        fail_configured = True

        def flaky_open(target: str, *, uri: bool = False):
            if target == str(configured_file) and fail_configured:
                raise OSError("transient permission denied")
            if target == "/tmp/stops.db":
                return orig_open(str(fallback_file), uri=False)
            return orig_open(target, uri=uri)

        monkeypatch.setattr(stop_cache, "_open_stop_conn", flaky_open)
        try:
            stop_cache.upsert_stop(
                stop_code="225652",
                stop_name="KOZYATAĞI METRO",
                latitude=40.97,
                longitude=29.10,
            )
            info_main = stop_cache.get_cache_info()
            assert info_main["backend"] == "sqlite"
            assert info_main["storage"] == "tmp_fallback"
            assert info_main["is_fallback"] is True
            assert info_main["count"] == 1

            fail_configured = False
            worker_result: dict[str, object] = {}

            def worker() -> None:
                worker_result["stop"] = stop_cache.get_stop("225652")
                worker_result["info"] = stop_cache.get_cache_info()

            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=5.0)
            assert not t.is_alive()
            assert worker_result["stop"] is not None
            assert worker_result["info"] == {
                "backend": "sqlite",
                "storage": "tmp_fallback",
                "is_fallback": True,
                "count": 1,
            }
            assert not configured_file.exists()
        finally:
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

            token_calls = m.requests[
                ("POST", aiohttp.client.URL("https://ntcapi.iett.istanbul/oauth2/v2/auth"))
            ]
            svc_calls = m.requests[
                ("POST", aiohttp.client.URL("https://ntcapi.iett.istanbul/service"))
            ]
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

            token_calls = m.requests[
                ("POST", aiohttp.client.URL("https://ntcapi.iett.istanbul/oauth2/v2/auth"))
            ]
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

    async def test_traffic_client_429_retry_after_skips_proxies_and_enforces_backoff(
        self, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            settings,
            "soap_proxy_urls",
            "http://10.147.20.49:8888,http://10.147.20.50:8888",
        )
        tc = TrafficClient(session)
        url = f"{settings.trafik_base}/TrafficIndex_Sc1_Cont"
        with aioresponses() as m:
            m.get(url, status=429, headers={"Retry-After": "120"})
            with pytest.raises(IettApiError, match="rate limit"):
                await tc.get_traffic_index()
            # Second call during backoff window must fail immediately with 0 HTTP attempts
            with pytest.raises(IettApiError, match="rate limit"):
                await tc.get_traffic_index()

            calls = m.requests[("GET", aiohttp.client.URL(url))]
            assert len(calls) == 1
            assert calls[0].kwargs.get("proxy") is None

    async def test_traffic_client_proxy_429_stops_without_retrying_second_proxy(
        self, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        p1 = "http://10.147.20.49:8888"
        p2 = "http://10.147.20.50:8888"
        monkeypatch.setattr(settings, "soap_proxy_urls", f"{p1},{p2}")
        monkeypatch.setattr(settings, "soap_proxy_min_interval", 0.0)
        tc = TrafficClient(session)
        url = f"{settings.trafik_base}/TrafficIndex_Sc1_Cont"
        with aioresponses() as m:
            m.get(url, status=403)
            m.get(url, status=429, headers={"Retry-After": "90"})
            with pytest.raises(IettApiError, match="rate limit"):
                await tc.get_traffic_index()
            # Subsequent request must immediately honor Retry-After with 0 calls
            with pytest.raises(IettApiError, match="rate limit"):
                await tc.get_traffic_index()

            calls = m.requests[("GET", aiohttp.client.URL(url))]
            assert len(calls) == 2
            assert calls[0].kwargs.get("proxy") is None
            assert calls[1].kwargs.get("proxy") in {p1, p2}

    async def test_traffic_client_upstream_500_via_proxy_does_not_cascade_pool(
        self, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        p1 = "http://10.147.20.49:8888"
        p2 = "http://10.147.20.50:8888"
        monkeypatch.setattr(settings, "soap_proxy_urls", f"{p1},{p2}")
        monkeypatch.setattr(settings, "soap_proxy_min_interval", 0.0)
        tc = TrafficClient(session)
        url = f"{settings.trafik_base}/TrafficIndex_Sc1_Cont"
        with aioresponses() as m:
            m.get(url, status=403)
            m.get(url, status=500)
            with pytest.raises(IettApiError):
                await tc.get_traffic_index()

            calls = m.requests[("GET", aiohttp.client.URL(url))]
            assert len(calls) == 2
            used_proxy = calls[1].kwargs.get("proxy")
            assert used_proxy in {p1, p2}
            assert soap_router_mod.soap_router.get_endpoint(used_proxy).is_available() is True

    async def test_traffic_client_respects_shared_proxy_quota_exhaustion(
        self, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        proxy_url = "http://10.147.20.49:8888"
        monkeypatch.setattr(settings, "soap_proxy_urls", proxy_url)
        monkeypatch.setattr(settings, "soap_proxy_max_per_window", 2)
        monkeypatch.setattr(settings, "soap_proxy_window_seconds", 120.0)
        monkeypatch.setattr(settings, "soap_proxy_min_interval", 0.0)

        ep = soap_router_mod.soap_router.get_endpoint(proxy_url)
        now = time.monotonic()
        ep.history.extend([now - 5.0, now - 1.0])

        tc = TrafficClient(session)
        url = f"{settings.trafik_base}/TrafficIndex_Sc1_Cont"
        with aioresponses() as m:
            m.get(url, status=403)
            with pytest.raises(IettApiError):
                await tc.get_traffic_index()
            calls = m.requests[("GET", aiohttp.client.URL(url))]
            # Only direct call made; proxy skipped due to exhausted rolling window quota
            assert len(calls) == 1
            assert calls[0].kwargs.get("proxy") is None

    async def test_traffic_client_concurrent_proxy_selection_distributes_across_pool(
        self, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        p1 = "http://10.147.20.49:8888"
        p2 = "http://10.147.20.50:8888"
        monkeypatch.setattr(settings, "soap_proxy_urls", f"{p1},{p2}")
        monkeypatch.setattr(settings, "soap_proxy_min_interval", 2.0)
        monkeypatch.setattr(settings, "soap_proxy_max_per_window", 45)

        tc = TrafficClient(session)
        url = f"{settings.trafik_base}/TrafficIndex_Sc1_Cont"
        with aioresponses() as m:
            # 2 direct 403s + 2 proxy 200s
            m.get(url, status=403)
            m.get(url, status=403)
            m.get(url, payload=55)
            m.get(url, payload=56)

            r1, r2 = await asyncio.gather(tc.get_traffic_index(), tc.get_traffic_index())
            assert {r1.percent, r2.percent} == {55, 56}

            calls = m.requests[("GET", aiohttp.client.URL(url))]
            proxy_calls = [c.kwargs.get("proxy") for c in calls if c.kwargs.get("proxy")]
            assert len(proxy_calls) == 2
            assert set(proxy_calls) == {p1, p2}

    async def test_traffic_endpoints_serve_stale_on_refresh_failure_and_502_after_expiry(
        self,
    ) -> None:
        assert settings.cache_stale_ttl_traffic == 600
        mock_tc = MagicMock()
        mock_tc.get_traffic_index = AsyncMock(
            return_value=TrafficIndex(percent=42, description="Moderate")
        )
        mock_tc.get_traffic_segments = AsyncMock(
            return_value=[
                TrafficSegment(
                    segment_id=1,
                    speed_kmh=48,
                    congestion=2,
                    congestion_label="Open",
                    timestamp="2026-12-20T00:00:00",
                )
            ]
        )

        transport = httpx.ASGITransport(app=app)
        with (
            patch("app.routers.traffic.get_session", return_value=MagicMock()),
            patch("app.routers.traffic.TrafficClient", return_value=mock_tc),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                # 1) Populate both endpoints fresh
                ri = await ac.get("/v1/traffic/index")
                rs = await ac.get("/v1/traffic/segments")
                assert ri.status_code == 200 and ri.json()["percent"] == 42
                assert rs.status_code == 200 and len(rs.json()) == 1

                # Verify 600s stale window was stored on both keys
                for key in ("traffic:index", "traffic:segments"):
                    val, fresh_exp, stale_exp, created_at = _store[key]
                    assert (stale_exp - fresh_exp) == pytest.approx(600.0, abs=1.0)
                    # Shift both entries into the stale window (fresh expired, stale still valid)
                    now = time.monotonic()
                    _store[key] = (val, now - 10.0, now + 300.0, created_at)

                # 2) Upstream fails during stale window -> stale data still served, background refresh fails safely
                mock_tc.get_traffic_index = AsyncMock(side_effect=IettApiError("upstream down"))
                mock_tc.get_traffic_segments = AsyncMock(
                    side_effect=IettApiError("upstream down")
                )

                ri_stale = await ac.get("/v1/traffic/index")
                rs_stale = await ac.get("/v1/traffic/segments")
                await asyncio.sleep(0.05)
                await cancel_background_tasks()

                assert ri_stale.status_code == 200 and ri_stale.json()["percent"] == 42
                assert rs_stale.status_code == 200 and len(rs_stale.json()) == 1

                # 3) Once expired and swept out of store, upstream failure returns 502 for both endpoints
                _store.pop("traffic:index", None)
                _store.pop("traffic:segments", None)

                ri_exp = await ac.get("/v1/traffic/index")
                rs_exp = await ac.get("/v1/traffic/segments")
                assert ri_exp.status_code == 502
                assert rs_exp.status_code == 502
