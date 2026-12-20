"""Regression tests for Astra xhigh Round 8 findings (H1–H4, M1–M4)."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from fastapi.testclient import TestClient

import app.deps as deps
import app.main as main_mod
import app.services.soap_router as soap_router_mod
from app.config import settings
from app.main import app
from app.models.bus import BusPosition
from app.services import iett_parser, ntcapi_client, stop_cache, vehicle_cache
from app.services.arac_client import AracClient
from app.services.cache import _store
from app.services.iett_client import IettApiError, IettClient
from app.services.mobiett_client import MobiettClient


class TestAstraRound8Hardening:
    async def test_delayed_full_snapshot_preserves_newer_arrival_plate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H1: Delayed full snapshot (10:00:10) and missing-ts concurrent lookup cannot overwrite newer accepted plate (10:00:30)."""
        deps.clear_fleet_store()
        vehicle_cache.close_connection()
        monkeypatch.setattr(settings, "vehicle_cache_path", ":memory:")
        vehicle_cache.get_db_connection()

        try:
            # 1. Establish C-466 at 10:00:00 with no plate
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
            gen_before = deps.get_fleet_generation()
            rev_before = deps.get_plate_mapping_revision()

            # 2. Arrival enrichment accepts 34 NEW 02 at 10:00:30
            accepted = deps.record_plate_mapping(
                "C-466",
                "34 NEW 02",
                expected_gen=gen_before,
                expected_plate_rev=rev_before,
                observation_ts="10:00:30",
            )
            assert accepted == "34 NEW 02"

            # 3. Delayed full snapshot carrying 34 OLD 01 at 10:00:10 arrives
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 OLD 01",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:00:10",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )
            await deps.flush_plate_writes(timeout=3.0)

            assert deps._fleet["C-466"]["plate"] == "34 NEW 02"
            assert "34NEW02" in deps._plate_fleet
            assert "34OLD01" not in deps._plate_fleet
            veh = vehicle_cache.get_vehicle("C-466")
            assert veh is not None and veh["plate"] == "34 NEW 02"

            # 4. Concurrent same-generation lookup with missing timestamp (ts=None) MUST NOT overwrite newer rev
            stale_missing_ts = deps.record_plate_mapping(
                "C-466",
                "34 OLD 01",
                expected_gen=deps.get_fleet_generation(),
                expected_plate_rev=rev_before,
                observation_ts=None,
            )
            assert stale_missing_ts == "34 NEW 02"
            await deps.flush_plate_writes(timeout=3.0)
            assert deps._fleet["C-466"]["plate"] == "34 NEW 02"
            veh2 = vehicle_cache.get_vehicle("C-466")
            assert veh2 is not None and veh2["plate"] == "34 NEW 02"
        finally:
            await deps.shutdown_plate_writes(timeout=2.0)
            deps.clear_fleet_store()
            vehicle_cache.close_connection()

    def test_invalid_arrival_timestamp_never_enters_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H2: Numeric son_konum_saati and infinite dakika never return HTTP 500 or poison arrival cache."""
        _store.clear()
        deps.clear_fleet_store()
        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.routers.stops.get_plates_by_kapinos_async",
            AsyncMock(return_value={}),
        )

        # Case 1: Only invalid arrival (numeric son_konum_saati) -> triggers HTML fallback, never caches invalid record
        monkeypatch.setattr(
            ntcapi_client,
            "_call_service",
            AsyncMock(
                return_value=[
                    {
                        "hatkodu": "500T",
                        "hatadi": "TUZLA",
                        "dakika": 4,
                        "saat": "10:04",
                        "kapino": "C-466",
                        "son_konum_saati": 123456789,
                    }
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

        # Case 2: Mixed payload (one numeric timestamp + one infinite dakika + one valid sibling) -> valid records survive
        _store.clear()
        monkeypatch.setattr(
            ntcapi_client,
            "_call_service",
            AsyncMock(
                return_value=[
                    {
                        "hatkodu": "500T",
                        "hatadi": "TUZLA",
                        "dakika": 4,
                        "saat": "10:04",
                        "kapino": "C-100",
                        "son_konum_saati": 123456789,
                    },
                    {
                        "hatkodu": "15F",
                        "hatadi": "KADIKÖY",
                        "dakika": float("inf"),
                        "saat": "10:08",
                        "kapino": "C-200",
                        "son_konum_saati": "10:00:00",
                    },
                ]
            ),
        )
        r2 = client.get("/v1/stops/225652/arrivals")
        assert r2.status_code == 200
        body = r2.json()
        assert len(body) == 1
        assert body[0]["route_code"] == "15F"
        assert body[0]["eta_minutes"] is None
        # Second request served from cache must also return 200 (never 500)
        r3 = client.get("/v1/stops/225652/arrivals")
        assert r3.status_code == 200

    def test_invalid_normalized_fleet_identity_preserves_snapshot(self) -> None:
        """H3: Punctuation-only KapiNo ('---') preserves healthy fleet; Plaka=True is rejected; case variants merge."""
        deps.clear_fleet_store()
        try:
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 HO 3200",
                        latitude=41.05,
                        longitude=29.05,
                        last_seen="10:00:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )
            gen_healthy = deps._full_snapshot_gen

            # SOAP payload with only KapiNo="---" must parse to zero valid buses
            xml_punct = (
                '<GetFiloAracKonum_jsonResponse xmlns="http://tempuri.org/">'
                "<GetFiloAracKonum_jsonResult>"
                '[{"KapiNo":"---","Enlem":"41.05","Boylam":"29.05","Saat":"10:01:00","Plaka":true}]'
                "</GetFiloAracKonum_jsonResult>"
                "</GetFiloAracKonum_jsonResponse>"
            )
            assert iett_parser.parse_all_fleet_xml(xml_punct) == []

            # Direct update_fleet call with punctuation-only BusPosition must NOT replace healthy fleet
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="---",
                        latitude=41.05,
                        longitude=29.05,
                        last_seen="10:01:00",
                    )
                ],
                is_full_snapshot=True,
            )
            assert "C-466" in deps._fleet
            assert "---" not in deps._fleet
            assert deps._full_snapshot_gen == gen_healthy

            # Plaka=true must never become literal "TRUE"; case variants C-466 and c-466 deduplicate
            xml_bool_plate = (
                '<GetFiloAracKonum_jsonResponse xmlns="http://tempuri.org/">'
                "<GetFiloAracKonum_jsonResult>"
                '[{"KapiNo":"c-466","Enlem":"41.06","Boylam":"29.06","Saat":"10:02:00","Plaka":true}]'
                "</GetFiloAracKonum_jsonResult>"
                "</GetFiloAracKonum_jsonResponse>"
            )
            parsed = iett_parser.parse_all_fleet_xml(xml_bool_plate)
            assert len(parsed) == 1
            assert parsed[0].kapino == "C-466"
            assert parsed[0].plate is None

            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        latitude=41.06,
                        longitude=29.06,
                        last_seen="10:02:00",
                        route_code="500T",
                    ),
                    BusPosition(
                        kapino="c-466",
                        latitude=41.07,
                        longitude=29.07,
                        last_seen="10:03:00",
                        route_code="500T",
                    ),
                ],
                is_full_snapshot=True,
            )
            assert list(deps._fleet.keys()) == ["C-466"]
            assert deps._fleet["C-466"]["latitude"] == 41.07
        finally:
            deps.clear_fleet_store()

    async def test_stop_writer_cannot_reopen_database_after_shutdown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M1: Shutdown waits for active stop_cache worker and prevents queued batches from reopening DB."""
        deps.clear_stop_store()
        stop_cache.close_connection()
        monkeypatch.setattr(settings, "stop_cache_path", ":memory:")
        stop_cache.get_db_connection()

        first_entered = threading.Event()
        release_first = threading.Event()
        batches_written: list[list[dict]] = []
        orig_upsert = stop_cache.upsert_stops_batch

        def blocking_stop_upsert(items: list[dict]) -> None:
            batches_written.append(items)
            if len(batches_written) == 1:
                first_entered.set()
                release_first.wait(timeout=3.0)
            orig_upsert(items)

        monkeypatch.setattr(stop_cache, "upsert_stops_batch", blocking_stop_upsert)

        try:
            deps.record_stops_batch([{"stop_code": "1001", "stop_name": "Durak 1"}], persist=True)
            await asyncio.to_thread(first_entered.wait, 3.0)
            assert first_entered.is_set()

            # Queue second batch while first worker is paused
            deps.record_stops_batch([{"stop_code": "1002", "stop_name": "Durak 2"}], persist=True)

            flush_done = asyncio.Event()
            orig_flush = deps.flush_stop_writes

            async def _det_flush(timeout: float = 5.0) -> None:
                await orig_flush(timeout=0.05)
                flush_done.set()

            monkeypatch.setattr(deps, "flush_stop_writes", _det_flush)
            shutdown_task = asyncio.create_task(deps.shutdown_stop_writes(timeout=0.05))
            await asyncio.wait_for(flush_done.wait(), timeout=2.0)
            assert not shutdown_task.done()

            release_first.set()
            await asyncio.wait_for(shutdown_task, timeout=2.0)

            await asyncio.to_thread(stop_cache.close_connection)
            assert stop_cache._primary_conn is None
            assert len(stop_cache._all_conns) == 0
            assert len(batches_written) == 1
        finally:
            release_first.set()
            deps.clear_stop_store()
            stop_cache.close_connection()

    async def test_cancelled_arac_hash_lookup_propagates_cancellation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2: Cancelling ARAC hash lookup during SQLite persistence re-raises CancelledError."""
        deps.clear_fleet_store()
        vehicle_cache.close_connection()
        monkeypatch.setattr(settings, "vehicle_cache_path", ":memory:")
        vehicle_cache.get_db_connection()

        worker_entered = threading.Event()
        release_worker = threading.Event()
        orig_upsert = vehicle_cache.upsert_vehicles_batch

        def blocking_upsert(items: list[dict], **kwargs) -> None:
            worker_entered.set()
            release_worker.wait(timeout=3.0)
            orig_upsert(items, **kwargs)

        monkeypatch.setattr(vehicle_cache, "upsert_vehicles_batch", blocking_upsert)

        client = AracClient(MagicMock())
        monkeypatch.setattr(
            client,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [{"doorNumber": "C-466", "plate": "34 HO 3200", "value": "hash-123"}],
                }
            ),
        )

        try:
            task = asyncio.create_task(client.get_vehicle_hash("C-466"))
            await asyncio.to_thread(worker_entered.wait, 3.0)
            assert worker_entered.is_set()

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert task.cancelled()

            # Shared background writer remains shielded and completes cleanly once released
            release_worker.set()
            await deps.flush_plate_writes(timeout=3.0)
            veh = vehicle_cache.get_vehicle("C-466")
            assert veh is not None and veh["hash_value"] == "hash-123"
        finally:
            release_worker.set()
            await deps.shutdown_plate_writes(timeout=2.0)
            deps.clear_fleet_store()
            vehicle_cache.close_connection()

    def test_direction_change_clears_obsolete_stop_metadata(self) -> None:
        """M3: Switching a bus from G to D on the same route clears old direction and nearest_stop while keeping route_name."""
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
                        stop_sequence=40,
                        operator="OHO",
                    )
                ],
                is_full_snapshot=True,
            )
            gen_before = deps.get_fleet_generation()

            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 HO 3200",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:01:00",
                        route_code="500T",
                        route_name=None,
                        direction=None,
                        direction_letter="D",
                        nearest_stop=None,
                        stop_sequence=2,
                    )
                ],
                is_full_snapshot=False,
                expected_gen=gen_before,
            )
            bus = deps._fleet["C-466"]
            assert bus["route_code"] == "500T"
            assert bus["route_name"] == "TUZLA - CEVİZLİBAĞ"
            assert bus["operator"] == "OHO"
            assert bus["direction_letter"] == "D"
            assert bus["stop_sequence"] == 2
            assert bus["direction"] is None
            assert bus["nearest_stop"] is None
        finally:
            deps.clear_fleet_store()

    def test_numeric_error_status_with_successful_empty_soap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M4: status=503.0 returns uncached 502 while control status=200 returns 200 [] with valid SOAP session."""
        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.routers.stops.get_routes_at_stop", AsyncMock(return_value=["500T"])
        )
        soap_mock = AsyncMock(return_value=[])
        monkeypatch.setattr(IettClient, "get_announcements", soap_mock)

        client = TestClient(app)

        # Control: status=200 with empty duyuru -> 200 []
        _store.clear()
        monkeypatch.setattr(
            MobiettClient,
            "_post_service",
            AsyncMock(return_value={"225652": {"status": 200, "duyuru": []}}),
        )
        r_ok = client.get("/v1/stops/225652/announcements")
        assert r_ok.status_code == 200
        assert r_ok.json() == []
        assert soap_mock.await_count == 1

        # Failure: integral float status=503.0 -> uncached 502
        _store.clear()
        monkeypatch.setattr(
            MobiettClient,
            "_post_service",
            AsyncMock(return_value={"225652": {"status": 503.0, "duyuru": []}}),
        )
        r_err = client.get("/v1/stops/225652/announcements")
        assert r_err.status_code == 502
        assert "stops:announcements:225652" not in _store

    async def test_http_trace_handler_and_ambiguous_proxy_config_never_leak_credentials(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """H4: Outgoing aiohttp trace hook and SOAP proxy dispatch never leak synthetic proxy credentials."""
        # 1. Direct exercise of real _on_request_exception trace hook with credential-bearing exception
        trace_params = SimpleNamespace(
            method="POST",
            url="https://api.ibb.gov.tr/iett/test.asmx",
            exception=aiohttp.InvalidURL("http://traceuser:9876,secretfrag@proxy.local:8080"),
        )
        ctx = SimpleNamespace(start_ts=time.monotonic())
        with caplog.at_level(logging.WARNING, logger="iett.outgoing"):
            await main_mod._on_request_exception(MagicMock(), ctx, trace_params)  # type: ignore[arg-type]

        assert "InvalidURL" in caplog.text
        for leaked in ("traceuser", "9876", "secretfrag", "proxy.local"):
            assert leaked not in caplog.text

        # 2. Comma-split proxy URL in SOAP_PROXY_URLS must be rejected BEFORE calling session.post
        caplog.clear()
        mgr = soap_router_mod.SoapRouteManager()
        mgr._direct_healthy = False
        mgr._last_direct_failure = time.monotonic()
        monkeypatch.setattr(
            settings,
            "soap_proxy_urls",
            "http://traceuser:9876,secretfrag@proxy.local:8080",
        )
        monkeypatch.setattr(settings, "soap_proxy_url", None)

        dispatched_proxies: list[str] = []

        class _RecordingSession:
            def post(self, *args, **kwargs):
                dispatched_proxies.append(str(kwargs.get("proxy", "")))
                raise AssertionError("Ambiguous proxy URL must not be dispatched to aiohttp")

        with caplog.at_level(logging.WARNING):
            with pytest.raises(IettApiError) as exc_info:
                await mgr.post(
                    _RecordingSession(),  # type: ignore[arg-type]
                    "https://api.ibb.gov.tr/iett/test.asmx",
                    b"<soap/>",
                    {"Content-Type": "text/xml"},
                    aiohttp.ClientTimeout(total=5.0),
                )

        assert dispatched_proxies == []
        for leaked in ("traceuser", "9876", "secretfrag", "proxy.local"):
            assert leaked not in caplog.text
            assert leaked not in str(exc_info.value)
