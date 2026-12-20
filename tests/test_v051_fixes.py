"""Tests for v0.5.1 backend fixes (BUG-5, BUG-6, ntcapi UA, traffic resilience)."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import httpx
import pytest
from aioresponses import aioresponses
from fastapi.testclient import TestClient

import app.deps as deps
import app.routers.routes as routes_mod
import app.services.ntcapi_client as ntc_mod
import app.services.soap_router as soap_router_mod
from app.config import settings
from app.main import app
from app.models.route import Announcement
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
    routes_mod._global_anns_fail_gen = 0
    routes_mod._global_anns_last_neg_gen = 0
    routes_mod._global_anns_inflight = None
    routes_mod._global_anns_bg_task = None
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
                assert info["storage"] == "uninitialized"
                assert info["is_fallback"] is False
                assert isinstance(info["count"], int)
                assert info["count"] == 0
                assert "configured_path" not in info
                assert "active_path" not in info
            assert vehicle_cache._initialized is False
            assert stop_cache._initialized is False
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
                mock_tc.get_traffic_segments = AsyncMock(side_effect=IettApiError("upstream down"))

                ri_stale = await ac.get("/v1/traffic/index")
                rs_stale = await ac.get("/v1/traffic/segments")
                await asyncio.sleep(0.05)
                await cancel_background_tasks()

                assert ri_stale.status_code == 200 and ri_stale.json()["percent"] == 42
                assert rs_stale.status_code == 200 and len(rs_stale.json()) == 1

                # 3) Once past stale_exp (even while still unswept in _store), upstream failure returns 502
                expired_at = time.monotonic() - 5.0
                for key in ("traffic:index", "traffic:segments"):
                    val, _, _, created_at = _store[key]
                    _store[key] = (val, expired_at - 30.0, expired_at, created_at)

                ri_exp = await ac.get("/v1/traffic/index")
                rs_exp = await ac.get("/v1/traffic/segments")
                assert ri_exp.status_code == 502
                assert rs_exp.status_code == 502
                assert "traffic:index" not in _store
                assert "traffic:segments" not in _store

    async def test_malformed_soap_announcements_raises_502_not_cached_empty(
        self, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.services.iett_client import IettClient

        ann_url = f"{settings.iett_soap_base}/UlasimDinamikVeri/Duyurular.asmx"
        for bad_body in (
            "<not-valid-xml",
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body/></soap:Envelope>',
            '<Envelope><Body><GetDuyurular_jsonResponse xmlns="http://tempuri.org/"><GetDuyurular_jsonResult>{bad json</GetDuyurular_jsonResult></GetDuyurular_jsonResponse></Body></Envelope>',
            '<Envelope><Body><GetDuyurular_jsonResponse xmlns="http://tempuri.org/"><GetDuyurular_jsonResult>{"not":"a-list"}</GetDuyurular_jsonResult></GetDuyurular_jsonResponse></Body></Envelope>',
            '<Envelope><Body><GetDuyurular_jsonResponse xmlns="http://tempuri.org/"><GetDuyurular_jsonResult>[1]</GetDuyurular_jsonResult></GetDuyurular_jsonResponse></Body></Envelope>',
        ):
            with aioresponses() as m:
                m.post(ann_url, body=bad_body)
                with pytest.raises(IettApiError, match="Malformed"):
                    await IettClient(session).get_announcements()

        # Legitimate empty list still succeeds cleanly
        valid_empty = (
            '<Envelope><Body><GetDuyurular_jsonResponse xmlns="http://tempuri.org/">'
            "<GetDuyurular_jsonResult>[]</GetDuyurular_jsonResult>"
            "</GetDuyurular_jsonResponse></Body></Envelope>"
        )
        with aioresponses() as m:
            m.post(ann_url, body=valid_empty)
            assert await IettClient(session).get_announcements() == []

        # Batch preserves negative caching while route detail returns 502 uncached
        async def mock_get_route_stops(*args, **kwargs):
            return []

        monkeypatch.setattr("app.routers.routes.get_route_stops", mock_get_route_stops)
        transport = httpx.ASGITransport(app=app)
        with (
            patch("app.routers.routes.get_session", return_value=session),
            aioresponses() as m,
        ):
            m.post(ann_url, body="<broken-xml")
            m.post(ann_url, body="<broken-xml")
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                r_route = await ac.get("/v1/routes/500T/announcements")
                assert r_route.status_code == 502
                assert "routes:announcements:500T" not in _store
                assert "routes:announcements:global" not in _store

                r_batch = await ac.get("/v1/routes/announcements/batch?routes=500T")
                assert r_batch.status_code == 200
                assert r_batch.json() == []
                assert "routes:announcements:global" in _store

                # Second batch hits negative cache with 0 additional SOAP requests
                r_batch2 = await ac.get("/v1/routes/announcements/batch?routes=500T")
                assert r_batch2.status_code == 200
                assert r_batch2.json() == []
                assert len(m.requests[("POST", aiohttp.client.URL(ann_url))]) == 2

    async def test_nested_expired_routes_and_stale_global_do_not_poison_announcement_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.models.route import Announcement

        # Case A: Expired unswept empty stops:routes entry must not produce cached 200 []
        past = time.monotonic() - 10.0
        _store["stops:routes:225652"] = ([], past - 60.0, past, time.time() - 70.0)
        mock_stop_client = MagicMock()
        mock_stop_client.get_routes_at_stop = AsyncMock(side_effect=IettApiError("routes down"))

        async def mock_empty_mobiett(self, dcode: str):
            return []

        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_empty_mobiett,
        )
        transport = httpx.ASGITransport(app=app)
        with patch("app.routers.stops.IettClient", return_value=mock_stop_client):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                r_stop = await ac.get("/v1/stops/225652/announcements")
                assert r_stop.status_code == 502
                assert "stops:announcements:225652" not in _store

        # Case B: Stale empty global entry must NOT create a fresh 5-min route cache
        _store.clear()
        now = time.monotonic()
        _store["routes:announcements:global"] = ([], now - 5.0, now + 5.0, time.time() - 305.0)
        fresh_ann = Announcement(
            route_code="500T",
            route_name="TUZLA",
            type="Güzergah",
            updated_at="12:00",
            message="Yeni duyuru geldi",
        )
        mock_global_client = MagicMock()
        mock_global_client.get_announcements = AsyncMock(return_value=[fresh_ann])

        async def mock_route_stops(*args, **kwargs):
            return []

        monkeypatch.setattr("app.routers.routes.get_route_stops", mock_route_stops)
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=mock_global_client),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                r1 = await ac.get("/v1/routes/500T/announcements")
                assert r1.status_code == 200
                assert r1.json() == []
                assert "routes:announcements:500T" not in _store
                await asyncio.sleep(0.05)
                await cancel_background_tasks()

                r2 = await ac.get("/v1/routes/500T/announcements")
                assert r2.status_code == 200
                assert len(r2.json()) == 1
                assert r2.json()[0]["message"] == "Yeni duyuru geldi"

    def test_route_announcements_preserves_usable_notice_on_mixed_soap_and_mobiett_failure(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def mock_fetch_filtered(*args, **kwargs):
            raise IettApiError("SOAP down")

        async def mock_get_route_stops(*args, **kwargs):
            return [
                {"stop_code": "100001", "direction": "G"},
                {"stop_code": "100002", "direction": "G"},
                {"stop_code": "100003", "direction": "G"},
            ]

        async def mock_mixed_mobiett(self, dcode: str):
            if dcode == "100002":
                return [{"HAT": "500T", "BILGI": "Köprüde çalışma var"}]
            raise RuntimeError("Mobiett stop timeout")

        monkeypatch.setattr("app.routers.routes.fetch_filtered_announcements", mock_fetch_filtered)
        monkeypatch.setattr("app.routers.routes.get_route_stops", mock_get_route_stops)
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_mixed_mobiett,
        )

        r = client.get("/v1/routes/500T/announcements")
        assert r.status_code == 200
        assert r.headers.get("X-IETT-Announcements-Degraded") == "partial"
        assert len(r.json()) == 1
        assert r.json()[0]["message"] == "Köprüde çalışma var"
        assert "routes:announcements:500T" not in _store

    async def test_traffic_rechecks_cooldown_after_sleep_and_honors_connect_429(
        self, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        p1 = "http://10.147.20.49:8888"
        p2 = "http://10.147.20.50:8888"
        monkeypatch.setattr(settings, "soap_proxy_urls", f"{p1},{p2}")
        monkeypatch.setattr(settings, "soap_proxy_min_interval", 0.05)

        # 1) Pre-warm p1 so acquire_proxy asks to wait; mark p1 degraded during sleep
        ep1 = soap_router_mod.soap_router.get_endpoint(p1)
        ep1.last_call = time.monotonic()
        ep2 = soap_router_mod.soap_router.get_endpoint(p2)
        ep2.last_call = time.monotonic() + 10.0  # ensure p1 is picked first with small wait

        orig_sleep = asyncio.sleep

        async def sleep_and_degrade(sec: float) -> None:
            ep1.mark_failure()
            ep2.last_call = 0.0
            await orig_sleep(0)

        monkeypatch.setattr("app.services.traffic.asyncio.sleep", sleep_and_degrade)
        tc = TrafficClient(session)
        url = f"{settings.trafik_base}/TrafficIndex_Sc1_Cont"
        with aioresponses() as m:
            m.get(url, status=403)
            m.get(url, payload=71)
            res = await tc.get_traffic_index()
            assert res.percent == 71
            # p1 must still be degraded (never dispatched or cleared via mark_success)
            assert ep1.is_available() is False
            calls = m.requests[("GET", aiohttp.client.URL(url))]
            assert len(calls) == 2
            assert calls[1].kwargs.get("proxy") == p2

        # 2) CONNECT-level HTTP 429 honors Retry-After without cascading to second proxy
        reset_traffic_throttle()
        soap_router_mod.soap_router = SoapRouteManager()
        monkeypatch.setattr(settings, "soap_proxy_min_interval", 0.0)
        monkeypatch.setattr("app.services.traffic.asyncio.sleep", orig_sleep)

        req_info = aiohttp.RequestInfo(
            url=aiohttp.client.URL(url),
            method="GET",
            headers={},  # type: ignore[arg-type]
            real_url=aiohttp.client.URL(url),
        )
        connect_429 = aiohttp.ClientHttpProxyError(
            request_info=req_info,
            history=(),
            status=429,
            message="Too Many Requests",
            headers={"Retry-After": "120"},  # type: ignore[arg-type]
        )
        with aioresponses() as m:
            m.get(url, status=403)
            m.get(url, exception=connect_429)
            with pytest.raises(IettApiError, match="rate limit"):
                await tc.get_traffic_index()
            # Backoff active: next call makes 0 HTTP requests
            with pytest.raises(IettApiError, match="rate limit"):
                await tc.get_traffic_index()
            calls = m.requests[("GET", aiohttp.client.URL(url))]
            assert len(calls) == 2

    async def test_concurrent_strict_and_nonstrict_expired_routes_apply_independent_policies(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_failing_routes(dcode: str):
            started.set()
            await release.wait()
            raise IettApiError("routes upstream down")

        past = time.monotonic() - 10.0
        _store["stops:routes:225652"] = ([], past - 60.0, past, time.time() - 70.0)

        mock_client = MagicMock()
        mock_client.get_routes_at_stop = AsyncMock(side_effect=slow_failing_routes)

        async def mock_empty_mobiett(self, dcode: str):
            return []

        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_empty_mobiett,
        )
        transport = httpx.ASGITransport(app=app)
        with patch("app.routers.stops.IettClient", return_value=mock_client):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                t_routes = asyncio.create_task(ac.get("/v1/stops/225652/routes"))
                await started.wait()
                t_anns = asyncio.create_task(ac.get("/v1/stops/225652/announcements"))
                await asyncio.sleep(0.05)
                release.set()
                r_routes, r_anns = await asyncio.gather(t_routes, t_anns)

        assert r_routes.status_code == 200
        assert r_routes.json() == []
        assert r_anns.status_code == 502
        assert "stops:announcements:225652" not in _store
        assert mock_client.get_routes_at_stop.await_count == 1

    async def test_traffic_total_timeout_and_proxy_max_wait_budget(
        self, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import app.services.traffic as traffic_mod

        p1 = "http://10.147.20.49:8888"
        monkeypatch.setattr(settings, "soap_proxy_min_interval", 5.0)
        ep = soap_router_mod.soap_router.get_endpoint(p1)
        ep.last_call = time.monotonic()
        with pytest.raises(IettApiError, match="exceeds caller budget"):
            await soap_router_mod.soap_router.acquire_proxy([p1], set(), max_wait=0.5)
        assert len(ep.history) == 0

        monkeypatch.setattr(traffic_mod, "_TRAFFIC_TOTAL_TIMEOUT_SEC", 0.05)
        tc = TrafficClient(session)

        async def hang_inner(path: str):
            await asyncio.sleep(5.0)
            return 0

        monkeypatch.setattr(tc, "_get_json_inner", hang_inner)
        with pytest.raises(IettApiError, match="timed out"):
            await tc.get_traffic_index()


class TestAstraRound3Hardening:
    def test_malformed_announcement_records_do_not_cache_empty(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.services.iett_parser import SoapPayloadError, parse_announcements_xml

        corrupt_xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
            '<soap:Body><GetDuyurular_jsonResponse xmlns="http://tempuri.org/">'
            '<GetDuyurular_jsonResult>[{"HATKODU":"500T","MESAJ":null}]</GetDuyurular_jsonResult>'
            "</GetDuyurular_jsonResponse></soap:Body></soap:Envelope>"
        )
        with pytest.raises(SoapPayloadError):
            parse_announcements_xml(corrupt_xml, strict=True)

        async def mock_soap_post(*args, **kwargs):
            return corrupt_xml

        async def mock_get_routes(*args, **kwargs):
            return ["500T"]

        async def mock_mobiett_post_error(self, service: str, params: dict):
            return {"error": "unavailable"}

        monkeypatch.setattr("app.services.iett_client.IettClient._soap_post", mock_soap_post)
        monkeypatch.setattr("app.routers.stops.get_routes_at_stop", mock_get_routes)
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient._post_service",
            mock_mobiett_post_error,
        )
        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())

        r = client.get("/v1/stops/225652/announcements")
        assert r.status_code == 502
        assert "stops:announcements:225652" not in _store
        assert "routes:announcements:global" not in _store

        # Malformed Mobiett entry (non-string BILGI) must fail cleanly (502, never 500)
        # while null GUNCELLEME_SAATI on an otherwise valid entry is normalized safely to "".
        valid_soap_xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
            '<soap:Body><GetDuyurular_jsonResponse xmlns="http://tempuri.org/">'
            "<GetDuyurular_jsonResult>[]</GetDuyurular_jsonResult>"
            "</GetDuyurular_jsonResponse></soap:Body></soap:Envelope>"
        )

        async def mock_valid_empty_soap(*args, **kwargs):
            return valid_soap_xml

        async def mock_route_stops(*args, **kwargs):
            return [
                {"direction": "G", "stop_code": "1001"},
                {"direction": "G", "stop_code": "1002"},
            ]

        async def mock_null_ts_mobiett(self, dcode: str):
            return [{"HAT": "500T", "BILGI": "Yol çalışması", "GUNCELLEME_SAATI": None}]

        monkeypatch.setattr("app.services.iett_client.IettClient._soap_post", mock_valid_empty_soap)
        monkeypatch.setattr("app.routers.routes.get_route_stops", mock_route_stops)
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_null_ts_mobiett,
        )
        r_ok = client.get("/v1/routes/500T/announcements")
        assert r_ok.status_code == 200
        assert r_ok.json()[0]["updated_at"] == ""

        _store.clear()

        async def mock_bad_entry_mobiett(self, dcode: str):
            return [{"HAT": "500T", "BILGI": 12345}]

        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_bad_entry_mobiett,
        )
        r_bad = client.get("/v1/routes/500T/announcements")
        assert r_bad.status_code == 502
        assert "routes:announcements:500T" not in _store

    def test_strict_follower_typeerror_cannot_retry_with_expired_fallback(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        past = time.monotonic() - 10.0
        _store["routes:stops:500T"] = (
            [{"direction": "G", "stop_code": "1001"}, {"direction": "G", "stop_code": "1002"}],
            past - 60.0,
            past,
            time.time() - 70.0,
        )

        seen_strict_flags: list[bool] = []

        async def failing_route_stops(hat_kodu: str, *, strict_expiry: bool = False):
            seen_strict_flags.append(strict_expiry)
            raise TypeError("'<' not supported between instances of 'str' and 'int'")

        async def mock_empty_global(*args, **kwargs):
            return []

        monkeypatch.setattr("app.routers.routes.get_route_stops", failing_route_stops)
        monkeypatch.setattr("app.routers.routes.fetch_filtered_announcements", mock_empty_global)

        r = client.get("/v1/routes/500T/announcements")
        assert r.status_code == 502
        assert seen_strict_flags == [True]
        assert "routes:announcements:500T" not in _store

    async def test_cancel_before_refresh_start_releases_inflight_key(self) -> None:
        import app.services.cache as cache_mod

        # 1. Ordinary cache_get_or_fetch stale background task cancelled before execution
        now = time.monotonic()
        _store["cancel:ordinary"] = ("stale-val", now - 5.0, now + 60.0, time.time() - 10.0)
        calls = 0

        async def fetcher() -> str:
            nonlocal calls
            calls += 1
            return f"fresh-{calls}"

        val = await cache_mod.cache_get_or_fetch("cancel:ordinary", 60, fetcher, stale_ttl=60)
        assert val == "stale-val"
        assert "cancel:ordinary" in cache_mod._inflight
        # Cancel all background tasks immediately before yielding so coroutine body never runs
        await cache_mod.cancel_background_tasks()
        assert "cancel:ordinary" not in cache_mod._inflight

        # Expire entry and ensure subsequent read completes without hanging
        past = time.monotonic() - 1.0
        _store["cancel:ordinary"] = ("stale-val", past - 5.0, past, time.time() - 10.0)
        fresh = await asyncio.wait_for(
            cache_mod.cache_get_or_fetch("cancel:ordinary", 60, fetcher, stale_ttl=60),
            timeout=1.0,
        )
        assert fresh == "fresh-1"

        # 2. Strict cache_get_or_fetch_strict stale background task cancelled before execution
        now = time.monotonic()
        _store["cancel:strict"] = ("stale-strict", now - 5.0, now + 60.0, time.time() - 10.0)
        strict_calls = 0

        async def strict_fetcher() -> tuple[str, bool]:
            nonlocal strict_calls
            strict_calls += 1
            return (f"strict-{strict_calls}", False)

        sval, degraded = await cache_mod.cache_get_or_fetch_strict(
            "cancel:strict", 60, strict_fetcher, stale_ttl=60
        )
        assert (sval, degraded) == ("stale-strict", False)
        assert "cancel:strict" in cache_mod._strict_inflight
        await cache_mod.cancel_background_tasks()
        assert "cancel:strict" not in cache_mod._strict_inflight

        past = time.monotonic() - 1.0
        _store["cancel:strict"] = ("stale-strict", past - 5.0, past, time.time() - 10.0)
        sfresh, sdeg = await asyncio.wait_for(
            cache_mod.cache_get_or_fetch_strict("cancel:strict", 60, strict_fetcher, stale_ttl=60),
            timeout=1.0,
        )
        assert (sfresh, sdeg) == ("strict-1", False)

    async def test_cancelled_follower_does_not_restart_cancelled_leader(self) -> None:
        import app.services.cache as cache_mod

        started = asyncio.Event()
        gate = asyncio.Event()
        ordinary_calls = 0

        async def slow_fetcher() -> str:
            nonlocal ordinary_calls
            ordinary_calls += 1
            started.set()
            await gate.wait()
            return "val"

        leader = asyncio.create_task(
            cache_mod.cache_get_or_fetch("both:cancel", 60, slow_fetcher, stale_ttl=60)
        )
        await started.wait()
        follower = asyncio.create_task(
            cache_mod.cache_get_or_fetch("both:cancel", 60, slow_fetcher, stale_ttl=60)
        )
        await asyncio.sleep(0)

        leader.cancel()
        follower.cancel()
        res = await asyncio.gather(leader, follower, return_exceptions=True)
        assert isinstance(res[0], asyncio.CancelledError)
        assert isinstance(res[1], asyncio.CancelledError)
        assert ordinary_calls == 1
        assert "both:cancel" not in _store

        # Same check for strict coalescer
        strict_started = asyncio.Event()
        strict_calls = 0

        async def slow_strict_fetcher() -> tuple[str, bool]:
            nonlocal strict_calls
            strict_calls += 1
            strict_started.set()
            await gate.wait()
            return ("val", False)

        s_leader = asyncio.create_task(
            cache_mod.cache_get_or_fetch_strict(
                "both:strict", 60, slow_strict_fetcher, stale_ttl=60
            )
        )
        await strict_started.wait()
        s_follower = asyncio.create_task(
            cache_mod.cache_get_or_fetch_strict(
                "both:strict", 60, slow_strict_fetcher, stale_ttl=60
            )
        )
        await asyncio.sleep(0)

        s_leader.cancel()
        s_follower.cancel()
        s_res = await asyncio.gather(s_leader, s_follower, return_exceptions=True)
        assert isinstance(s_res[0], asyncio.CancelledError)
        assert isinstance(s_res[1], asyncio.CancelledError)
        assert strict_calls == 1
        assert "both:strict" not in _store

    async def test_segment_error_envelope_preserves_stale_snapshot(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = time.monotonic()
        stale_segments = [
            {
                "segment_id": 1001,
                "speed_kmh": 55,
                "congestion": 2,
                "timestamp": "2026-12-20T00:00:00",
            }
        ]
        _store["traffic:segments"] = (stale_segments, now - 5.0, now + 300.0, time.time() - 60.0)

        async def mock_err_get_json(self, path: str):
            return {"error": "unavailable"}

        monkeypatch.setattr(TrafficClient, "_get_json", mock_err_get_json)
        monkeypatch.setattr("app.routers.traffic.get_session", lambda: MagicMock())

        r1 = client.get("/v1/traffic/segments")
        assert r1.status_code == 200
        assert r1.json() == stale_segments
        # Wait briefly for background refresh task to finish and fail cleanly
        await asyncio.sleep(0.05)
        # Stale snapshot must NOT have been overwritten with []
        assert _store["traffic:segments"][0] == stale_segments

    async def test_soap_rechecks_cooldown_and_honors_connect_retry_after(
        self, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        p1 = "http://user:secretpass@10.147.20.49:8888"
        p2 = "http://10.147.20.50:8888"
        monkeypatch.setattr(settings, "soap_proxy_urls", f"{p1},{p2}")
        monkeypatch.setattr(settings, "soap_proxy_min_interval", 0.05)

        router = soap_router_mod.SoapRouteManager()
        router._direct_healthy = False
        router._last_direct_failure = time.monotonic()

        ep1 = router.get_endpoint(p1)
        ep1.last_call = time.monotonic()  # forces small spacing sleep on ep1
        ep2 = router.get_endpoint(p2)
        ep2.mark_failure()  # only p1 is initially selectable

        post_calls: list[str | None] = []

        async def fake_sleep(sec: float) -> None:
            # While caller sleeps for ep1, another request marks ep1 degraded and ep2 recovers
            ep1.mark_failure()
            ep2.mark_success()

        class _FakeRespCM:
            async def __aenter__(self):
                resp = MagicMock()
                resp.status = 200
                resp.reason = "OK"
                resp.headers = {}
                resp.raise_for_status = MagicMock()
                resp.text = AsyncMock(return_value="<ok/>")
                return resp

            async def __aexit__(self, *a):
                return False

        def fake_post(url, *, data=None, headers=None, timeout=None, proxy=None):
            post_calls.append(proxy)
            return _FakeRespCM()

        monkeypatch.setattr(soap_router_mod.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(session, "post", fake_post)

        result = await router.post(
            session,
            "https://api.ibb.gov.tr/test",
            b"<req/>",
            {},
            aiohttp.ClientTimeout(total=5.0),
        )
        assert result == "<ok/>"
        # p1 MUST have been skipped after entering cooldown during sleep; p2 used instead
        assert post_calls == [p2]
        assert ep1.is_healthy is False

        # CONNECT HTTP 429 must honor Retry-After immediately without rotating to second proxy
        router2 = soap_router_mod.SoapRouteManager()
        router2._direct_healthy = False
        router2._last_direct_failure = time.monotonic()
        connect_calls: list[str | None] = []

        def fake_post_connect_429(url, *, data=None, headers=None, timeout=None, proxy=None):
            from multidict import CIMultiDict, CIMultiDictProxy

            connect_calls.append(proxy)
            raise aiohttp.ClientHttpProxyError(
                request_info=MagicMock(),
                history=(),
                status=429,
                message="Too Many Requests",
                headers=CIMultiDictProxy(CIMultiDict({"Retry-After": "90"})),
            )

        monkeypatch.setattr(session, "post", fake_post_connect_429)
        with pytest.raises(soap_router_mod._UpstreamThrottled):
            await router2.post(
                session,
                "https://api.ibb.gov.tr/test",
                b"<req/>",
                {},
                aiohttp.ClientTimeout(total=5.0),
            )
        assert len(connect_calls) == 1
        assert router2._throttled_until > time.monotonic() + 60.0

        # Credential redaction helper strips embedded userinfo
        assert "secretpass" not in soap_router_mod._redact_proxy_url(p1)
        assert "***@10.147.20.49:8888" in soap_router_mod._redact_proxy_url(p1)

    async def test_malformed_fleet_records_do_not_replace_valid_snapshot(self) -> None:
        from app.services.fleet_poller import refresh_fleet_once
        from app.services.iett_parser import parse_all_fleet_xml

        corrupt_fleet_xml = (
            "<soap:Envelope xmlns:soap='http://schemas.xmlsoap.org/soap/envelope/'>"
            "<soap:Body><GetFiloAracKonum_jsonResponse xmlns='http://tempuri.org/'>"
            '<GetFiloAracKonum_jsonResult>[{"error":"unavailable"},{"KapiNo":"","Enlem":0,"Boylam":0}]</GetFiloAracKonum_jsonResult>'
            "</GetFiloAracKonum_jsonResponse></soap:Body></soap:Envelope>"
        )
        assert parse_all_fleet_xml(corrupt_fleet_xml) == []

        with (
            patch("app.deps.get_session", return_value=MagicMock()),
            patch(
                "app.services.iett_client.IettClient._soap_post",
                AsyncMock(return_value=corrupt_fleet_xml),
            ),
            patch("app.deps.update_fleet") as mock_update,
        ):
            await refresh_fleet_once()
        mock_update.assert_not_called()

    def test_cold_health_diagnostics_are_strictly_read_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        nested_v = tmp_path / "never_created_v" / "vehicles.db"
        nested_s = tmp_path / "never_created_s" / "stops.db"
        vehicle_cache.close_connection()
        stop_cache.close_connection()
        monkeypatch.setattr(settings, "vehicle_cache_path", str(nested_v))
        monkeypatch.setattr(settings, "stop_cache_path", str(nested_s))
        try:
            v_info = vehicle_cache.get_cache_info()
            s_info = stop_cache.get_cache_info()
            assert v_info == {
                "backend": "sqlite",
                "storage": "uninitialized",
                "is_fallback": False,
                "count": 0,
            }
            assert s_info == {
                "backend": "sqlite",
                "storage": "uninitialized",
                "is_fallback": False,
                "count": 0,
            }
            assert not nested_v.parent.exists()
            assert not nested_s.parent.exists()
            assert vehicle_cache._initialized is False
            assert stop_cache._initialized is False
            assert vehicle_cache._storage_kind == "uninitialized"
            assert stop_cache._storage_kind == "uninitialized"
        finally:
            vehicle_cache.close_connection()
            stop_cache.close_connection()


class TestAstraRound4Hardening:
    def test_mobiett_explicit_error_with_empty_duyuru_is_uncached(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        empty_soap_xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
            '<soap:Body><GetDuyurular_jsonResponse xmlns="http://tempuri.org/">'
            "<GetDuyurular_jsonResult>[]</GetDuyurular_jsonResult>"
            "</GetDuyurular_jsonResponse></soap:Body></soap:Envelope>"
        )

        async def mock_soap_post(*args, **kwargs):
            return empty_soap_xml

        async def mock_get_routes(*args, **kwargs):
            return ["500T"]

        monkeypatch.setattr("app.services.iett_client.IettClient._soap_post", mock_soap_post)
        monkeypatch.setattr("app.routers.stops.get_routes_at_stop", mock_get_routes)
        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())

        for payload in (
            {"error": "down", "225652": None},
            {"225652": {"error": "down", "duyuru": []}},
            {"225652": {"duyuru": [{"error": "down"}]}},
        ):
            _store.clear()

            async def mock_mobiett_post(self, service: str, params: dict, _p=payload):
                return _p

            monkeypatch.setattr(
                "app.services.mobiett_client.MobiettClient._post_service",
                mock_mobiett_post,
            )
            r = client.get("/v1/stops/225652/announcements")
            assert r.status_code == 502, (
                f"Expected 502 for payload {payload!r}, got {r.status_code}"
            )
            assert "stops:announcements:225652" not in _store

    def test_invalid_unicode_never_enters_announcement_cache(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        surrogate_soap_xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
            '<soap:Body><GetDuyurular_jsonResponse xmlns="http://tempuri.org/">'
            '<GetDuyurular_jsonResult>[{"HATKODU":"500T","MESAJ":"bad \\ud800 surrogate"}]</GetDuyurular_jsonResult>'
            "</GetDuyurular_jsonResponse></soap:Body></soap:Envelope>"
        )

        async def mock_soap_post(*args, **kwargs):
            return surrogate_soap_xml

        async def mock_get_routes(*args, **kwargs):
            return ["500T"]

        async def mock_empty_mobiett(self, dcode: str):
            return []

        monkeypatch.setattr("app.services.iett_client.IettClient._soap_post", mock_soap_post)
        monkeypatch.setattr("app.routers.stops.get_routes_at_stop", mock_get_routes)
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_empty_mobiett,
        )
        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())

        r_stop = client.get("/v1/stops/225652/announcements")
        assert r_stop.status_code == 502
        assert "stops:announcements:225652" not in _store
        assert "routes:announcements:global" not in _store

        # Batch returns degraded empty without 500 or caching invalid surrogate
        r_batch = client.get("/v1/routes/announcements/batch?routes=500T")
        assert r_batch.status_code == 200
        assert r_batch.json() == []

        # Mobiett lone surrogate must also return 502 cleanly (never 500) and stay uncached
        _store.clear()
        valid_soap_xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
            '<soap:Body><GetDuyurular_jsonResponse xmlns="http://tempuri.org/">'
            "<GetDuyurular_jsonResult>[]</GetDuyurular_jsonResult>"
            "</GetDuyurular_jsonResponse></soap:Body></soap:Envelope>"
        )

        async def mock_valid_soap(*args, **kwargs):
            return valid_soap_xml

        async def mock_surrogate_mobiett(self, dcode: str):
            return [{"HAT": "500T", "BILGI": "bad \ud800 surrogate"}]

        monkeypatch.setattr("app.services.iett_client.IettClient._soap_post", mock_valid_soap)
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_surrogate_mobiett,
        )
        r_stop2 = client.get("/v1/stops/225652/announcements")
        assert r_stop2.status_code == 502
        assert "stops:announcements:225652" not in _store

    async def test_malformed_fleet_identity_and_ybs_coordinates_preserve_snapshot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.services import ntcapi_client as ntc_mod
        from app.services.iett_parser import parse_all_fleet_xml

        corrupt_id_xml = (
            "<soap:Envelope xmlns:soap='http://schemas.xmlsoap.org/soap/envelope/'>"
            "<soap:Body><GetFiloAracKonum_jsonResponse xmlns='http://tempuri.org/'>"
            "<GetFiloAracKonum_jsonResult>["
            '{"KapiNo":true,"Enlem":41.05,"Boylam":29.01},'
            '{"KapiNo":{"bad":1},"Enlem":41.05,"Boylam":29.01},'
            '{"KapiNo":["A-1"],"Enlem":41.05,"Boylam":29.01}'
            "]</GetFiloAracKonum_jsonResult>"
            "</GetFiloAracKonum_jsonResponse></soap:Body></soap:Envelope>"
        )
        assert parse_all_fleet_xml(corrupt_id_xml) == []

        async def mock_ybs_call(session, alias, data):
            return [
                {
                    "K_ARAC_KAPINUMARASI": "C-466",
                    "ENLEM": 0,
                    "BOYLAM": 0,
                    "SISTEMSAATI": "10:00:00",
                },
                {
                    "K_ARAC_KAPINUMARASI": True,
                    "ENLEM": 41.05,
                    "BOYLAM": 29.01,
                    "SISTEMSAATI": "10:00:00",
                },
                {
                    "K_ARAC_KAPINUMARASI": "C-467",
                    "ENLEM": 41.05,
                    "BOYLAM": 29.01,
                    "SISTEMSAATI": "10:00:05",
                },
            ]

        monkeypatch.setattr(ntc_mod, "_call_service", mock_ybs_call)
        positions = await ntc_mod.get_route_buses_ybs(497, "14M", MagicMock())
        assert [p.kapino for p in positions] == ["C-467"]

    async def test_delayed_plate_lookup_cannot_overwrite_newer_fleet(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.deps import clear_fleet_store, get_fleet_snapshot, get_trail, update_fleet
        from app.models.bus import BusPosition

        clear_fleet_store()
        try:
            update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        latitude=41.00,
                        longitude=29.00,
                        last_seen="09:59:55",
                        route_code="14M",
                    )
                ],
                is_full_snapshot=True,
            )

            plate_lookup_started = asyncio.Event()
            release_plate_lookup = asyncio.Event()

            async def slow_plate_lookup(kapinos: list[str]) -> dict[str, str | None]:
                plate_lookup_started.set()
                await release_plate_lookup.wait()
                return {k: "34 HO 3200" for k in kapinos}

            async def mock_ybs(hat_id, hat_kodu, session):
                return [
                    BusPosition(
                        kapino="C-466",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="10:00:00",
                        route_code="14M",
                    )
                ]

            monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
            monkeypatch.setattr("app.deps.get_plates_by_kapinos_async", slow_plate_lookup)
            monkeypatch.setattr("app.routers.routes.ntcapi_client.get_route_buses_ybs", mock_ybs)
            monkeypatch.setattr(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                AsyncMock(return_value=[{"hat_id": 497}]),
            )

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                route_task = asyncio.create_task(ac.get("/v1/routes/14M/buses"))
                await plate_lookup_started.wait()

                update_fleet(
                    [
                        BusPosition(
                            kapino="C-466",
                            latitude=41.05,
                            longitude=29.05,
                            last_seen="10:00:04",
                            route_code="14M",
                        )
                    ],
                    is_full_snapshot=True,
                )

                release_plate_lookup.set()
                resp = await route_task
                assert resp.status_code == 200

            snap = {b["kapino"]: b for b in get_fleet_snapshot()}
            assert snap["C-466"]["latitude"] == 41.05
            assert snap["C-466"]["longitude"] == 29.05
            assert snap["C-466"]["last_seen"] == "10:00:04"
            assert snap["C-466"]["plate"] == "34 HO 3200"
            trail_ts = [pt["ts"] for pt in get_trail("C-466")]
            assert "10:00:04" not in trail_ts
        finally:
            clear_fleet_store()

    def test_derived_announcement_expiry_is_bounded_by_source(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = time.monotonic()
        global_fresh_exp = now + 1.5
        global_stale_exp = now + 31.5
        _store["routes:announcements:global"] = (
            [],
            global_fresh_exp,
            global_stale_exp,
            time.time(),
        )

        async def mock_route_stops(*args, **kwargs):
            return []

        monkeypatch.setattr("app.routers.routes.get_route_stops", mock_route_stops)
        r = client.get("/v1/routes/500T/announcements")
        assert r.status_code == 200
        assert r.json() == []
        assert "routes:announcements:500T" in _store
        _, derived_fresh_exp, derived_stale_exp, _ = _store["routes:announcements:500T"]
        assert derived_fresh_exp <= global_fresh_exp + 1e-6
        assert derived_stale_exp <= global_stale_exp + 1e-6

    async def test_proxy_late_success_and_cross_client_connect_backoff(
        self,
        session: aiohttp.ClientSession,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        p1 = "http://admin:supersecretpw@10.147.20.49:8888"
        router = soap_router_mod.SoapRouteManager()
        ep = router.get_endpoint(p1)

        dispatch_gen = ep.failure_gen
        ep.mark_failure()
        assert ep.is_healthy is False
        ep.mark_success(expected_gen=dispatch_gen)
        assert ep.is_healthy is False
        assert ep.is_available() is False

        router2 = soap_router_mod.SoapRouteManager()
        router2._direct_healthy = False
        router2._last_direct_failure = time.monotonic()
        monkeypatch.setattr(soap_router_mod, "soap_router", router2)
        monkeypatch.setattr(settings, "soap_proxy_urls", p1)
        monkeypatch.setattr(settings, "soap_proxy_min_interval", 0.0)

        def fail_connect_429(url, *, data=None, headers=None, timeout=None, proxy=None):
            from multidict import CIMultiDict, CIMultiDictProxy

            raise aiohttp.ClientHttpProxyError(
                request_info=MagicMock(),
                history=(),
                status=429,
                message="Too Many Requests",
                headers=CIMultiDictProxy(CIMultiDict({"Retry-After": "120"})),
            )

        monkeypatch.setattr(session, "post", fail_connect_429)
        with pytest.raises(soap_router_mod._UpstreamThrottled):
            await router2.post(
                session,
                "https://api.ibb.gov.tr/test",
                b"<req/>",
                {},
                aiohttp.ClientTimeout(total=5.0),
            )
        assert router2.get_endpoint(p1).is_available() is False

        with pytest.raises(IettApiError, match="No healthy SOAP proxy available"):
            await router2.acquire_proxy([p1], set(), max_wait=1.0)

        router3 = soap_router_mod.SoapRouteManager()
        router3._direct_healthy = False
        router3._last_direct_failure = time.monotonic()

        def fail_invalid_url(url, *, data=None, headers=None, timeout=None, proxy=None):
            raise aiohttp.InvalidURL(p1)

        monkeypatch.setattr(session, "post", fail_invalid_url)
        with caplog.at_level("WARNING"):
            with pytest.raises(IettApiError) as exc_info:
                await router3.post(
                    session,
                    "https://api.ibb.gov.tr/test",
                    b"<req/>",
                    {},
                    aiohttp.ClientTimeout(total=5.0),
                )
        assert "supersecretpw" not in str(exc_info.value)
        assert "supersecretpw" not in caplog.text

    def test_malformed_routes_html_and_invalid_traffic_bounds_preserve_integrity(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.services.iett_parser import SoapPayloadError, parse_routes_from_html

        with pytest.raises(SoapPayloadError):
            parse_routes_from_html(
                "<html><body><h1>503 Service Unavailable</h1></body></html>", strict=True
            )
        assert parse_routes_from_html('<div class="line-list"></div>', strict=True) == set()

        parsed = TrafficClient._parse_segments(
            [
                {"S": "1001", "V": "-10", "C": "3", "D": "ts"},
                {"S": "1002", "V": "40", "C": "99", "D": "ts"},
                {"S": "0", "V": "40", "C": "3", "D": "ts"},
                {"S": "1003", "V": "45", "C": "3", "D": "ts"},
            ]
        )
        assert [seg.segment_id for seg in parsed] == [1003]

    def test_cold_health_checkpointed_wal_database_is_strictly_read_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_file = tmp_path / "vehicles_ro.db"
        vehicle_cache.close_connection()
        monkeypatch.setattr(settings, "vehicle_cache_path", str(db_file))
        try:
            vehicle_cache.upsert_vehicle("C-900", "34 RO 900")
            conn = vehicle_cache.get_db_connection()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            vehicle_cache.close_connection()

            wal_file = Path(f"{db_file}-wal")
            shm_file = Path(f"{db_file}-shm")
            if wal_file.exists():
                wal_file.unlink()
            if shm_file.exists():
                shm_file.unlink()

            info = vehicle_cache.get_cache_info()
            assert info == {
                "backend": "sqlite",
                "storage": "configured",
                "is_fallback": False,
                "count": 1,
            }
            assert not wal_file.exists()
            assert not shm_file.exists()
            assert vehicle_cache._initialized is False
        finally:
            vehicle_cache.close_connection()


class TestAstraRound5Hardening:
    """Regression coverage for Astra xhigh Round 5 findings."""

    @pytest.fixture(autouse=True)
    def _clean_state(self) -> Iterator[None]:
        _store.clear()
        deps.clear_fleet_store()
        routes_mod._global_anns_negative_entry = None
        routes_mod._global_anns_inflight = None
        routes_mod._global_anns_fail_gen = 0
        routes_mod._global_anns_last_neg_gen = 0
        yield
        _store.clear()
        deps.clear_fleet_store()
        routes_mod._global_anns_negative_entry = None
        routes_mod._global_anns_inflight = None

    def test_mobiett_error_variants_and_empty_stop_list(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        empty_soap_xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
            '<soap:Body><GetDuyurular_jsonResponse xmlns="http://tempuri.org/">'
            "<GetDuyurular_jsonResult>[]</GetDuyurular_jsonResult>"
            "</GetDuyurular_jsonResponse></soap:Body></soap:Envelope>"
        )

        async def mock_soap_post(*args, **kwargs):
            return empty_soap_xml

        async def mock_get_routes(*args, **kwargs):
            return ["500T"]

        monkeypatch.setattr("app.services.iett_client.IettClient._soap_post", mock_soap_post)
        monkeypatch.setattr("app.routers.stops.get_routes_at_stop", mock_get_routes)
        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())

        error_payloads = [
            {"status": "error", "225652": None},
            {"225652": {"errorCode": 503, "duyuru": []}},
            {"225652": {"duyuru": [{"fault": "failed"}]}},
            {"225652": {"duyuru": [{"unrecognized": "value"}]}},
        ]
        for payload in error_payloads:
            _store.clear()

            async def mock_mobiett_err(self, alias: str, data=None, _p=payload):
                return _p

            monkeypatch.setattr(
                "app.services.mobiett_client.MobiettClient._post_service",
                mock_mobiett_err,
            )
            r = client.get("/v1/stops/225652/announcements")
            assert r.status_code == 502, f"Expected 502 for {payload!r}, got {r.status_code}"
            assert "stops:announcements:225652" not in _store

        # Legitimate empty-list stop entry {"225652": []} must return 200 []
        _store.clear()

        async def mock_mobiett_empty_list(self, alias: str, data=None):
            return {"225652": []}

        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient._post_service",
            mock_mobiett_empty_list,
        )
        r_ok = client.get("/v1/stops/225652/announcements")
        assert r_ok.status_code == 200
        assert r_ok.json() == []

    async def test_batch_leader_route_follower_inherits_global_deadlines(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import random

        import httpx

        from app.main import app as fastapi_app

        fake_now = [1000.0]
        monkeypatch.setattr("app.services.cache._monotonic", lambda: fake_now[0])
        monkeypatch.setattr("app.routers.routes._monotonic", lambda: fake_now[0])
        # Deterministic jitter: 0.85 for global (255s/306s), 1.15 for route (would be 345s/414s unclamped)
        jitter_vals = iter([0.85, 1.15, 1.0, 1.0])
        monkeypatch.setattr(random, "uniform", lambda a, b: next(jitter_vals, 1.0))

        soap_entered = asyncio.Event()
        soap_release = asyncio.Event()
        soap_calls = 0

        async def mock_get_announcements(self, hat_kodu=None):
            nonlocal soap_calls
            soap_calls += 1
            if soap_calls == 1:
                soap_entered.set()
                await soap_release.wait()
            return [
                Announcement(
                    route_code="500T",
                    route_name="TUZLA",
                    type="Duyuru",
                    updated_at="10:00",
                    message=f"Notice #{soap_calls}",
                )
            ]

        async def mock_get_route_stops(hat_kodu: str, *, strict_expiry: bool = False):
            return []

        monkeypatch.setattr(
            "app.services.iett_client.IettClient.get_announcements", mock_get_announcements
        )
        monkeypatch.setattr("app.routers.routes.get_route_stops", mock_get_route_stops)
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())

        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            batch_task = asyncio.create_task(ac.get("/v1/routes/announcements/batch?routes=500T"))
            await asyncio.wait_for(soap_entered.wait(), timeout=2.0)

            route_task = asyncio.create_task(ac.get("/v1/routes/500T/announcements"))
            await asyncio.sleep(0.02)
            soap_release.set()

            r_batch, r_route = await asyncio.gather(batch_task, route_task)
            assert r_batch.status_code == 200
            assert r_route.status_code == 200
            assert soap_calls == 1

            global_entry = _store["routes:announcements:global"]
            route_entry = _store["routes:announcements:500T"]
            # Route follower must inherit global's tighter fresh & stale deadlines (<= 255s / 306s)
            assert route_entry[1] <= global_entry[1]
            assert route_entry[2] <= global_entry[2]

            # Advance past global's hard expiry (+320s > 306s): route MUST NOT serve expired cache
            fake_now[0] = 1320.0
            r_route2 = await ac.get("/v1/routes/500T/announcements")
            assert r_route2.status_code == 200
            assert soap_calls == 2
            assert r_route2.json()[0]["message"] == "Notice #2"

    async def test_expired_follower_rejects_stale_background_result(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.services import cache as cache_mod

        fake_now = [100.0]
        monkeypatch.setattr(cache_mod, "_monotonic", lambda: fake_now[0])

        # Seed a stale strict entry (fresh_exp=110, stale_exp=160)
        _store["strict:bgtest"] = (["old"], 110.0, 160.0, 100.0)

        bg_started = asyncio.Event()
        bg_release = asyncio.Event()
        calls = 0

        async def fetcher() -> tuple[list[str], bool]:
            nonlocal calls
            calls += 1
            if calls == 1:
                # Simulates bg refresh reading a stale dependency that hard-expires at 160.0
                cache_mod.record_dep_deadline(110.0, 160.0)
                bg_started.set()
                await bg_release.wait()
                raise cache_mod.SkipCache(["stale-derived"])
            raise RuntimeError("upstream down")

        # At t=120 (stale window), caller A receives stale and spawns _bg_refresh
        fake_now[0] = 120.0
        val_a, deg_a = await cache_mod.cache_get_or_fetch_strict(
            "strict:bgtest", 300, fetcher, stale_ttl=60
        )
        assert val_a == ["old"] and deg_a is False
        await asyncio.wait_for(bg_started.wait(), timeout=2.0)

        # Advance past hard expiry (t=170 > 160.0); caller B joins _strict_inflight
        fake_now[0] = 170.0
        caller_b = asyncio.create_task(
            cache_mod.cache_get_or_fetch_strict("strict:bgtest", 300, fetcher, stale_ttl=60)
        )
        await asyncio.sleep(0.02)
        bg_release.set()

        # Caller B MUST reject the expired bg SkipCache and attempt a fresh fetch (raising RuntimeError)
        with pytest.raises(RuntimeError, match="upstream down"):
            await caller_b
        assert calls == 2

    async def test_delayed_enrichment_preserves_sqlite_and_snapshot_removals(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.models.bus import BusPosition

        db_file = tmp_path / "fleet_race.db"
        vehicle_cache.close_connection()
        monkeypatch.setattr(settings, "vehicle_cache_path", str(db_file))
        try:
            # 1. Start enrichment for C-466 with an old plate before newer full snapshot
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 OLD 01",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="10:00:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )
            gen_before = deps.get_fleet_generation()

            # Newer full snapshot updates C-466 to a newer position & plate
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 NEW 02",
                        latitude=41.05,
                        longitude=29.05,
                        last_seen="10:00:05",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )
            await deps.flush_plate_writes(timeout=3.0)

            # Delayed enrichment finishes with the stale observation & old plate
            stale_buses = [
                BusPosition(
                    kapino="C-466",
                    plate="34 OLD 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ]
            deps.update_fleet(stale_buses, is_full_snapshot=False, expected_gen=gen_before)
            reconciled = deps.reconcile_partial_fleet_buses(stale_buses, gen_before)
            await deps.flush_plate_writes(timeout=3.0)

            assert deps._fleet["C-466"]["plate"] == "34 NEW 02"
            assert deps._known_plate_mappings["C466"] == "34 NEW 02"
            veh = vehicle_cache.get_vehicle("C-466")
            assert veh is not None and veh["plate"] == "34 NEW 02"
            assert reconciled[0].plate == "34 NEW 02"
            assert reconciled[0].latitude == 41.05

            # 2. Newer full snapshot OMITS C-466 -> delayed enrichment MUST NOT resurrect it
            gen_before_removal = deps.get_fleet_generation()
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="A-100",
                        plate="34 AAA 100",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:01:00",
                        route_code="15F",
                    )
                ],
                is_full_snapshot=True,
            )
            assert "C-466" not in deps._fleet
            deps.update_fleet(stale_buses, is_full_snapshot=False, expected_gen=gen_before_removal)
            assert "C-466" not in deps._fleet
            assert deps.reconcile_partial_fleet_buses(stale_buses, gen_before_removal) == []

            # 3. Observation ordering across dates, offsets, midnight rollover, and same-batch duplicates
            assert deps._is_strictly_older_observation("2026-12-19 23:59:00", "2026-12-20 00:01:00")
            assert deps._is_strictly_older_observation("23:59:00", "00:01:00")
            assert not deps._is_strictly_older_observation("00:01:00", "23:59:00")
            assert not deps._is_strictly_older_observation(
                "2026-12-20T14:58:23+0000", "2026-12-20T17:58:00+03:00"
            )
            assert not deps._is_strictly_older_observation("14:58:23+0000", "17:58:00+03:00")

            # Two observations for the same bus in ONE partial batch: newer second observation wins
            gen_dup = deps.get_fleet_generation()
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="B-200",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="11:00:00",
                        route_code="500T",
                    ),
                    BusPosition(
                        kapino="B-200",
                        latitude=41.09,
                        longitude=29.09,
                        last_seen="11:00:10",
                        route_code="500T",
                    ),
                ],
                is_full_snapshot=False,
                expected_gen=gen_dup,
            )
            assert deps._fleet["B-200"]["latitude"] == 41.09
            assert deps._fleet["B-200"]["last_seen"] == "11:00:10"
        finally:
            await deps.shutdown_plate_writes(timeout=3.0)
            deps.clear_fleet_store()
            vehicle_cache.close_connection()
            deps.reopen_plate_writes()

    async def test_invalid_unicode_preserves_fleet_and_traffic_snapshots(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.models.bus import BusPosition
        from app.services import fleet_poller
        from app.services.traffic import TrafficClient

        # Seed valid fleet snapshot
        deps.update_fleet(
            [
                BusPosition(
                    kapino="A-001",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )

        # Poll SOAP containing lone surrogates in KapiNo, Operator, and Saat
        surrogate_fleet_xml = (
            "<soap:Envelope xmlns:soap='http://schemas.xmlsoap.org/soap/envelope/'>"
            "<soap:Body><GetFiloAracKonum_jsonResponse xmlns='http://tempuri.org/'>"
            "<GetFiloAracKonum_jsonResult>["
            '{"KapiNo":"A-\\ud800","Enlem":41.02,"Boylam":29.02,"Saat":"10:05:00"},'
            '{"KapiNo":"A-002","Operator":"OP\\ud800","Enlem":41.02,"Boylam":29.02,"Saat":"10:05:00"},'
            '{"KapiNo":"A-003","Enlem":41.02,"Boylam":29.02,"Saat":"10:\\ud800"}'
            "]</GetFiloAracKonum_jsonResult>"
            "</GetFiloAracKonum_jsonResponse></soap:Body></soap:Envelope>"
        )

        async def mock_soap_post(*args, **kwargs):
            return surrogate_fleet_xml

        monkeypatch.setattr("app.services.iett_client.IettClient._soap_post", mock_soap_post)
        monkeypatch.setattr("app.deps.get_session", lambda: MagicMock())
        await fleet_poller.refresh_fleet_once()

        # Previous valid snapshot preserved and /v1/fleet returns 200 cleanly
        r_fleet = client.get("/v1/fleet")
        assert r_fleet.status_code == 200
        assert [b["kapino"] for b in r_fleet.json()] == ["A-001"]

        # Traffic: surrogate timestamp AND fractional/negative numeric values must all be rejected
        parsed = TrafficClient._parse_segments(
            [
                {"S": 10, "V": 40, "C": 2, "D": "\ud800"},
                {"S": 125.5, "V": -0.7, "C": 7.9, "D": "10:00"},
                {"S": "125.5", "V": "40", "C": "2", "D": "10:00"},
                {"S": 200, "V": -0.7, "C": 3, "D": "10:00"},
                {"S": 201, "V": 30, "C": 7.9, "D": "10:00"},
                {"S": 300, "V": 42, "C": 3, "D": "10:00"},
            ]
        )
        assert [s.segment_id for s in parsed] == [300]

        # All-corrupt traffic list raises IettApiError so stale snapshot is preserved
        tc = TrafficClient(MagicMock())

        async def mock_corrupt_json(path: str):
            return [{"S": 125.5, "V": -0.7, "C": 7.9, "D": "\ud800"}]

        monkeypatch.setattr(tc, "_get_json", mock_corrupt_json)
        with pytest.raises(IettApiError):
            await tc.get_traffic_segments()

    def test_route_html_fallback_samples_stops_and_rejects_error_pages(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.services.iett_parser import SoapPayloadError, parse_routes_from_html
        from app.services.ntcapi_client import NtcApiError

        # 1. Malformed line-item HTML in inverse lookup must raise SoapPayloadError
        with pytest.raises(SoapPayloadError):
            parse_routes_from_html('<div class="line-item"><p>BROKEN</p></div>', strict=True)
        assert parse_routes_from_html('<div class="line-list"></div>', strict=True) == set()

        # 2. Route announcements with NTCAPI & SOAP route-stop failure + HTTP 200 error HTML -> 502 uncached
        async def fail_ntcapi(*args, **kwargs):
            raise NtcApiError("ntcapi down")

        async def fail_soap_stops(*args, **kwargs):
            raise IettApiError("soap down")

        async def empty_global_anns(route_list, *, raise_on_error: bool = False):
            return []

        async def mock_error_html(self, url: str, params=None):
            return "<html><body>Service Unavailable</body></html>"

        monkeypatch.setattr("app.routers.routes.ntcapi_client.get_route_stops", fail_ntcapi)
        monkeypatch.setattr(
            "app.services.iett_client.IettClient.get_route_stops_soap",
            fail_soap_stops,
            raising=False,
        )
        monkeypatch.setattr("app.routers.routes.fetch_filtered_announcements", empty_global_anns)
        monkeypatch.setattr("app.services.iett_client.IettClient._get_text", mock_error_html)
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())

        r_err = client.get("/v1/routes/500T/announcements")
        assert r_err.status_code == 502
        assert "routes:announcements:500T" not in _store

        # 3. Valid HTML fallback stops under terminal name "KADIKÖY KALKIŞ" -> samples stops & queries Mobiett!
        _store.clear()
        valid_html = (
            '<div class="col-md-6">'
            '<div class="line-pass-header">KADIKÖY KALKIŞ</div>'
            '<div class="line-pass-item"><a href="?dkod=1001"></a><p>1. KADIKÖY</p></div>'
            '<div class="line-pass-item"><a href="?dkod=1002"></a><p>2. RİHTIM</p></div>'
            '<div class="line-pass-item"><a href="?dkod=1003"></a><p>3. SÖĞÜTLÜÇEŞME</p></div>'
            "</div>"
        )

        async def mock_valid_html(self, url: str, params=None):
            return valid_html

        queried_stops: list[str] = []

        async def mock_mobiett_stop(self, dcode: str):
            queried_stops.append(dcode)
            return [{"HAT": "500T", "BILGI": "HTML fallback notice", "GUNCELLEME_SAATI": "10:15"}]

        monkeypatch.setattr("app.services.iett_client.IettClient._get_text", mock_valid_html)
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            mock_mobiett_stop,
        )
        r_ok = client.get("/v1/routes/500T/announcements")
        assert r_ok.status_code == 200
        assert queried_stops == ["1002", "1003"]
        assert r_ok.json()[0]["message"] == "HTML fallback notice"

    async def test_proxy_fail_closed_redaction_and_zero_stale_ttl(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from app.services import cache as cache_mod
        from app.services import soap_router as soap_router_mod

        # Malformed proxy URLs with unescaped '@' + invalid port OR '#' in password fail closed
        tricky_urls = [
            "http://user:p@ssSUFFIX@proxy.local:badport",
            "http://user:p#ssFRAG@proxy.local:8080",
            "http://user:secret@proxy.local:99999",
        ]
        for url in tricky_urls:
            redacted = soap_router_mod._redact_proxy_url(url)
            assert redacted == "<redacted-proxy>"
            assert "ssSUFFIX" not in redacted
            assert "ssFRAG" not in redacted
            assert "secret" not in redacted

        mgr = soap_router_mod.SoapRouteManager()
        mgr._direct_healthy = False
        mgr._last_direct_failure = time.monotonic()
        monkeypatch.setattr(
            settings,
            "soap_proxy_urls",
            "http://user:p@ssSUFFIX@proxy.local:badport,http://user:p#ssFRAG@proxy.local:8080",
        )
        monkeypatch.setattr(settings, "soap_proxy_url", None)

        class _FakeSession:
            def post(self, *args, **kwargs):
                proxy = kwargs.get("proxy", "")
                raise aiohttp.InvalidURL(proxy)

        with caplog.at_level(logging.WARNING):
            with pytest.raises(IettApiError) as exc_info:
                await mgr.post(
                    _FakeSession(),  # type: ignore[arg-type]
                    "https://api.ibb.gov.tr/iett/test.asmx",
                    b"<soap/>",
                    {"Content-Type": "text/xml"},
                    aiohttp.ClientTimeout(total=5.0),
                )

        assert "proxy#1" in caplog.text
        assert "ValueError" in str(exc_info.value)
        assert "ssSUFFIX" not in str(exc_info.value)
        assert "ssFRAG" not in str(exc_info.value)
        assert "ssSUFFIX" not in caplog.text
        assert "ssFRAG" not in caplog.text

        # stale_ttl=0 must honor 0 rather than inheriting settings.cache_stale_ttl
        fake_now = [500.0]
        monkeypatch.setattr(cache_mod, "_monotonic", lambda: fake_now[0])
        await cache_mod.cache_get_or_fetch(
            "traffic:zero_stale", 30, AsyncMock(return_value=["ok"]), stale_ttl=0
        )
        entry = _store["traffic:zero_stale"]
        assert entry[1] == 530.0
        assert entry[2] == 530.0


class TestAstraRound6Hardening:
    """Regression coverage for Astra xhigh Round 6 findings (H1–H3, M1–M6)."""

    async def test_delayed_arrival_plate_cannot_overwrite_newer_snapshot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H1: Delayed arrival get_bus_location must not overwrite a newer snapshot plate or inject lone surrogates."""
        import httpx

        import app.deps as deps
        from app.models.bus import BusPosition

        deps.clear_fleet_store()
        _store.clear()
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate=None,
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )

        lookup_started = asyncio.Event()
        release_lookup = asyncio.Event()
        sqlite_calls = 0

        async def mock_batch_lookup(kapinos: list[str]) -> dict[str, str | None]:
            nonlocal sqlite_calls
            sqlite_calls += 1
            return {k: None for k in kapinos}

        async def slow_bus_loc(kapino: str, session):
            if kapino == "C-466":
                lookup_started.set()
                await release_lookup.wait()
                return {"kapino": "C-466", "plate": "34 OLD 01", "ts": "10:00:00"}
            if kapino == "C-777":
                # Surrogate plate must be rejected completely
                return {"kapino": "C-777", "plate": "AB\ud800", "ts": "10:00:00"}
            return None

        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr("app.routers.stops.get_plates_by_kapinos_async", mock_batch_lookup)
        monkeypatch.setattr("app.routers.stops.ntcapi_client.get_bus_location", slow_bus_loc)
        monkeypatch.setattr(
            "app.routers.stops.ntcapi_client.get_stop_arrivals",
            AsyncMock(
                return_value=[
                    {"hatkodu": "500T", "kapino": "C-466", "dakika": 3, "hatadi": "TUZLA"},
                    {"hatkodu": "500T", "kapino": "C-777", "dakika": 5, "hatadi": "TUZLA"},
                    {"hatkodu": "500T", "kapino": "C-888", "dakika": 7, "hatadi": "TUZLA"},
                ]
            ),
        )

        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                req_task = asyncio.create_task(ac.get("/v1/stops/225652/arrivals"))
                await lookup_started.wait()

                # Newer full snapshot installs 34 NEW 02 while arrival lookup is in flight
                deps.update_fleet(
                    [
                        BusPosition(
                            kapino="C-466",
                            plate="34 NEW 02",
                            latitude=41.05,
                            longitude=29.05,
                            last_seen="10:00:10",
                            route_code="500T",
                        ),
                        BusPosition(
                            kapino="C-777",
                            plate=None,
                            latitude=41.06,
                            longitude=29.06,
                            last_seen="10:00:10",
                            route_code="500T",
                        ),
                    ],
                    is_full_snapshot=True,
                )

                release_lookup.set()
                resp = await req_task
                assert resp.status_code == 200
                body = resp.json()
                by_k = {row["kapino"]: row for row in body}
                assert by_k["C-466"]["plate"] == "34 NEW 02"
                assert by_k["C-777"]["plate"] is None
                # Single batched SQLite lookup across fetch + response (no repeat negative queries)
                assert sqlite_calls == 1

                # Active fleet & plate index must NOT contain stale alias or lone surrogate
                assert deps._fleet["C-466"]["plate"] == "34 NEW 02"
                assert "34OLD01" not in deps._plate_fleet
                assert deps._fleet["C-777"]["plate"] is None
                fleet_resp = await ac.get("/v1/fleet")
                assert fleet_resp.status_code == 200

            # Updating plate directly via record_plate_mapping must also remove obsolete alias
            accepted = deps.record_plate_mapping("C-466", "34 UPD 03")
            assert accepted == "34 UPD 03"
            assert "34NEW02" not in deps._plate_fleet
            assert "34UPD03" in deps._plate_fleet
            # Direct surrogate rejection
            assert deps.record_plate_mapping("C-777", "AB\ud800") is None
            assert deps._fleet["C-777"]["plate"] is None
        finally:
            await deps.flush_plate_writes()
            deps.clear_fleet_store()

    async def test_executor_plate_writes_committing_in_reverse_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H2: Serialized SQLite persistence keeps observation order under delayed executor writes and retries failures."""
        import threading

        import app.deps as deps
        from app.config import settings
        from app.models.bus import BusPosition
        from app.services import vehicle_cache

        deps.clear_fleet_store()
        vehicle_cache.close_connection()
        monkeypatch.setattr(settings, "vehicle_cache_path", ":memory:")
        vehicle_cache.get_db_connection()

        orig_upsert_batch = vehicle_cache.upsert_vehicles_batch
        first_write_entered = threading.Event()
        release_first_write = threading.Event()
        call_plates: list[str] = []
        fail_next = [False]

        def controlled_upsert_batch(items: list[dict], **kwargs) -> None:
            for item in items:
                if item.get("plate"):
                    call_plates.append(str(item["plate"]))
            if len(call_plates) == 1:
                first_write_entered.set()
                release_first_write.wait(timeout=3.0)
            if fail_next[0]:
                fail_next[0] = False
                raise RuntimeError("transient sqlite busy")
            orig_upsert_batch(items, **kwargs)

        monkeypatch.setattr(vehicle_cache, "upsert_vehicles_batch", controlled_upsert_batch)

        try:
            # Snapshot 1 starts first SQLite write (blocked on barrier)
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 OLD 01",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="10:00:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )
            await asyncio.to_thread(first_write_entered.wait, 3.0)
            assert first_write_entered.is_set()

            # Snapshot 2 arrives while write 1 is paused -> MUST queue behind write 1, never commit out of order
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 NEW 02",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:00:05",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )

            # Release write 1; write 2 commits strictly AFTER write 1
            release_first_write.set()
            await deps.flush_plate_writes(timeout=3.0)

            assert call_plates == ["34 OLD 01", "34 NEW 02"]
            veh = vehicle_cache.get_vehicle("C-466")
            assert veh is not None and veh["plate"] == "34 NEW 02"

            # Simulate a failed write for 34 FIX 03, then verify next identical snapshot repairs SQLite
            fail_next[0] = True
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 FIX 03",
                        latitude=41.03,
                        longitude=29.03,
                        last_seen="10:00:10",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )
            await deps.flush_plate_writes(timeout=3.0)
            veh_after_fail = vehicle_cache.get_vehicle("C-466")
            assert veh_after_fail is not None and veh_after_fail["plate"] == "34 NEW 02"

            # Next snapshot with same in-memory plate 34 FIX 03 must NOT suppress retry
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 FIX 03",
                        latitude=41.04,
                        longitude=29.04,
                        last_seen="10:00:15",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )
            await deps.flush_plate_writes(timeout=3.0)
            veh_repaired = vehicle_cache.get_vehicle("C-466")
            assert veh_repaired is not None and veh_repaired["plate"] == "34 FIX 03"
        finally:
            release_first_write.set()
            await deps.shutdown_plate_writes(timeout=3.0)
            deps.clear_fleet_store()
            vehicle_cache.close_connection()
            deps.reopen_plate_writes()

    async def test_invalid_ntcapi_stops_never_enter_shared_caches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H3: Malformed error/surrogate NTCAPI stop payloads fail cleanly without poisoning caches or stop index."""
        import app.deps as deps
        from app.services import ntcapi_client
        from app.services.iett_client import IettApiError, IettClient

        deps.clear_stop_store()
        _store.clear()

        # Case 1: [{"error": "unavailable"}] with SOAP/HTML also failing -> route announcements must return 502 (not cached 200 [])
        monkeypatch.setattr(
            ntcapi_client,
            "_call_service",
            AsyncMock(return_value=[{"error": "unavailable"}]),
        )
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            IettClient,
            "get_route_stops_soap",
            AsyncMock(side_effect=IettApiError("soap down")),
        )
        monkeypatch.setattr(
            IettClient,
            "get_route_stops",
            AsyncMock(side_effect=IettApiError("html down")),
        )
        monkeypatch.setattr(
            IettClient,
            "get_announcements",
            AsyncMock(return_value=[]),
        )

        client = TestClient(app)
        r_stops = client.get("/v1/routes/500T/stops")
        assert r_stops.status_code == 502
        assert "routes:stops:500T" not in _store

        r_anns = client.get("/v1/routes/500T/announcements")
        assert r_anns.status_code == 502
        assert "routes:announcements:500T" not in _store

        # Case 2: Valid stop code with lone surrogate in DURAK_ADI -> must NOT enter route cache or stop index
        _store.clear()
        monkeypatch.setattr(
            ntcapi_client,
            "_call_service",
            AsyncMock(
                return_value=[
                    {
                        "GUZERGAH_GUZERGAH_KODU": "500T_G_D0",
                        "DURAK_DURAK_KODU": "225652",
                        "DURAK_ADI": "BAD\ud800STOP",
                        "GUZERGAH_SEGMENT_SIRA": 1,
                        "DURAK_GEOLOC": {"y": 41.01, "x": 29.01},
                    }
                ]
            ),
        )
        r_bad_uni = client.get("/v1/routes/500T/stops")
        assert r_bad_uni.status_code == 502
        assert "routes:stops:500T" not in _store
        assert "225652" not in deps._stop_by_code

        # Defense in depth: record_stops_batch ignores surrogate stops
        deps.record_stops_batch(
            [{"stop_code": "225652", "stop_name": "BAD\ud800STOP"}], persist=False
        )
        assert "225652" not in deps._stop_by_code
        deps.clear_stop_store()

    async def test_strict_leader_and_follower_cross_hard_expiry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2: Both strict leader AND follower reject hard-expired results consistently (including retry exhaustion)."""
        import httpx

        import app.routers.routes as routes_mod
        import app.services.cache as cache_mod
        from app.services.iett_client import IettApiError, IettClient
        from app.services.mobiett_client import MobiettClient

        _store.clear()
        routes_mod._global_anns_inflight = None
        routes_mod._global_anns_negative_entry = None
        fake_now = [150.0]
        monkeypatch.setattr(cache_mod, "_monotonic", lambda: fake_now[0])
        monkeypatch.setattr(routes_mod, "_monotonic", lambda: fake_now[0])

        # Seed global announcements expiring hard at t=151.0 (fresh_exp=149, stale_exp=151)
        _store["routes:announcements:global"] = (
            [
                {
                    "route_code": "500T",
                    "route_name": "500T",
                    "type": "GÜNLÜK",
                    "updated_at": "10:00",
                    "message": "Expired notice",
                }
            ],
            149.0,
            151.0,
            100.0,
        )
        # Seed fresh stops so Mobiett is queried
        _store["routes:stops:500T"] = (
            [
                {
                    "route_code": "500T_G_D0",
                    "direction": "G",
                    "sequence": 1,
                    "stop_code": "1001",
                    "stop_name": "A",
                },
                {
                    "route_code": "500T_G_D0",
                    "direction": "G",
                    "sequence": 2,
                    "stop_code": "1002",
                    "stop_name": "B",
                },
            ],
            500.0,
            600.0,
            100.0,
        )

        mobiett_started = asyncio.Event()
        release_mobiett = asyncio.Event()

        async def slow_mobiett(self, dcode: str):
            if not mobiett_started.is_set():
                mobiett_started.set()
                await release_mobiett.wait()
            return []

        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(MobiettClient, "get_stop_announcements", slow_mobiett)
        # When retried after t=151 hard expiry, SOAP fails -> both leader and follower MUST return 502!
        monkeypatch.setattr(
            IettClient,
            "get_announcements",
            AsyncMock(side_effect=IettApiError("soap down on retry")),
        )

        follower_joined = asyncio.Event()
        orig_shield = asyncio.shield

        def _track_shield(arg):
            if arg is cache_mod._strict_inflight.get("routes:announcements:500T"):
                follower_joined.set()
            return orig_shield(arg)

        monkeypatch.setattr(cache_mod.asyncio, "shield", _track_shield)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            t_leader = asyncio.create_task(ac.get("/v1/routes/500T/announcements"))
            await mobiett_started.wait()
            t_follower = asyncio.create_task(ac.get("/v1/routes/500T/announcements"))
            await asyncio.wait_for(follower_joined.wait(), timeout=2.0)

            # Advance clock past global hard expiry (151.0 -> 152.0) before Mobiett finishes
            fake_now[0] = 152.0
            release_mobiett.set()

            r_leader, r_follower = await asyncio.gather(t_leader, t_follower)
            assert r_leader.status_code == 502
            assert r_follower.status_code == 502
            assert "routes:announcements:500T" not in _store

        # Verify cache_force_refresh honors explicit stale_ttl=0
        await cache_mod.cache_force_refresh(
            "force:zero_stale", 30, AsyncMock(return_value=["ok"]), stale_ttl=0
        )
        f_entry = _store["force:zero_stale"]
        assert f_entry[1] == 182.0
        assert f_entry[2] == 182.0

    async def test_announcement_sampling_with_shared_variant_origins_and_mobiett_empty_obj(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M3 + Mobiett empty-dict check: Sampling picks canonical variant so shared origins don't mask stop 1002."""
        from app.services.iett_client import IettClient
        from app.services.mobiett_client import MobiettClient

        _store.clear()
        # 4 variants sharing stops 1001..1004; previously sorting all variants together sampled only 1001!
        variant_stops = []
        for idx, suffix in enumerate(("D0", "D1", "D2", "D3")):
            for seq, code in enumerate(("1001", "1002", "1003", "1004"), start=1):
                variant_stops.append(
                    {
                        "route_code": f"500T_G_{suffix}",
                        "direction": "G",
                        "sequence": seq,
                        "stop_code": code,
                        "stop_name": f"Stop {code}",
                        "latitude": 41.0 + idx * 0.001,
                        "longitude": 29.0,
                    }
                )
        now_m = time.monotonic()
        _store["routes:stops:500T"] = (variant_stops, now_m + 300, now_m + 600, time.time())

        queried_stops: list[str] = []

        async def mock_mobiett(self, dcode: str):
            queried_stops.append(dcode)
            if dcode == "1002":
                return [
                    {"HAT": "500T", "BILGI": "Real notice at 1002", "GUNCELLEME_SAATI": "10:00"}
                ]
            return []

        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(IettClient, "get_announcements", AsyncMock(return_value=[]))
        orig_get_stop_anns = MobiettClient.get_stop_announcements
        monkeypatch.setattr(MobiettClient, "get_stop_announcements", mock_mobiett)

        client = TestClient(app)
        r = client.get("/v1/routes/500T/announcements")
        assert r.status_code == 200
        assert "1002" in queried_stops
        assert any("Real notice at 1002" in item["message"] for item in r.json())

        # Mobiett {"225652": {}} missing 'duyuru' must raise IettApiError (uncached 502)
        _store.clear()
        monkeypatch.setattr(MobiettClient, "get_stop_announcements", orig_get_stop_anns)
        monkeypatch.setattr(MobiettClient, "_post_service", AsyncMock(return_value={"225652": {}}))
        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.routers.stops.get_routes_at_stop", AsyncMock(return_value=["500T"])
        )
        r_empty_obj = client.get("/v1/stops/225652/announcements")
        assert r_empty_obj.status_code == 502
        assert "stops:announcements:225652" not in _store

    async def test_full_snapshot_duplicate_order_route_reconcile_traffic_and_proxy_redaction(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """M1 + M4 + M5 + M6: Full-snapshot duplicate/delay ordering, invalid TZ, route membership, oversized traffic ints, and slash/at proxy redaction."""
        import logging

        import aiohttp

        import app.deps as deps
        import app.services.soap_router as soap_router_mod
        from app.config import settings
        from app.models.bus import BusPosition
        from app.services.iett_client import IettApiError
        from app.services.traffic import TrafficClient

        deps.clear_fleet_store()
        try:
            # M4: Reverse-ordered duplicates in a single full snapshot retain newer 10:01 without pushing 10:01 to trail
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-100",
                        plate="34 AA 100",
                        latitude=41.05,
                        longitude=29.05,
                        last_seen="10:01:00",
                        route_code="500T",
                    ),
                    BusPosition(
                        kapino="C-100",
                        plate="34 AA 100",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="10:00:00",
                        route_code="500T",
                    ),
                ],
                is_full_snapshot=True,
            )
            assert deps._fleet["C-100"]["latitude"] == 41.05
            assert deps.get_trail("C-100") == []

            # M4: Delayed full snapshot (10:00) cannot overwrite newer 10:01 observation
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-100",
                        plate="34 AA 100",
                        latitude=41.00,
                        longitude=29.00,
                        last_seen="10:00:00",
                        route_code="500T",
                    ),
                ],
                is_full_snapshot=True,
            )
            assert deps._fleet["C-100"]["latitude"] == 41.05
            assert deps.get_trail("C-100") == []

            # M4: Invalid timezone offset (+2400) never raises ValueError or desyncs _fleet / _clean_fleet
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-100",
                        plate="34 AA 100",
                        latitude=41.06,
                        longitude=29.06,
                        last_seen="10:02:00+2400",
                        route_code="500T",
                    ),
                    BusPosition(
                        kapino="C-200",
                        plate="34 BB 200",
                        latitude=41.07,
                        longitude=29.07,
                        last_seen="10:02:00",
                        route_code="15F",
                    ),
                ],
                is_full_snapshot=True,
            )
            assert set(deps._fleet.keys()) == {"C-100", "C-200"}
            assert set(deps._clean_fleet.keys()) == {"C100", "C200"}

            # M1: Reconciling a delayed 500T bus after it moved to 15F excludes it from 500T
            gen_before = deps.get_fleet_generation()
            delayed_500t = [
                BusPosition(
                    kapino="C-100",
                    plate="34 AA 100",
                    latitude=41.06,
                    longitude=29.06,
                    last_seen="10:02:00",
                    route_code="500T",
                )
            ]
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-100",
                        plate="34 AA 100",
                        latitude=41.08,
                        longitude=29.08,
                        last_seen="10:03:00",
                        route_code="15F",
                    )
                ],
                is_full_snapshot=True,
            )
            reconciled_500t = deps.reconcile_partial_fleet_buses(
                delayed_500t, gen_before, route_code="500T"
            )
            assert reconciled_500t == []
            # Variant suffix match still preserved when still on 500T_G
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-100",
                        plate="34 AA 100",
                        latitude=41.09,
                        longitude=29.09,
                        last_seen="10:04:00",
                        route_code="500T_G",
                    )
                ],
                is_full_snapshot=True,
            )
            reconciled_variant = deps.reconcile_partial_fleet_buses(
                delayed_500t, gen_before, route_code="500T"
            )
            assert len(reconciled_variant) == 1
            assert reconciled_variant[0].route_code == "500T_G"
        finally:
            await deps.flush_plate_writes()
            deps.clear_fleet_store()

        # M5: 5,000-digit segment ID must NOT raise ValueError / 500; preserve valid sibling records
        tc = TrafficClient(MagicMock())
        tc._get_json = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                {"S": "9" * 5000, "V": 40, "C": 3, "D": "2026-12-20"},
                {"S": 125, "V": 55, "C": 2, "D": "2026-12-20"},
            ]
        )
        segs = await tc.get_traffic_segments()
        assert len(segs) == 1
        assert segs[0].segment_id == 125

        tc._get_json = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"S": "9" * 5000, "V": 40, "C": 3, "D": "2026-12-20"}]
        )
        with pytest.raises(IettApiError):
            await tc.get_traffic_segments()

        # M6: Slash or extra '@' in proxy credentials must fail closed in actual warning output
        tricky_urls = [
            "http://secretuser:1234/pass@proxy.local:8080",
            "http://user:pass@evilfrag/pass@proxy.local:8080",
            "http://user:pass@proxy.local:8080/nonroot/path",
        ]
        for url in tricky_urls:
            assert soap_router_mod._redact_proxy_url(url) == "<redacted-proxy>"

        mgr = soap_router_mod.SoapRouteManager()
        mgr._direct_healthy = False
        mgr._last_direct_failure = time.monotonic()
        monkeypatch.setattr(settings, "soap_proxy_urls", ",".join(tricky_urls[:2]))
        monkeypatch.setattr(settings, "soap_proxy_url", None)

        class _FakeSession:
            def post(self, *args, **kwargs):
                raise aiohttp.InvalidURL(kwargs.get("proxy", ""))

        with caplog.at_level(logging.WARNING):
            with pytest.raises(IettApiError) as exc_info:
                await mgr.post(
                    _FakeSession(),  # type: ignore[arg-type]
                    "https://api.ibb.gov.tr/iett/test.asmx",
                    b"<soap/>",
                    {"Content-Type": "text/xml"},
                    aiohttp.ClientTimeout(total=5.0),
                )
        for leaked in ("secretuser", "1234", "evilfrag"):
            assert leaked not in caplog.text
            assert leaked not in str(exc_info.value)
