"""Regression tests for Astra xhigh Round 7 findings (H1–H4, M1–M4, shutdown, proxy & fan-out)."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import httpx
import pytest
from fastapi.testclient import TestClient

import app.deps as deps
import app.services.soap_router as soap_router_mod
from app.config import settings
from app.main import app
from app.models.bus import BusPosition
from app.services import ntcapi_client, vehicle_cache
from app.services.cache import _store
from app.services.iett_client import IettApiError, IettClient
from app.services.mobiett_client import MobiettClient


class TestAstraRound7Hardening:
    async def test_concurrent_arrivals_preserve_newest_plate_observation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H1: Two concurrent arrival requests at the same fleet_gen keep the newest plate observation."""
        deps.clear_fleet_store()
        _store.clear()
        vehicle_cache.close_connection()
        monkeypatch.setattr(settings, "vehicle_cache_path", ":memory:")
        vehicle_cache.get_db_connection()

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

        older_started = asyncio.Event()
        release_older = asyncio.Event()
        call_num = 0

        async def mock_bus_location(kapino: str, session):
            nonlocal call_num
            call_num += 1
            if call_num == 1:
                older_started.set()
                await release_older.wait()
                return {"kapino": "C-466", "plate": "34 OLD 01", "ts": "10:00:10"}
            return {"kapino": "C-466", "plate": "34 NEW 02", "ts": "10:00:30"}

        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr("app.routers.stops.ntcapi_client.get_bus_location", mock_bus_location)
        monkeypatch.setattr(
            "app.routers.stops.ntcapi_client.get_stop_arrivals",
            AsyncMock(
                return_value=[
                    {"hatkodu": "500T", "kapino": "C-466", "dakika": 4, "hatadi": "TUZLA"}
                ]
            ),
        )

        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                t1 = asyncio.create_task(ac.get("/v1/stops/225651/arrivals"))
                await older_started.wait()
                r2 = await ac.get("/v1/stops/225652/arrivals")
                assert r2.status_code == 200
                assert r2.json()[0]["plate"] == "34 NEW 02"

                release_older.set()
                r1 = await t1
                assert r1.status_code == 200
                assert r1.json()[0]["plate"] == "34 NEW 02"

            await deps.flush_plate_writes(timeout=3.0)
            assert deps._fleet["C-466"]["plate"] == "34 NEW 02"
            assert deps._known_plate_mappings["C466"] == "34 NEW 02"
            assert "34OLD01" not in deps._plate_fleet
            assert "34NEW02" in deps._plate_fleet
            veh = vehicle_cache.get_vehicle("C-466")
            assert veh is not None and veh["plate"] == "34 NEW 02"
        finally:
            await deps.shutdown_plate_writes(timeout=2.0)
            deps.clear_fleet_store()
            vehicle_cache.close_connection()

    async def test_batch_plate_lookup_rechecks_ram_after_sqlite_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H2: Batched SQLite lookup rechecks authoritative RAM after worker completion before caching arrivals."""
        deps.clear_fleet_store()
        _store.clear()
        vehicle_cache.close_connection()
        monkeypatch.setattr(settings, "vehicle_cache_path", ":memory:")
        vehicle_cache.get_db_connection()
        vehicle_cache.upsert_vehicle("C-466", "34 OLD 01")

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

        sqlite_entered = threading.Event()
        release_sqlite = threading.Event()
        orig_batch_read = vehicle_cache.get_vehicles_by_clean_kapinos

        def controlled_batch_read(clean_kapinos: list[str]):
            # Capture the old SQLite row BEFORE blocking so the worker is guaranteed
            # to return the superseded '34 OLD 01' value after RAM moves to '34 NEW 02'.
            stale_rows = orig_batch_read(clean_kapinos)
            sqlite_entered.set()
            release_sqlite.wait(timeout=3.0)
            return stale_rows

        monkeypatch.setattr(vehicle_cache, "get_vehicles_by_clean_kapinos", controlled_batch_read)
        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.routers.stops.ntcapi_client.get_stop_arrivals",
            AsyncMock(
                return_value=[
                    {"hatkodu": "500T", "kapino": "C-466", "dakika": 3, "hatadi": "TUZLA"}
                ]
            ),
        )

        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
                req_task = asyncio.create_task(ac.get("/v1/stops/225652/arrivals"))
                await asyncio.to_thread(sqlite_entered.wait, 3.0)
                assert sqlite_entered.is_set()

                # Newer full snapshot commits 34 NEW 02 while SQLite batch read is paused
                deps.update_fleet(
                    [
                        BusPosition(
                            kapino="C-466",
                            plate="34 NEW 02",
                            latitude=41.05,
                            longitude=29.05,
                            last_seen="10:00:10",
                            route_code="500T",
                        )
                    ],
                    is_full_snapshot=True,
                )

                release_sqlite.set()
                resp = await req_task
                assert resp.status_code == 200
                assert resp.json()[0]["plate"] == "34 NEW 02"

                # Cached entry must also store 34 NEW 02, never stale 34 OLD 01
                cached_entry = _store.get("stops:arrivals:225652")
                assert cached_entry is not None
                assert cached_entry[0][0]["plate"] == "34 NEW 02"
        finally:
            release_sqlite.set()
            await deps.shutdown_plate_writes(timeout=2.0)
            deps.clear_fleet_store()
            vehicle_cache.close_connection()

    async def test_delayed_arac_write_cannot_suppress_fleet_plate_repair(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H3: Coordinated ARAC writes preserve active fleet plate & reject contradicting SQLite aliases."""
        deps.clear_fleet_store()
        vehicle_cache.close_connection()
        monkeypatch.setattr(settings, "vehicle_cache_path", ":memory:")
        vehicle_cache.get_db_connection()

        try:
            # Fleet establishes authoritative 34 NEW 02
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 NEW 02",
                        latitude=41.05,
                        longitude=29.05,
                        last_seen="10:00:10",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )
            await deps.flush_plate_writes(timeout=3.0)

            # Older ARAC record arrives with stale plate 34 OLD 01 + fresh hash
            await deps.persist_arac_vehicles_batch(
                [{"doorNumber": "C-466", "plate": "34 OLD 01", "value": "hash-abc"}]
            )

            veh = vehicle_cache.get_vehicle("C-466")
            assert veh is not None
            assert veh["plate"] == "34 NEW 02"
            assert veh["hash_value"] == "hash-abc"

            # Even if SQLite somehow held a contradicting plate row, find_bus_in_fleet rejects the obsolete alias
            vehicle_cache.upsert_vehicle("C-466", "34 OLD 01")
            bus_by_old_plate, _ = deps.find_bus_in_fleet("34 OLD 01")
            assert bus_by_old_plate is None
            bus_by_old_async, _ = await deps.find_bus_in_fleet_async("34 OLD 01")
            assert bus_by_old_async is None
            bus_by_new_plate, kap = deps.find_bus_in_fleet("34 NEW 02")
            assert bus_by_new_plate is not None and kap == "C-466"
        finally:
            await deps.shutdown_plate_writes(timeout=2.0)
            deps.clear_fleet_store()
            vehicle_cache.close_connection()

    async def test_arrival_identity_and_unicode_rejection_before_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H4: Blank/punctuation returned kapino cannot persist plates; lone surrogates never poison arrival cache."""
        deps.clear_fleet_store()
        _store.clear()

        # 1. get_bus_location must reject None, whitespace, and punctuation-only returned identities
        for bad_kapino in (None, "", "   ", "---", "C-999"):
            monkeypatch.setattr(
                ntcapi_client,
                "_call_service",
                AsyncMock(
                    return_value=[
                        {
                            "K_ARAC_KAPINUMARASI": bad_kapino,
                            "K_ARAC_PLAKA": "34 BAD 99",
                            "H_OTOBUSKONUM_KAYITZAMANI": "10:00:00",
                        }
                    ]
                ),
            )
            loc = await ntcapi_client.get_bus_location("C-466", MagicMock())
            assert loc is None

        # 2. Arrival payload containing a lone surrogate in kapino must NOT produce HTTP 500 or enter cache
        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            ntcapi_client,
            "_call_service",
            AsyncMock(
                return_value=[
                    {"hatkodu": "500T", "kapino": "C-\ud800", "dakika": 3, "hatadi": "TUZLA"}
                ]
            ),
        )
        monkeypatch.setattr(
            IettClient,
            "get_stop_arrivals",
            AsyncMock(side_effect=IettApiError("html fallback down")),
        )

        client = TestClient(app)
        r1 = client.get("/v1/stops/225652/arrivals")
        assert r1.status_code == 502
        assert "stops:arrivals:225652" not in _store

        # Mixed payload: valid sibling survives while lone-surrogate arrival is dropped before caching
        _store.clear()
        monkeypatch.setattr(
            ntcapi_client,
            "_call_service",
            AsyncMock(
                return_value=[
                    {"hatkodu": "500T", "kapino": "C-\ud800", "dakika": 2, "hatadi": "TUZLA"},
                    {"hatkodu": "500T", "kapino": "C-466", "dakika": 5, "hatadi": "TUZLA"},
                ]
            ),
        )
        monkeypatch.setattr(
            "app.routers.stops.get_plates_by_kapinos_async",
            AsyncMock(return_value={"C-466": "34 HO 1000"}),
        )
        r2 = client.get("/v1/stops/225652/arrivals")
        assert r2.status_code == 200
        body = r2.json()
        assert len(body) == 1
        assert body[0]["kapino"] == "C-466"

    async def test_route_reassignment_clears_previous_route_metadata(self) -> None:
        """M1: Reassigning a vehicle from 500T to 15F clears 500T direction/route_name/nearest_stop."""
        deps.clear_fleet_store()
        try:
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 HO 3200",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="10:00:00",
                        route_code="500T",
                        route_name="TUZLA - CEVİZLİBAĞ",
                        direction="TUZLA",
                        direction_letter="G",
                        nearest_stop="225652",
                        stop_sequence=12,
                        operator="OHO",
                    )
                ],
                is_full_snapshot=True,
            )
            gen_before = deps.get_fleet_generation()

            reassigned = [
                BusPosition(
                    kapino="C-466",
                    plate="34 HO 3200",
                    latitude=41.05,
                    longitude=29.05,
                    last_seen="10:01:00",
                    route_code="15F",
                    route_name=None,
                    direction=None,
                    direction_letter=None,
                    nearest_stop=None,
                    stop_sequence=None,
                )
            ]
            deps.update_fleet(reassigned, is_full_snapshot=False, expected_gen=gen_before)
            reconciled = deps.reconcile_partial_fleet_buses(
                reassigned, gen_before, route_code="15F"
            )
            assert len(reconciled) == 1
            bus = reconciled[0]
            assert bus.route_code == "15F"
            assert bus.route_name is None
            assert bus.direction is None
            assert bus.direction_letter is None
            assert bus.nearest_stop is None
            assert bus.stop_sequence is None
            assert bus.operator == "OHO"
        finally:
            await deps.shutdown_plate_writes(timeout=2.0)
            deps.clear_fleet_store()

    async def test_shutdown_timeout_cannot_reopen_vehicle_database(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Shutdown guard: timed-out flush stops queued batches and waits for active worker before DB close."""
        deps.clear_fleet_store()
        vehicle_cache.close_connection()
        monkeypatch.setattr(settings, "vehicle_cache_path", ":memory:")
        vehicle_cache.get_db_connection()

        first_started = threading.Event()
        release_first = threading.Event()
        writes_executed: list[list[dict]] = []
        orig_upsert = vehicle_cache.upsert_vehicles_batch

        def blocking_upsert(items: list[dict], **kwargs) -> None:
            writes_executed.append(items)
            if len(writes_executed) == 1:
                first_started.set()
                release_first.wait(timeout=3.0)
            orig_upsert(items, **kwargs)

        monkeypatch.setattr(vehicle_cache, "upsert_vehicles_batch", blocking_upsert)

        try:
            # First write blocks in worker thread
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-1",
                        plate="34 AA 01",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="10:00:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )
            await asyncio.to_thread(first_started.wait, 3.0)
            assert first_started.is_set()

            # Queue a second write behind the blocked first write
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-2",
                        plate="34 BB 02",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:00:05",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )

            # Trigger deterministic flush timeout (flush_plate_writes calls wait_for -> TimeoutError),
            # then verify shutdown_plate_writes still waits for the active worker to finish before returning.
            flush_timed_out = asyncio.Event()
            orig_flush = deps.flush_plate_writes

            async def _deterministic_flush(timeout: float = 5.0) -> None:
                await orig_flush(timeout=0.05)
                flush_timed_out.set()

            monkeypatch.setattr(deps, "flush_plate_writes", _deterministic_flush)
            shutdown_task = asyncio.create_task(deps.shutdown_plate_writes(timeout=0.05))
            await asyncio.wait_for(flush_timed_out.wait(), timeout=2.0)
            # Active worker has NOT settled yet, so shutdown_plate_writes MUST still be waiting
            assert not shutdown_task.done()

            release_first.set()
            await asyncio.wait_for(shutdown_task, timeout=2.0)

            # Close connection AFTER shutdown_plate_writes settled; second write must NOT have run or reopened DB
            await asyncio.to_thread(vehicle_cache.close_connection)
            assert vehicle_cache._primary_conn is None
            assert len(vehicle_cache._all_conns) == 0
            assert len(writes_executed) == 1
        finally:
            release_first.set()
            deps.clear_fleet_store()
            vehicle_cache.close_connection()

    @pytest.mark.parametrize(
        "bad_seq",
        [float("inf"), float("-inf"), float("nan"), "inf", "nan", "9" * 350, "2.5", True],
    )
    async def test_malformed_route_stop_sequence_triggers_fallback(
        self, monkeypatch: pytest.MonkeyPatch, bad_seq: object
    ) -> None:
        """M2: Infinite, NaN, or 350-digit route-stop sequences convert to NtcApiError instead of HTTP 500."""
        monkeypatch.setattr(
            ntcapi_client,
            "_call_service",
            AsyncMock(
                return_value=[
                    {
                        "GUZERGAH_GUZERGAH_KODU": "500T_G_D0",
                        "DURAK_DURAK_KODU": "225652",
                        "DURAK_ADI": "Kadıköy",
                        "GUZERGAH_SEGMENT_SIRA": bad_seq,
                        "DURAK_GEOLOC": {"y": 41.01, "x": 29.01},
                    }
                ]
            ),
        )
        with pytest.raises(ntcapi_client.NtcApiError):
            await ntcapi_client.get_route_stops("500T", "G", MagicMock())

    async def test_valid_integral_float_string_sequence_preserved(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2: Legitimate integral numeric strings such as '2.0' remain sequence 2."""
        monkeypatch.setattr(
            ntcapi_client,
            "_call_service",
            AsyncMock(
                return_value=[
                    {
                        "GUZERGAH_GUZERGAH_KODU": "500T_G_D0",
                        "DURAK_DURAK_KODU": "225652",
                        "DURAK_ADI": "Kadıköy",
                        "GUZERGAH_SEGMENT_SIRA": "2.0",
                        "DURAK_GEOLOC": {"y": 41.01, "x": 29.01},
                    }
                ]
            ),
        )
        stops = await ntcapi_client.get_route_stops("500T", "G", MagicMock())
        assert len(stops) == 1
        assert stops[0]["sequence"] == 2

    @pytest.mark.parametrize(
        "weird_ts",
        ["9999-12-31T23:59:59Z", "2026-12-20T10:00:00+1260", "2026-12-20T10:00:00+2400"],
    )
    def test_timestamp_boundaries_never_abort_full_poll(self, weird_ts: str) -> None:
        """M3: Extreme year/offset timestamps never raise OverflowError/ValueError during fleet updates."""
        deps.clear_fleet_store()
        try:
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-1",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen=weird_ts,
                        route_code="500T",
                    ),
                    BusPosition(
                        kapino="C-2",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:00:00",
                        route_code="15F",
                    ),
                ],
                is_full_snapshot=True,
            )
            # Subsequent normal time-only snapshot must succeed without OverflowError
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-1",
                        latitude=41.03,
                        longitude=29.03,
                        last_seen="10:05:00",
                        route_code="500T",
                    ),
                    BusPosition(
                        kapino="C-2",
                        latitude=41.04,
                        longitude=29.04,
                        last_seen="10:05:00",
                        route_code="15F",
                    ),
                ],
                is_full_snapshot=True,
            )
            assert set(deps._fleet.keys()) == {"C-1", "C-2"}
        finally:
            deps.clear_fleet_store()

    @pytest.mark.parametrize(
        "payload",
        [
            {"225652": {"status": 503, "message": "Service unavailable", "duyuru": []}},
            {"225652": {"status": 503.0, "message": "Service unavailable", "duyuru": []}},
            {"225652": {"status": "502", "duyuru": []}},
            {"statusCode": 500, "225652": None},
        ],
    )
    def test_numeric_upstream_failure_status_not_cached_empty(
        self, monkeypatch: pytest.MonkeyPatch, payload: dict
    ) -> None:
        """M4: Numeric HTTP-style failure statuses in Mobiett envelopes return uncached 502."""
        _store.clear()
        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.routers.stops.get_routes_at_stop", AsyncMock(return_value=["500T"])
        )
        monkeypatch.setattr(IettClient, "get_announcements", AsyncMock(return_value=[]))
        monkeypatch.setattr(MobiettClient, "_post_service", AsyncMock(return_value=payload))

        client = TestClient(app)
        r = client.get("/v1/stops/225652/announcements")
        assert r.status_code == 502
        assert "stops:announcements:225652" not in _store

    async def test_comma_split_proxy_credentials_never_reach_logs_and_announcement_fanout_is_bounded(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """§51: Comma in proxy password never leaks into logs; 120-direction route stops cap Mobiett fan-out."""
        # 1. Comma-containing credential in SOAP_PROXY_URLS -> opaque proxy#N label only
        mgr = soap_router_mod.SoapRouteManager()
        mgr._direct_healthy = False
        mgr._last_direct_failure = time.monotonic()
        monkeypatch.setattr(
            settings,
            "soap_proxy_urls",
            "http://secretuser:1234,pass@proxy.local:8080",
        )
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
        for leaked in ("secretuser", "1234", "pass@proxy", "proxy.local"):
            assert leaked not in caplog.text
            assert leaked not in str(exc_info.value)
        assert "proxy#1" in caplog.text

        # 2. 120 synthetic direction groups must NOT trigger 120 Mobiett calls (capped at <= 6)
        _store.clear()
        many_dir_stops = [
            {
                "route_code": f"500T_DIR{i}",
                "direction": f"TERMINAL_{i}",
                "sequence": 1,
                "stop_code": f"{100000 + i}",
                "stop_name": f"Stop {i}",
            }
            for i in range(120)
        ]
        now_m = time.monotonic()
        _store["routes:stops:500T"] = (many_dir_stops, now_m + 300, now_m + 600, time.time())
        queried: list[str] = []

        async def track_mobiett(self, dcode: str):
            queried.append(dcode)
            return []

        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(IettClient, "get_announcements", AsyncMock(return_value=[]))
        monkeypatch.setattr(MobiettClient, "get_stop_announcements", track_mobiett)

        client = TestClient(app)
        r = client.get("/v1/routes/500T/announcements")
        assert r.status_code == 200
        assert 1 <= len(queried) <= 6
