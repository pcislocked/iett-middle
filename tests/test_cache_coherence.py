"""End-to-end cache coherence & SQLite WAL resilience tests (v0.5.3 Wave 4)."""

from __future__ import annotations

import asyncio
import inspect
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app import deps
from app.config import settings
from app.models.stop import StopDetail
from app.routers import routes as routes_router
from app.routers import stops as stops_router
from app.services import cache, ntcapi_client, route_cache, stop_cache, vehicle_cache


class TestInMemoryCacheBoundsAndGenerations:
    @pytest.mark.asyncio
    async def test_dynamic_settings_cache_max_size_enforced(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert settings.cache_max_size == 3000
        assert cache.get_cache_stats()["max_size"] == 3000

        monkeypatch.setattr(settings, "cache_max_size", 12)
        assert cache.get_cache_stats()["max_size"] == 12

        for i in range(25):
            await cache.cache_set(f"stops:arrivals:{i}", [i], ttl=60)

        assert len(cache._store) <= 12

    @pytest.mark.asyncio
    async def test_key_gen_blocks_stale_swr_overwrite_after_cache_delete(self) -> None:
        key = "routes:meta:500T"
        now = time.monotonic()
        # Seed stale-but-within-stale_ttl entry
        cache._store[key] = (["v0-old"], now - 5.0, now + 60.0, time.time() - 5.0)

        swr_started = asyncio.Event()
        swr_release = asyncio.Event()

        async def slow_swr_fetcher() -> list[str]:
            swr_started.set()
            await swr_release.wait()
            return ["v1-stale-swr"]

        # Trigger SWR background revalidation
        stale_val = await cache.cache_get_or_fetch(key, 60, slow_swr_fetcher, stale_ttl=60)
        assert stale_val == ["v0-old"]
        await asyncio.wait_for(swr_started.wait(), timeout=2.0)

        # Force-refresh deletes the key & writes fresh data while slow SWR is still in flight
        existed = await cache.cache_delete(key)
        assert existed is True
        assert key not in cache._inflight
        await cache.cache_set(key, ["v2-fresh-force"], ttl=60)

        # Release the slow pre-delete SWR task; it must NOT overwrite v2-fresh-force
        swr_release.set()
        await asyncio.sleep(0.05)

        assert await cache.cache_get(key) == ["v2-fresh-force"]
        await cache.cancel_background_tasks()

    @pytest.mark.asyncio
    async def test_key_gen_blocks_stale_foreground_fetch_after_cache_delete(self) -> None:
        key = "routes:stops:15F"
        fg_started = asyncio.Event()
        fg_release = asyncio.Event()

        async def slow_fg_fetcher() -> list[str]:
            fg_started.set()
            await fg_release.wait()
            return ["old-fg"]

        fg_task = asyncio.create_task(cache.cache_get_or_fetch(key, 60, slow_fg_fetcher))
        await asyncio.wait_for(fg_started.wait(), timeout=2.0)

        # Mid-flight invalidation detaches _inflight and bumps _key_gen[key]
        await cache.cache_delete(key)
        assert key not in cache._inflight

        # A new fresh fetch completes immediately while slow_fg_fetcher is still blocked
        fresh = await cache.cache_get_or_fetch(key, 60, AsyncMock(return_value=["fresh-fg"]))
        assert fresh == ["fresh-fg"]

        # Release slow_fg_fetcher -> returns its own result to original caller but never overwrites cache
        fg_release.set()
        assert await fg_task == ["old-fg"]
        assert await cache.cache_get(key) == ["fresh-fg"]

    @pytest.mark.asyncio
    async def test_cache_delete_prefix_removes_entries_and_detaches_inflight(self) -> None:
        await cache.cache_set("routes:schedule:500T", ["full"], ttl=60)
        await cache.cache_set("routes:schedule:500T:lite", ["lite"], ttl=60)
        await cache.cache_set("routes:schedule:14M", ["other"], ttl=60)

        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_inflight() -> list[str]:
            started.set()
            await release.wait()
            return ["late-inflight"]

        t = asyncio.create_task(
            cache.cache_get_or_fetch("routes:schedule:500T:weekend", 60, slow_inflight)
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)

        removed = await cache.cache_delete_prefix("routes:schedule:500T")
        assert removed == 2
        assert await cache.cache_get("routes:schedule:500T") is None
        assert await cache.cache_get("routes:schedule:500T:lite") is None
        assert await cache.cache_get("routes:schedule:14M") == ["other"]
        assert "routes:schedule:500T:weekend" not in cache._inflight

        release.set()
        assert await t == ["late-inflight"]
        # Generation mismatch prevented late inflight write from re-populating deleted prefix
        assert await cache.cache_get("routes:schedule:500T:weekend") is None


class TestRequestSurfaceIsolation:
    @pytest.mark.asyncio
    async def test_external_budget_error_does_not_block_or_poison_pwa_inflight(self) -> None:
        key = "routes:buses:500T"
        ext_started = asyncio.Event()
        ext_release = asyncio.Event()

        async def fetcher() -> list[str]:
            if ntcapi_client.request_surface.get() == "external":
                ext_started.set()
                await ext_release.wait()
                raise ntcapi_client.ExternalNtcApiBudgetError("external budget exhausted")
            return ["pwa-bus-1"]

        async def run_external() -> list[str]:
            tok = ntcapi_client.request_surface.set("external")
            try:
                return await cache.cache_get_or_fetch(key, 30, fetcher)
            finally:
                ntcapi_client.request_surface.reset(tok)

        async def run_pwa() -> list[str]:
            tok = ntcapi_client.request_surface.set("pwa")
            try:
                return await cache.cache_get_or_fetch(key, 30, fetcher)
            finally:
                ntcapi_client.request_surface.reset(tok)

        ext_task = asyncio.create_task(run_external())
        await asyncio.wait_for(ext_started.wait(), timeout=2.0)

        # PWA finishes immediately without waiting for ext_release!
        pwa_result = await asyncio.wait_for(run_pwa(), timeout=1.0)
        assert pwa_result == ["pwa-bus-1"]
        assert await cache.cache_get(key) == ["pwa-bus-1"]

        # When external fails with ExternalNtcApiBudgetError, it MUST NOT pop PWA's fresh entry
        ext_release.set()
        with pytest.raises(ntcapi_client.ExternalNtcApiBudgetError):
            await ext_task

        assert await cache.cache_get(key) == ["pwa-bus-1"]

    @pytest.mark.asyncio
    async def test_external_budget_error_on_expired_entry_propagates_and_never_caches(self) -> None:
        key = "routes:meta:15F"
        now = time.monotonic()
        # Expired past stale_exp
        cache._store[key] = (["expired-meta"], now - 100.0, now - 50.0, time.time() - 100.0)

        async def failing_external() -> list[str]:
            raise ntcapi_client.ExternalNtcApiBudgetError("external cap")

        tok = ntcapi_client.request_surface.set("external")
        try:
            with pytest.raises(ntcapi_client.ExternalNtcApiBudgetError):
                await cache.cache_get_or_fetch(key, 60, failing_external)
        finally:
            ntcapi_client.request_surface.reset(tok)

        # Expired entry was neither refreshed nor corrupted
        assert await cache.cache_get(key) is None


class TestAtomicForceRefreshHelpers:
    @pytest.mark.asyncio
    async def test_invalidate_and_refresh_route_preserves_disk_on_upstream_failure(self) -> None:
        # Seed existing routes.db data
        route_cache.upsert_route_variants(
            "500T",
            [
                {
                    "variant_code": "500T_G_D0",
                    "direction": 0,
                    "direction_name": "TUZLA - LEVENT",
                    "full_name": "0 TUZLA - LEVENT",
                    "depar_no": 0,
                    "hat_id": 500,
                }
            ],
        )
        route_cache.upsert_route_stops(
            "500T",
            [
                {
                    "route_code": "500T_G_D0",
                    "direction": "G",
                    "sequence": 1,
                    "stop_code": "301341",
                    "stop_name": "4.LEVENT METRO",
                    "latitude": 41.084,
                    "longitude": 29.007,
                    "district": "Şişli",
                }
            ],
        )
        await cache.cache_set("routes:announcements:500T", [{"message": "old"}], ttl=300)
        await cache.cache_set("routes:schedule:500T", [{"departure_time": "08:00"}], ttl=3600)

        mock_iett = MagicMock()
        mock_iett.get_route_metadata = AsyncMock(side_effect=routes_router.IettApiError("down"))
        mock_iett.get_route_stops_soap = AsyncMock(side_effect=routes_router.IettApiError("down"))
        mock_iett.get_route_stops = AsyncMock(side_effect=routes_router.IettApiError("down"))
        mock_iett.scrape_route_info = AsyncMock(side_effect=routes_router.IettApiError("down"))
        mock_iett.get_route_info_soap = AsyncMock(side_effect=routes_router.IettApiError("down"))

        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=mock_iett),
            patch(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                new=AsyncMock(side_effect=routes_router.NtcApiError("down")),
            ),
            patch(
                "app.routers.routes.ntcapi_client.get_route_stops",
                new=AsyncMock(side_effect=routes_router.NtcApiError("down")),
            ),
            pytest.raises(HTTPException) as exc_info,
        ):
            await routes_router.invalidate_and_refresh_route("500T")

        assert exc_info.value.status_code == 502
        # RAM keys were invalidated
        assert await cache.cache_get("routes:announcements:500T") is None
        assert await cache.cache_get("routes:schedule:500T") is None
        # Existing routes.db rows and O(1) mirrors MUST remain intact as fallback!
        assert len(route_cache.get_route_variants("500T")) == 1
        assert len(route_cache.get_route_stops("500T")) == 1
        assert route_cache.resolve_variant_stop("500T_G_D0", 1) == ("301341", "4.LEVENT METRO")

    @pytest.mark.asyncio
    async def test_invalidate_and_refresh_route_atomically_purges_obsolete_variants_and_stops(
        self,
    ) -> None:
        # Seed old route with an obsolete variant and an obsolete stop sequence #2
        route_cache.upsert_route_variants(
            "500T",
            [
                {
                    "variant_code": "500T_G_D0",
                    "direction": 0,
                    "direction_name": "OLD NAME",
                    "full_name": "0 OLD NAME",
                    "depar_no": 0,
                    "hat_id": 500,
                },
                {
                    "variant_code": "500T_G_OBSOLETE",
                    "direction": 0,
                    "direction_name": "RETIRED DEPAR",
                    "full_name": "1 RETIRED DEPAR",
                    "depar_no": 1,
                    "hat_id": 500,
                },
            ],
        )
        route_cache.upsert_route_stops(
            "500T",
            [
                {
                    "route_code": "500T_G_D0",
                    "direction": "G",
                    "sequence": 1,
                    "stop_code": "301341",
                    "stop_name": "OLD STOP 1",
                    "latitude": 41.084,
                    "longitude": 29.007,
                    "district": "Şişli",
                },
                {
                    "route_code": "500T_G_OBSOLETE",
                    "direction": "G",
                    "sequence": 2,
                    "stop_code": "999999",
                    "stop_name": "REMOVED STOP",
                    "latitude": 41.085,
                    "longitude": 29.008,
                    "district": "Şişli",
                },
            ],
        )
        deps.update_route_name_in_memory("500T", "STALE ROUTE NAME")

        mock_iett = MagicMock()
        mock_iett.scrape_route_info = AsyncMock(
            return_value={
                "hat_kodu": "500T",
                "trip_duration_min": 115,
                "hat_tipi": "NORMAL",
                "tarife": "ÇİFT BİLET",
            }
        )

        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=mock_iett),
            patch(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                new=AsyncMock(
                    return_value=[
                        {
                            "variant_code": "500T_G_D0",
                            "direction": 0,
                            "direction_name": "TUZLA - CEVİZLİBAĞ",
                            "full_name": "0 TUZLA - CEVİZLİBAĞ",
                            "depar_no": 0,
                            "hat_id": 505,
                        }
                    ]
                ),
            ),
            patch(
                "app.routers.routes.ntcapi_client.get_route_stops",
                new=AsyncMock(
                    side_effect=[
                        [
                            {
                                "route_code": "500T_G_D0",
                                "stop_code": "301341",
                                "stop_name": "4.LEVENT METRO YENİ",
                                "sequence": 1,
                                "lat": 41.084,
                                "lon": 29.007,
                                "district": "Şişli",
                                "direction_letter": "G",
                            }
                        ],
                        [],
                    ]
                ),
            ),
        ):
            await routes_router.invalidate_and_refresh_route("500T")

        # Obsolete variant & stop purged from SQLite AND O(1) RAM mirrors!
        variants = route_cache.get_route_variants("500T")
        assert [v["variant_code"] for v in variants] == ["500T_G_D0"]
        stops = route_cache.get_route_stops("500T")
        assert len(stops) == 1
        assert stops[0]["stop_name"] == "4.LEVENT METRO YENİ"
        assert route_cache.get_cached_hat_id("500T") == 505
        assert route_cache.resolve_variant_stop("500T_G_D0", 1) == ("301341", "4.LEVENT METRO YENİ")
        assert route_cache.resolve_variant_stop("500T_G_OBSOLETE", 2) is None
        assert deps.get_route_name_in_memory("500T") == "TUZLA - CEVİZLİBAĞ"

    @pytest.mark.asyncio
    async def test_invalidate_and_refresh_stop_updates_sqlite_and_spatial_grid(self) -> None:
        # Seed old stop at coordinate A
        deps.record_stops_batch(
            [
                {
                    "stop_code": "260211",
                    "stop_name": "ESKİ DURAK ADI",
                    "latitude": 41.0100,
                    "longitude": 29.0100,
                    "district": "Üsküdar",
                    "fiziki_durum": "AÇIK",
                    "akilli_durak": False,
                }
            ],
            persist=True,
        )
        stop_cache.upsert_stop(
            "260211",
            "ESKİ DURAK ADI",
            41.0100,
            29.0100,
            district="Üsküdar",
            fiziki_durum="AÇIK",
            akilli_durak=False,
        )
        await cache.cache_set("stops:announcements:260211", [{"message": "old"}], ttl=300)

        mock_iett = MagicMock()
        mock_iett.scrape_stop_info = AsyncMock(
            return_value={
                "dcode": "260211",
                "ilce": "Beykoz",
                "fiziki_durum": "KAPALI",
                "akilli_durak": True,
            }
        )
        mock_iett.get_stop_detail = AsyncMock(
            return_value=StopDetail(
                dcode="260211",
                name="YENİ KAVACIK DURAĞI",
                latitude=41.0900,
                longitude=29.0900,
                district="Beykoz",
                direction="LEVENT",
            )
        )
        mock_iett.get_routes_at_stop = AsyncMock(return_value=["15F", "500T"])

        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch("app.routers.stops.IettClient", return_value=mock_iett),
        ):
            await stops_router.invalidate_and_refresh_stop("260211")

        # stops:announcements invalidated
        assert await cache.cache_get("stops:announcements:260211") is None
        # stops.db updated atomically
        db_row = stop_cache.get_stop("260211")
        assert db_row is not None
        assert db_row["stop_name"] == "YENİ KAVACIK DURAĞI"
        assert db_row["district"] == "Beykoz"
        assert db_row["fiziki_durum"] == "KAPALI"
        assert db_row["akilli_durak"] is True
        # deps.py in-memory store AND spatial grid relocated cleanly from old coords to new coords
        mem = deps.get_stop_info_by_code("260211")
        assert mem is not None
        assert mem["stop_name"] == "YENİ KAVACIK DURAĞI"
        assert mem["latitude"] == pytest.approx(41.0900)
        assert deps.get_nearby_stops(41.0100, 29.0100, radius_m=200.0) == []
        nearby_new = deps.get_nearby_stops(41.0900, 29.0900, radius_m=200.0)
        assert len(nearby_new) == 1
        assert nearby_new[0]["stop_code"] == "260211"


