"""Deterministic regression tests for v0.5.1 Astra Round 11 hardening fixes (H1–H3, M1–M6)."""

from __future__ import annotations

import asyncio
import threading
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app import deps
from app.config import settings
from app.main import app, health
from app.models.bus import BusPosition
from app.services import ntcapi_client, stop_cache, vehicle_cache
from app.services.cache import _store
from app.services.iett_client import IettApiError, IettClient
from app.services.soap_router import soap_router


class _FakeBinaryResponse:
    """Minimal aiohttp-like response streaming raw bytes with explicit UTF-8 charset."""

    def __init__(self, body: bytes, status: int = 200, charset: str = "utf-8") -> None:
        self.status = status
        self.reason = "OK" if status < 400 else "ERR"
        self.headers: dict[str, str] = {"Content-Type": f"text/xml; charset={charset}"}
        self.charset = charset
        self._body = body
        self.content = self._iter_chunks()

    def _iter_chunks(self):
        body = self._body
        sent = False

        class _Stream:
            async def readany(self) -> bytes:
                nonlocal sent
                if sent:
                    return b""
                sent = True
                return body

        return _Stream()

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class TestV051R11Hardening:
    @pytest.mark.asyncio
    async def test_historical_alias_cannot_displace_live_plate_owner(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H1: Historical SQLite plate aliases never hijack a plate owned by a live vehicle."""
        deps.clear_fleet_store()
        _store.clear()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()

        # 1. SQLite historically associates 34 ABC 99 with C-467
        vehicle_cache.upsert_vehicle("C-467", plate="34 ABC 99")

        # 2. Live fleet associates 34 ABC 99 with C-466
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 ABC 99",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)

        # 3. YBS discovers C-467 without a plate via /v1/routes/500T/buses
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.routers.routes.get_route_metadata",
            AsyncMock(return_value=[{"hat_id": 500}]),
        )
        monkeypatch.setattr(
            ntcapi_client,
            "get_route_buses_ybs",
            AsyncMock(
                return_value=[
                    BusPosition(
                        kapino="C-467",
                        plate=None,
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:00:10",
                        route_code="500T",
                    )
                ]
            ),
        )

        client = TestClient(app)
        route_resp = client.get("/v1/routes/500T/buses")
        assert route_resp.status_code == 200
        route_buses = route_resp.json()
        assert len(route_buses) == 1
        assert route_buses[0]["kapino"] == "C-467"
        assert route_buses[0]["plate"] is None

        # Direct historical fallback attempt must also be rejected
        assert deps.record_plate_mapping("C-467", "34 ABC 99", is_historical=True) is None

        # 4. /v1/fleet/34ABC99 MUST still point to live owner C-466
        lookup = client.get("/v1/fleet/34ABC99")
        assert lookup.status_code == 200
        assert lookup.json()["kapino"] == "C-466"

        # Survives another full poll containing both vehicles
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 ABC 99",
                    latitude=41.011,
                    longitude=29.011,
                    last_seen="10:01:00",
                    route_code="500T",
                ),
                BusPosition(
                    kapino="C-467",
                    plate=None,
                    latitude=41.021,
                    longitude=29.021,
                    last_seen="10:01:00",
                    route_code="500T",
                ),
            ],
            is_full_snapshot=True,
        )
        bus, canonical = deps.find_bus_in_fleet("34ABC99")
        assert bus is not None and canonical == "C-466"

        # Reverse order: historical alias installed first, then live owner takes the plate
        deps.clear_fleet_store()
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate=None,
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        assert deps.record_plate_mapping("C-467", "34 ABC 99", is_historical=True) == "34 ABC 99"
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 ABC 99",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:05",
                    route_code="500T",
                ),
                BusPosition(
                    kapino="C-467",
                    plate=None,
                    latitude=41.021,
                    longitude=29.021,
                    last_seen="10:00:05",
                    route_code="500T",
                ),
            ],
            is_full_snapshot=True,
        )
        bus2, canonical2 = deps.find_bus_in_fleet("34ABC99")
        assert bus2 is not None and canonical2 == "C-466"
        assert deps._fleet["C-467"]["plate"] is None

    @pytest.mark.asyncio
    async def test_newer_plate_survives_older_position_update(self) -> None:
        """H2: Independent plate ordering accepts demonstrably newer plates while keeping newer positions."""
        deps.clear_fleet_store()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()

        # 1. Existing live plate 34 OLD 01 at 10:00:00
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
        await deps.flush_plate_writes(timeout=3.0)
        gen_before = deps.get_fleet_generation()
        rev_before = deps.get_plate_mapping_revision()

        # 2. YBS publishes newer position without a plate at 10:00:30
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate=None,
                    latitude=41.03,
                    longitude=29.03,
                    last_seen="10:00:30",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
            expected_gen=gen_before,
            expected_plate_rev=rev_before,
        )
        assert deps._fleet["C-466"]["latitude"] == 41.03
        assert deps._fleet["C-466"]["plate"] == "34 OLD 01"

        # 3. Delayed full poll delivers 34 NEW 02 at 10:00:20 (older than 10:00:30 pos, newer than 10:00:00 plate)
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 NEW 02",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:00:20",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
            expected_gen=gen_before,
            expected_plate_rev=rev_before,
        )
        await deps.flush_plate_writes(timeout=3.0)

        assert deps._fleet["C-466"]["latitude"] == 41.03
        assert deps._fleet["C-466"]["last_seen"] == "10:00:30"
        assert deps._fleet["C-466"]["plate"] == "34 NEW 02"
        assert "34NEW02" in deps._plate_fleet
        assert "34OLD01" not in deps._plate_fleet
        veh = vehicle_cache.get_vehicle("C-466")
        assert veh is not None and veh["plate"] == "34 NEW 02"

        # 4. Concurrent arrival lookup with strictly newer plate ts (10:00:25) after position gen advanced
        accepted = deps.record_plate_mapping(
            "C-466",
            "34 NEW 03",
            expected_gen=gen_before,
            expected_plate_rev=rev_before,
            observation_ts="10:00:25",
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert accepted == "34 NEW 03"
        assert deps._fleet["C-466"]["latitude"] == 41.03
        assert deps._fleet["C-466"]["plate"] == "34 NEW 03"
        veh2 = vehicle_cache.get_vehicle("C-466")
        assert veh2 is not None and veh2["plate"] == "34 NEW 03"

        # Older arrival lookup (10:00:15 < 10:00:25) MUST still be rejected
        rejected = deps.record_plate_mapping(
            "C-466",
            "34 STALE 99",
            expected_gen=gen_before,
            expected_plate_rev=rev_before,
            observation_ts="10:00:15",
        )
        assert rejected == "34 NEW 03"
        assert deps._fleet["C-466"]["plate"] == "34 NEW 03"

    def test_time_only_fleet_recovers_after_sixteen_hour_gap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H3: Time-only fleet and plate timestamps recover after prolonged outages while keeping midnight rollover."""
        deps.clear_fleet_store()
        clock = [10_000.0]
        monkeypatch.setattr(deps.time, "monotonic", lambda: clock[0])

        # Initial observation at 06:00:00
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 OLD 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="06:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        assert deps._fleet["C-466"]["last_seen"] == "06:00:00"

        # Simulate a 16-hour outage -> 22:00:00, 23:00:00, 02:00:00, 05:00:00 MUST all be accepted
        steps = [
            (16 * 3600.0, "22:00:00", 41.02, "15F", "34 NEW 02"),
            (17 * 3600.0, "23:00:00", 41.03, "15F", "34 NEW 03"),
            (20 * 3600.0, "02:00:00", 41.04, "14M", "34 NEW 04"),
            (23 * 3600.0, "05:00:00", 41.05, "14M", "34 NEW 05"),
        ]
        for offset_sec, ts, lat, rc, plate in steps:
            clock[0] = 10_000.0 + offset_sec
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate=plate,
                        latitude=lat,
                        longitude=29.05,
                        last_seen=ts,
                        route_code=rc,
                    )
                ],
                is_full_snapshot=True,
            )
            assert deps._fleet["C-466"]["last_seen"] == ts
            assert deps._fleet["C-466"]["latitude"] == lat
            assert deps._fleet["C-466"]["route_code"] == rc
            assert deps._fleet["C-466"]["plate"] == plate

        # Direct 23-hour jump without intermediate polls (06:00:00 -> 05:00:00 next day)
        deps.clear_fleet_store()
        clock[0] = 20_000.0
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 DAY 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="06:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        clock[0] = 20_000.0 + 23 * 3600.0
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 DAY 02",
                    latitude=41.09,
                    longitude=29.09,
                    last_seen="05:00:00",
                    route_code="15F",
                )
            ],
            is_full_snapshot=True,
        )
        assert deps._fleet["C-466"]["last_seen"] == "05:00:00"
        assert deps._fleet["C-466"]["plate"] == "34 DAY 02"

        # Short-interval midnight rollover protection MUST remain intact (00:01 rejects delayed 23:59)
        deps.clear_fleet_store()
        clock[0] = 30_000.0
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 MID 01",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="00:01:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        clock[0] = 30_030.0  # 30s later
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 OLD 99",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="23:59:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        assert deps._fleet["C-466"]["last_seen"] == "00:01:00"
        assert deps._fleet["C-466"]["plate"] == "34 MID 01"

    @pytest.mark.asyncio
    async def test_arac_persistence_does_not_override_with_historical_plate(self) -> None:
        """M1: Historical fallback plates do not override ARAC plates; genuine live plates still do."""
        deps.clear_fleet_store()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()

        # Install a historical fallback plate for C-466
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
        assert deps.record_plate_mapping("C-466", "34 OLD 01", is_historical=True) == "34 OLD 01"
        assert "C466" in deps._known_plate_is_historical

        # ARAC supplies newer plate + hash -> MUST write ARAC's 34 NEW 02, not historical 34 OLD 01
        await deps.persist_arac_vehicles_batch(
            [{"doorNumber": "C-466", "plate": "34 NEW 02", "value": "hash-new-1"}]
        )
        veh = vehicle_cache.get_vehicle("C-466")
        assert veh is not None
        assert veh["plate"] == "34 NEW 02"
        assert veh["hash_value"] == "hash-new-1"

        # Now install a genuine LIVE plate -> ARAC stale plate MUST NOT overwrite it, while hash updates
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 LIVE 03",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:01:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        await deps.persist_arac_vehicles_batch(
            [{"doorNumber": "C-466", "plate": "34 STALE 00", "value": "hash-new-2"}]
        )
        veh2 = vehicle_cache.get_vehicle("C-466")
        assert veh2 is not None
        assert veh2["plate"] == "34 LIVE 03"
        assert veh2["hash_value"] == "hash-new-2"

    def test_arrival_scalar_overflow_preserves_valid_siblings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2: Huge ints, dict/list route/time scalars, and dual-zero items never crash or poison cache."""
        _store.clear()
        deps.clear_fleet_store()
        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.routers.stops.get_plates_by_kapinos_async",
            AsyncMock(return_value={}),
        )

        # Case 1: Mixed malformed items + 1 valid sibling -> valid sibling survives cleanly
        monkeypatch.setattr(
            ntcapi_client,
            "_call_service",
            AsyncMock(
                return_value=[
                    {"hatkodu": 10**350, "saat": "10:11", "dakika": 1},
                    {"hatkodu": "15F", "saat": 10**350, "dakika": 2},
                    {"hatkodu": {"bad": 1}, "saat": "10:12", "dakika": 3},
                    {"hatkodu": "14M", "saat": ["10:13"], "dakika": 4},
                    {"hatkodu": 0, "saat": 0, "dakika": 5},
                    {
                        "hatkodu": "500T",
                        "hatadi": "TUZLA",
                        "dakika": 6,
                        "saat": "10:16",
                        "kapino": "C-466",
                        "son_konum_saati": "10:10:00",
                    },
                ]
            ),
        )

        client = TestClient(app)
        r1 = client.get("/v1/stops/225652/arrivals")
        assert r1.status_code == 200
        body = r1.json()
        assert len(body) == 1
        assert body[0]["route_code"] == "500T"
        assert body[0]["eta_raw"] == "10:16"

        # Case 2: Only dual-zero record + HTML fallback down -> 502, nothing cached
        _store.clear()
        monkeypatch.setattr(
            ntcapi_client,
            "_call_service",
            AsyncMock(return_value=[{"hatkodu": 0, "saat": 0}]),
        )
        monkeypatch.setattr(
            IettClient,
            "get_stop_arrivals",
            AsyncMock(side_effect=IettApiError("html down")),
        )
        r2 = client.get("/v1/stops/225652/arrivals")
        assert r2.status_code == 502
        assert "stops:arrivals:225652" not in _store

    @pytest.mark.asyncio
    async def test_invalid_soap_wire_bytes_preserve_snapshot(self) -> None:
        """M3: Invalid UTF-8 wire bytes in SOAP and HTML raise IettApiError and preserve healthy fleet."""
        deps.clear_fleet_store()
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 GOOD 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )

        # Invalid UTF-8 byte in SOAP body -> strict decode fails instead of producing U+FFFD
        bad_soap = (
            b'<?xml version="1.0" encoding="utf-8"?>'
            b"<soap:Envelope xmlns:soap='http://schemas.xmlsoap.org/soap/envelope/'>"
            b"<soap:Body><GetFiloAracKonum_jsonResponse xmlns='http://tempuri.org/'>"
            b'<GetFiloAracKonum_jsonResult>[{"KapiNo":"C-4\xff66","Enlem":"41.02","Boylam":"29.02","Saat":"10:01:00"}]</GetFiloAracKonum_jsonResult>'
            b"</GetFiloAracKonum_jsonResponse></soap:Body></soap:Envelope>"
        )
        fake_session = MagicMock()
        fake_session.post = MagicMock(return_value=_FakeBinaryResponse(bad_soap))
        fake_session.get = MagicMock(
            return_value=_FakeBinaryResponse(b"<div><span>5\xffT</span></div>")
        )

        with patch.object(settings, "soap_proxy_urls", ""):
            with pytest.raises(UnicodeDecodeError):
                await soap_router._read_response(_FakeBinaryResponse(bad_soap))  # type: ignore[arg-type]

            client = IettClient(fake_session)
            with pytest.raises(IettApiError):
                await client.get_all_buses()

            with pytest.raises(IettApiError):
                await client._get_text("https://iett.istanbul/tr/RouteStation/GetStationInfo")

        # Healthy fleet snapshot MUST remain intact
        assert list(deps._fleet.keys()) == ["C-466"]
        assert deps._fleet["C-466"]["plate"] == "34 GOOD 01"

    @pytest.mark.asyncio
    async def test_cancelled_health_reads_drain_before_sqlite_close(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M4: Cancelled /health diagnostics are tracked and drained before SQLite closes."""
        vehicle_cache.reopen_connection()
        stop_cache.reopen_connection()
        deps.reopen_plate_writes()
        deps.reopen_stop_writes()

        v_entered = threading.Event()
        s_entered = threading.Event()
        release = threading.Event()
        errors: list[Exception] = []

        real_v_info = vehicle_cache.get_cache_info
        real_s_info = stop_cache.get_cache_info

        def blocked_v_info() -> dict[str, Any]:
            # Acquire connection/state first, then wait across shutdown
            v_entered.set()
            release.wait(timeout=5.0)
            try:
                return real_v_info()
            except Exception as exc:
                errors.append(exc)
                raise

        def blocked_s_info() -> dict[str, Any]:
            s_entered.set()
            release.wait(timeout=5.0)
            try:
                return real_s_info()
            except Exception as exc:
                errors.append(exc)
                raise

        monkeypatch.setattr(vehicle_cache, "get_cache_info", blocked_v_info)
        monkeypatch.setattr(stop_cache, "get_cache_info", blocked_s_info)

        from starlette.requests import Request  # noqa: PLC0415

        fake_req = Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/health",
                "raw_path": b"/health",
                "query_string": b"",
                "headers": [],
                "client": ("127.0.0.1", 12345),
                "server": ("testserver", 80),
                "app": app,
            }
        )

        health_task = asyncio.create_task(health(fake_req))
        try:
            # Wait until both executor workers have entered
            for _ in range(100):
                if v_entered.is_set() and s_entered.is_set():
                    break
                await asyncio.sleep(0.01)
            assert v_entered.is_set() and s_entered.is_set()

            # Cancel /health while workers are blocked
            health_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await health_task

            # Begin shutdown drain; it MUST wait for both blocked diagnostic workers
            async def _drain_all() -> None:
                await asyncio.gather(
                    deps.shutdown_plate_writes(timeout=3.0),
                    deps.shutdown_stop_writes(timeout=3.0),
                )

            shutdown_task = asyncio.create_task(_drain_all())
            await asyncio.sleep(0.05)
            assert not shutdown_task.done(), "Shutdown finished before diagnostic workers drained"

            # Release workers -> they must complete cleanly BEFORE SQLite connections are closed
            release.set()
            await shutdown_task
            await asyncio.to_thread(vehicle_cache.close_connection, disallow_reopen=True)
            await asyncio.to_thread(stop_cache.close_connection, disallow_reopen=True)
            assert errors == []
        finally:
            release.set()
            if not health_task.done():
                health_task.cancel()
            vehicle_cache.reopen_connection()
            stop_cache.reopen_connection()
            deps.reopen_plate_writes()
            deps.reopen_stop_writes()

    @pytest.mark.asyncio
    async def test_fractional_ybs_sequences_rejected_preserving_integral_strings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M5: Fractional/out-of-range YBS stop sequences become None; integral strings like '2.0' parse."""
        monkeypatch.setattr(
            ntcapi_client,
            "_call_service",
            AsyncMock(
                return_value=[
                    {
                        "K_ARAC_KAPINUMARASI": "C-101",
                        "ENLEM": 41.01,
                        "BOYLAM": 29.01,
                        "H_GOREV_DURAK_GECIS_SIRANO": "4.9",
                        "SISTEMSAATI": "10:00:00",
                    },
                    {
                        "K_ARAC_KAPINUMARASI": "C-102",
                        "ENLEM": 41.02,
                        "BOYLAM": 29.02,
                        "H_GOREV_DURAK_GECIS_SIRANO": -0.5,
                        "SISTEMSAATI": "10:00:00",
                    },
                    {
                        "K_ARAC_KAPINUMARASI": "C-103",
                        "ENLEM": 41.03,
                        "BOYLAM": 29.03,
                        "H_GOREV_DURAK_GECIS_SIRANO": "100000.9",
                        "SISTEMSAATI": "10:00:00",
                    },
                    {
                        "K_ARAC_KAPINUMARASI": "C-104",
                        "ENLEM": 41.04,
                        "BOYLAM": 29.04,
                        "H_GOREV_DURAK_GECIS_SIRANO": "2.0",
                        "SISTEMSAATI": "10:00:00",
                    },
                    {
                        "K_ARAC_KAPINUMARASI": "C-105",
                        "ENLEM": 41.05,
                        "BOYLAM": 29.05,
                        "H_GOREV_DURAK_GECIS_SIRANO": 100000,
                        "SISTEMSAATI": "10:00:00",
                    },
                    {
                        "K_ARAC_KAPINUMARASI": "C-106",
                        "ENLEM": 41.06,
                        "BOYLAM": 29.06,
                        "H_GOREV_DURAK_GECIS_SIRANO": 100001,
                        "SISTEMSAATI": "10:00:00",
                    },
                ]
            ),
        )

        buses = await ntcapi_client.get_route_buses_ybs(500, "500T", MagicMock())
        by_k = {b.kapino: b.stop_sequence for b in buses}
        assert by_k == {
            "C-101": None,
            "C-102": None,
            "C-103": None,
            "C-104": 2,
            "C-105": 100000,
            "C-106": None,
        }

    def test_stop_cache_defaults_to_memory_in_tests(self) -> None:
        """M6: Test harness isolates both vehicle and stop SQLite caches in memory by default."""
        assert settings.vehicle_cache_path == ":memory:"
        assert settings.stop_cache_path == ":memory:"
        info = stop_cache.get_cache_info()
        assert info["backend"] == "memory"