class TestSqliteWalNoSelect1AndReconnect:
    def test_no_select_1_probes_in_any_sqlite_cache_module(self) -> None:
        for mod in (stop_cache, vehicle_cache, route_cache):
            src = inspect.getsource(mod)
            assert 'execute("SELECT 1' not in src, (
                f"Found redundant SELECT 1 probe in {mod.__name__}"
            )
            assert "execute('SELECT 1" not in src, (
                f"Found redundant SELECT 1 probe in {mod.__name__}"
            )

    def test_lifespan_shutdown_closes_all_three_sqlite_caches(self) -> None:
        from starlette.testclient import TestClient

        from app.main import app

        close_route = MagicMock()
        close_vehicle = MagicMock()
        close_stop = MagicMock()

        with (
            patch("app.services.stop_indexer.index_stops_forever", AsyncMock()),
            patch("app.services.cache.sweep_forever", AsyncMock()),
            patch("app.services.notice_poller.notice_poll_loop", AsyncMock()),
            patch("app.services.fleet_poller.refresh_fleet_forever", AsyncMock()),
            patch("app.services.route_cache.route_trickle_loop", AsyncMock()),
            patch("app.services.route_cache.close_all_connections", close_route),
            patch("app.services.vehicle_cache.close_connection", close_vehicle),
            patch("app.services.stop_cache.close_connection", close_stop),
            TestClient(app) as tc,
        ):
            assert tc.get("/health").status_code == 200

        close_route.assert_called_once()
        close_vehicle.assert_called_once()
        close_stop.assert_called_once()

    def test_all_three_sqlite_caches_reconnect_automatically_after_closed_connection(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "stop_cache_path", str(tmp_path / "stops.db"))
        monkeypatch.setattr(settings, "vehicle_cache_path", str(tmp_path / "vehicles.db"))
        monkeypatch.setattr(settings, "route_cache_path", str(tmp_path / "routes.db"))
        stop_cache.close_all_connections()
        vehicle_cache.close_all_connections()
        route_cache.close_all_connections()

        try:
            # 1. stop_cache reconnect on sqlite3.ProgrammingError
            stop_cache.upsert_stop("111111", "TEST STOP", 41.0, 29.0)
            stop_cache.get_db_connection().close()
            reconnected_stop = stop_cache.get_stop("111111")
            assert reconnected_stop is not None
            assert reconnected_stop["stop_name"] == "TEST STOP"

            # 2. vehicle_cache reconnect on sqlite3.ProgrammingError
            vehicle_cache.upsert_vehicle("A-001", "34 HO 1000")
            vehicle_cache.get_db_connection().close()
            reconnected_veh = vehicle_cache.get_vehicle("A-001")
            assert reconnected_veh is not None
            assert reconnected_veh["plate"] == "34 HO 1000"

            # 3. route_cache reconnect on sqlite3.ProgrammingError
            route_cache.upsert_catalog([{"hat_kodu": "14M", "name": "KADIKÖY - YENİ CAMİİ"}])
            route_cache.get_db_connection().close()
            cat = route_cache.get_catalog()
            assert len(cat) == 1
            assert cat[0]["hat_kodu"] == "14M"
        finally:
            stop_cache.close_all_connections()
            vehicle_cache.close_all_connections()
            route_cache.close_all_connections()


class TestForceRefreshPartialFailureAndAuthGuardrails:
    def test_partial_route_refresh_fails_502_without_burning_cooldown_or_wiping_disk(
        self, client, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.services import ntcapi_client, refresh_guard
        from app.services.iett_client import IettApiError

        route_cache.upsert_route_variants(
            "500T",
            [
                {
                    "variant_code": "500T_G_D0",
                    "direction": 0,
                    "direction_name": "EXISTING DISK VARIANT",
                    "full_name": "0 EXISTING DISK VARIANT",
                    "depar_no": 0,
                    "hat_id": 500,
                }
            ],
        )
        route_cache.upsert_route_stops(
            "500T",
            [
                {
                    "route_code": "500T_G_D0",
                    "direction": "G",
                    "sequence": 1,
                    "stop_code": "301341",
                    "stop_name": "EXISTING DISK STOP",
                    "latitude": 41.084,
                    "longitude": 29.007,
                }
            ],
        )

        # Only scrape_route_info succeeds while metadata and stops fail upstream
        partial_iett = MagicMock()
        partial_iett.scrape_route_info = AsyncMock(
            return_value={
                "hat_kodu": "500T",
                "trip_duration_min": 110,
                "hat_tipi": "NORMAL",
                "tarife": "ÇİFT BİLET",
            }
        )
        partial_iett.get_route_metadata = AsyncMock(side_effect=IettApiError("soap down"))
        partial_iett.get_route_stops_soap = AsyncMock(side_effect=IettApiError("soap down"))
        partial_iett.get_route_stops = AsyncMock(side_effect=IettApiError("html down"))

        deps.limiter.reset()
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=partial_iett),
            patch(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                new=AsyncMock(side_effect=ntcapi_client.NtcApiError("ntc down")),
            ),
            patch(
                "app.routers.routes.ntcapi_client.get_route_stops",
                new=AsyncMock(side_effect=ntcapi_client.NtcApiError("ntc down")),
            ),
        ):
            resp = client.post("/v1/routes/500T/cache/refresh")

        assert resp.status_code == 502
        # Existing routes.db fallback rows remain untouched
        assert len(route_cache.get_route_variants("500T")) == 1
        assert len(route_cache.get_route_stops("500T")) == 1
        # Cooldown was NOT burned
        assert refresh_guard.get_entity_cooldown_remaining("route:500T") == 0

    def test_empty_route_info_dict_fails_502_without_mutating_stops_db(self, client) -> None:
        from app.services import refresh_guard
        from app.services.iett_client import IettApiError

        empty_info_iett = MagicMock()
        empty_info_iett.scrape_route_info = AsyncMock(
            return_value={
                "hat_kodu": "500T",
                "trip_duration_min": None,
                "hat_tipi": None,
                "tarife": None,
            }
        )
        empty_info_iett.get_route_info_soap = AsyncMock(side_effect=IettApiError("soap down"))

        deps.limiter.reset()
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=empty_info_iett),
            patch(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                new=AsyncMock(
                    return_value=[
                        {
                            "variant_code": "500T_G_D0",
                            "direction": 0,
                            "direction_name": "TUZLA - LEVENT",
                            "full_name": "0 TUZLA - LEVENT",
                            "depar_no": 0,
                            "hat_id": 500,
                        }
                    ]
                ),
            ),
            patch(
                "app.routers.routes.ntcapi_client.get_route_stops",
                new=AsyncMock(
                    return_value=[
                        {
                            "route_code": "500T_G_D0",
                            "stop_code": "777888",
                            "stop_name": "UNCOMMITTED STOP",
                            "sequence": 1,
                            "lat": 41.084,
                            "lon": 29.007,
                            "district": "Şişli",
                            "direction_letter": "G",
                        }
                    ]
                ),
            ),
        ):
            resp = client.post("/v1/routes/500T/cache/refresh")

        assert resp.status_code == 502
        # Neither stops.db nor routes.db nor cooldown was mutated by the rejected partial refresh
        assert stop_cache.get_stop("777888") is None
        assert route_cache.get_route_variants("500T") == []
        assert refresh_guard.get_entity_cooldown_remaining("route:500T") == 0

    def test_replace_route_data_empty_section_preserves_existing_disk_fallback(self) -> None:
        route_cache.upsert_route_variants(
            "14M",
            [
                {
                    "variant_code": "14M_G_D0",
                    "direction": 0,
                    "direction_name": "KADIKÖY - YENİ CAMİİ",
                    "full_name": "0 KADIKÖY - YENİ CAMİİ",
                    "depar_no": 0,
                    "hat_id": 14,
                }
            ],
        )
        route_cache.upsert_route_stops(
            "14M",
            [
                {
                    "route_code": "14M_G_D0",
                    "direction": "G",
                    "sequence": 1,
                    "stop_code": "220731",
                    "stop_name": "YENİ CAMİİ",
                    "latitude": 41.08,
                    "longitude": 29.07,
                }
            ],
        )

        # Passing empty stops=[] preserves existing route_stops while updating variants
        route_cache.replace_route_data(
            "14M",
            variants=[
                {
                    "variant_code": "14M_G_D0",
                    "direction": 0,
                    "direction_name": "KADIKÖY - YENİ CAMİİ GÜNCEL",
                    "full_name": "0 KADIKÖY - YENİ CAMİİ GÜNCEL",
                    "depar_no": 0,
                    "hat_id": 140,
                }
            ],
            stops=[],
        )
        assert (
            route_cache.get_route_variants("14M")[0]["direction_name"]
            == "KADIKÖY - YENİ CAMİİ GÜNCEL"
        )
        assert len(route_cache.get_route_stops("14M")) == 1

    def test_cache_refresh_endpoints_blocked_for_external_or_unauthenticated_callers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from starlette.testclient import TestClient

        from app.main import app

        monkeypatch.setattr(settings, "require_pwa_client_header", True)
        monkeypatch.setattr(settings, "require_same_origin_browser_signal", True)
        monkeypatch.setattr(settings, "enable_external_api_surface", True)

        raw_client = TestClient(app)
        for path in ("/v1/routes/500T/cache/refresh", "/v1/stops/260211/cache/refresh"):
            # Missing PWA headers
            r_no_hdr = raw_client.post(path)
            assert r_no_hdr.status_code in (401, 403)
            # External bearer/API key attempt without PWA origin/header
            r_ext = raw_client.post(path, headers={"X-API-Key": "ext-test-key"})
            assert r_ext.status_code in (401, 403)

    def test_stale_fallback_cache_info_reports_memory_source_and_true_age(self, client) -> None:
        from app.services.iett_client import IettApiError

        # Seed expired RAM entries (created 300s ago, expired 10s ago) for route:info and stop:info
        now_mono = cache.time.monotonic()
        stale_created = cache.time.time() - 300.0
        cache._store["route:info:500T"] = (
            {
                "hat_kodu": "500T",
                "trip_duration_min": 110,
                "hat_tipi": "NORMAL",
                "tarife": "ÇİFT BİLET",
            },
            now_mono - 20.0,
            now_mono - 10.0,
            stale_created,
        )
        cache._store["stop:info:260211"] = (
            {
                "dcode": "260211",
                "ilce": "Beykoz",
                "fiziki_durum": "KAPALI",
                "akilli_durak": True,
            },
            now_mono - 20.0,
            now_mono - 10.0,
            stale_created,
        )

        failing_iett = MagicMock()
        failing_iett.scrape_route_info = AsyncMock(side_effect=IettApiError("down"))
        failing_iett.get_route_info_soap = AsyncMock(side_effect=IettApiError("down"))
        failing_iett.scrape_stop_info = AsyncMock(side_effect=IettApiError("down"))
        failing_iett.get_stop_info_soap = AsyncMock(side_effect=IettApiError("down"))

        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=failing_iett),
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch("app.routers.stops.IettClient", return_value=failing_iett),
        ):
            r_route = client.get("/v1/routes/500T/info")
            r_stop = client.get("/v1/stops/260211/info")

        assert r_route.status_code == 200
        rc_info = r_route.json()["cache_info"]
        assert rc_info["source"] == "memory"
        assert rc_info["cached_at"] is not None
        assert rc_info["age_seconds"] is not None and rc_info["age_seconds"] >= 295

        assert r_stop.status_code == 200
        sc_info = r_stop.json()["cache_info"]
        assert sc_info["source"] == "memory"
        assert sc_info["cached_at"] is not None
        assert sc_info["age_seconds"] is not None and sc_info["age_seconds"] >= 295

    def test_governor_cooldown_503_includes_retry_after_header(self, client) -> None:
        deps.limiter.reset()
        with patch(
            "app.services.ntcapi_client.get_governor_status",
            return_value={"cooldown_active": True, "cooldown_remaining_seconds": 42.3},
        ):
            r_route = client.post("/v1/routes/500T/cache/refresh")
            r_stop = client.post("/v1/stops/260211/cache/refresh")

        assert r_route.status_code == 503
        assert r_route.headers.get("Retry-After") == "43"
        assert r_stop.status_code == 503
        assert r_stop.headers.get("Retry-After") == "43"

    def test_readonly_fs_falls_back_directly_to_memory_without_touching_tmp(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Point all 3 caches to an uncreatable path under /proc (always read-only on Linux)
        monkeypatch.setattr(settings, "route_cache_path", "/proc/readonly_no_write/routes.db")
        monkeypatch.setattr(settings, "stop_cache_path", "/proc/readonly_no_write/stops.db")
        monkeypatch.setattr(settings, "vehicle_cache_path", "/proc/readonly_no_write/vehicles.db")
        route_cache.close_all_connections()
        stop_cache.close_all_connections()
        vehicle_cache.close_all_connections()

        try:
            r_stats = route_cache.get_cache_stats()
            s_stats = stop_cache.get_cache_info()
            v_stats = vehicle_cache.get_cache_info()

            for info in (r_stats, s_stats, v_stats):
                assert info["is_memory"] is True
                assert info["active_path"] == ":memory:"
                assert info["fallback_reason"] == "memory_fallback"
                assert "/tmp" not in str(info["active_path"])
        finally:
            route_cache.close_all_connections()
            stop_cache.close_all_connections()
            vehicle_cache.close_all_connections()

    def test_vehicle_cache_preload_makes_deps_lookups_pure_memory_zero_sqlite(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vehicle_cache.upsert_vehicle("M-4742", "34 TP 4323")
        assert vehicle_cache.preload_in_memory() == 1

        # Once preloaded, neither hit nor miss in deps may touch vehicle_cache.get_vehicle (SQLite)
        def _forbid_sqlite(*_a, **_kw):
            raise AssertionError("Synchronous SQLite get_vehicle called on event loop!")

        monkeypatch.setattr(vehicle_cache, "get_vehicle", _forbid_sqlite)
        assert deps.get_plate_by_kapino("M-4742") == "34 TP 4323"
        assert deps.get_plate_by_kapino("UNKNOWN-9999") is None
        assert deps.find_bus_in_fleet("UNKNOWN-9999") == (None, None)

    @pytest.mark.asyncio
    async def test_route_force_refresh_awaits_stops_db_persistence_completion(self) -> None:
        events: list[str] = []
        orig_upsert = stop_cache.upsert_stops_batch

        def _slow_upsert(items):
            import time as _t

            _t.sleep(0.03)
            res = orig_upsert(items)
            events.append("stops_persisted")
            return res

        mock_iett = MagicMock()
        mock_iett.scrape_route_info = AsyncMock(
            return_value={
                "hat_kodu": "15F",
                "trip_duration_min": 60,
                "hat_tipi": "NORMAL",
                "tarife": "STANDART",
            }
        )
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=mock_iett),
            patch("app.services.stop_cache.upsert_stops_batch", side_effect=_slow_upsert),
            patch(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                new=AsyncMock(
                    return_value=[
                        {
                            "variant_code": "15F_G_D0",
                            "direction": 0,
                            "direction_name": "BEYKOZ - KADIKÖY",
                            "full_name": "0 BEYKOZ - KADIKÖY",
                            "depar_no": 0,
                            "hat_id": 15,
                        }
                    ]
                ),
            ),
            patch(
                "app.routers.routes.ntcapi_client.get_route_stops",
                new=AsyncMock(
                    return_value=[
                        {
                            "route_code": "15F_G_D0",
                            "stop_code": "260211",
                            "stop_name": "KAVACIK SAPAĞI",
                            "sequence": 1,
                            "lat": 41.089,
                            "lon": 29.088,
                            "district": "Beykoz",
                            "direction_letter": "G",
                        }
                    ]
                ),
            ),
        ):
            await routes_router.invalidate_and_refresh_route("15F")
            events.append("refresh_returned")

        # stops.db write MUST complete BEFORE invalidate_and_refresh_route returns!
        assert events == ["stops_persisted", "refresh_returned"]
        assert stop_cache.get_stop("260211") is not None
