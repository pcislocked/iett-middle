"""Deterministic Round 10 Astra hardening tests for iett-middle v0.5.1."""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aioresponses import aioresponses
from fastapi.testclient import TestClient

from app import deps
from app.config import settings
from app.main import app
from app.models.bus import BusPosition
from app.services import cache, iett_parser, ntcapi_client, traffic, vehicle_cache
from app.services.iett_client import IettApiError
from app.services.mobiett_client import MobiettClient
from app.utils.http import read_bounded_json

# ---------------------------------------------------------------------------
# H1 — Historical SQLite plates never suppress genuine live plate observations
# ---------------------------------------------------------------------------


async def test_live_poll_supersedes_concurrent_sqlite_fallback(tmp_path) -> None:
    from app.services.fleet_poller import refresh_fleet_once

    db_path = tmp_path / "vehicles_r10_h1.db"
    vehicle_cache.reopen_connection()
    vehicle_cache.close_connection()
    deps.clear_fleet_store()
    deps.reopen_plate_writes()

    poll_started = asyncio.Event()
    resume_poll = asyncio.Event()

    async def slow_get_all_buses() -> list[BusPosition]:
        poll_started.set()
        await resume_poll.wait()
        return [
            BusPosition(
                kapino="C-466",
                plate="34 NEW 02",
                route_code="500T",
                latitude=41.03,
                longitude=29.02,
                last_seen="10:00:40",
            )
        ]

    mock_client = MagicMock()
    mock_client.get_all_buses = AsyncMock(side_effect=slow_get_all_buses)

    try:
        with (
            patch.object(settings, "vehicle_cache_path", str(db_path)),
            patch("app.deps.get_session", return_value=MagicMock()),
            patch("app.services.iett_client.IettClient", return_value=mock_client),
        ):
            # Seed SQLite with historical plate 34 OLD 01
            vehicle_cache.upsert_vehicles_batch(
                [{"door_number": "C-466", "plate": "34 OLD 01"}]
            )

            # 1. Start full poll (captures plate_rev_before=0)
            poll_task = asyncio.create_task(refresh_fleet_once())
            await asyncio.wait_for(poll_started.wait(), timeout=2.0)

            # 2. YBS publishes position at 10:00:30 and retrieves historical 34 OLD 01 from SQLite
            ybs_bus = BusPosition(
                kapino="C-466",
                route_code="500T",
                plate=None,
                latitude=41.02,
                longitude=29.01,
                last_seen="10:00:30",
            )
            cache._store.clear()
            with (
                patch("app.routers.routes.get_session", return_value=MagicMock()),
                patch(
                    "app.routers.routes.get_route_metadata",
                    new=AsyncMock(return_value=[{"hat_id": 123}]),
                ),
                patch(
                    "app.routers.routes.ntcapi_client.get_route_buses_ybs",
                    new=AsyncMock(return_value=[ybs_bus]),
                ),
            ):
                client = TestClient(app)
                r = client.get("/v1/routes/500T/buses")
            assert r.status_code == 200
            assert deps._fleet["C-466"]["plate"] == "34 OLD 01"
            assert "C466" in deps._known_plate_is_historical

            # 3. Full poll completes with genuine live plate 34 NEW 02 at 10:00:40
            resume_poll.set()
            await asyncio.wait_for(poll_task, timeout=2.0)
            await deps.flush_plate_writes()

            assert deps._fleet["C-466"]["plate"] == "34 NEW 02"
            assert deps._fleet["C-466"]["last_seen"] == "10:00:40"
            assert "C466" not in deps._known_plate_is_historical
            assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") == "34 NEW 02"

            # 4. Accepting a different timestamp-less live plate clears obsolete observation timestamp
            deps.record_plate_mapping("C-466", "34 LIVE 03", observation_ts=None)
            assert deps._fleet["C-466"]["plate"] == "34 LIVE 03"
            assert "C466" not in deps._known_plate_obs_ts
    finally:
        await deps.shutdown_plate_writes()
        vehicle_cache.close_connection()
        vehicle_cache.reopen_connection()
        deps.reopen_plate_writes()
        deps.clear_fleet_store()


# ---------------------------------------------------------------------------
# H2 — Delayed full polls preserve newer partial updates and added vehicles
# ---------------------------------------------------------------------------


def test_delayed_full_poll_preserves_newer_partial_membership() -> None:
    deps.clear_fleet_store()
    try:
        # Initial fleet: C-466 on 500T
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    route_code="500T",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                )
            ],
            is_full_snapshot=True,
        )
        full_poll_gen = deps.get_fleet_generation()
        full_poll_plate_rev = deps.get_plate_mapping_revision()

        # While full poll is pending, YBS moves C-466 to 14M and discovers C-467 on 14M
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    route_code="14M",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:00:20",
                ),
                BusPosition(
                    kapino="C-467",
                    route_code="14M",
                    latitude=41.03,
                    longitude=29.03,
                    last_seen="10:00:20",
                ),
            ],
            is_full_snapshot=False,
            expected_gen=full_poll_gen,
        )

        # Delayed timestamp-less full poll returns old C-466 on 500T and omits C-467
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    route_code="500T",
                    latitude=41.00,
                    longitude=29.00,
                    last_seen="",
                )
            ],
            is_full_snapshot=True,
            expected_gen=full_poll_gen,
            expected_plate_rev=full_poll_plate_rev,
        )

        # C-466 stays on 14M and newly added C-467 is preserved!
        assert deps._fleet["C-466"]["route_code"] == "14M"
        assert deps._fleet["C-466"]["latitude"] == 41.02
        assert "C-467" in deps._fleet
        assert deps._clean_fleet.get("C467") is not None
    finally:
        deps.clear_fleet_store()


# ---------------------------------------------------------------------------
# M1 — Non-ASCII superscript digits in timestamp never abort fleet update
# ---------------------------------------------------------------------------


def test_nondecimal_timestamp_never_aborts_snapshot() -> None:
    deps.clear_fleet_store()
    try:
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                ),
                BusPosition(
                    kapino="C-467",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:00:00",
                ),
            ],
            is_full_snapshot=True,
        )
        # Superscript '²²:00:00' passes str.isdigit() in Python but must not raise ValueError
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    latitude=41.05,
                    longitude=29.05,
                    last_seen="²²:00:00",
                ),
                BusPosition(
                    kapino="C-467",
                    latitude=41.06,
                    longitude=29.06,
                    last_seen="10:01:00",
                ),
            ],
            is_full_snapshot=True,
        )
        assert deps._fleet["C-467"]["latitude"] == 41.06
        assert deps._fleet["C-466"]["latitude"] == 41.05
    finally:
        deps.clear_fleet_store()


# ---------------------------------------------------------------------------
# M2 & M3 — Malformed numeric rows, empty spans, and mixed error records
# ---------------------------------------------------------------------------


async def test_malformed_numeric_rows_preserve_valid_siblings() -> None:
    huge_digits = "9" * 4500

    # 1. HTML arrivals with 4,500-digit ETA + empty row + valid sibling
    html_arrivals = f"""
    <div class="line-list">
      <div class="line-item"><div class="content">
        <span>BAD1</span><p>DEST <b>{huge_digits} dk</b></p>
      </div></div>
      <div class="line-item"><div class="content">
        <span>   </span><p>EMPTY <b>   </b></p>
      </div></div>
      <div class="line-item"><div class="content">
        <span>500T</span><p>TUZLA <b>4 dk</b></p>
      </div></div>
    </div>
    """
    parsed_arrivals = iett_parser.parse_stop_arrivals_html(html_arrivals, strict=True)
    assert len(parsed_arrivals) == 1
    assert parsed_arrivals[0].route_code == "500T"
    assert parsed_arrivals[0].eta_minutes == 4

    # 2. HTML route stops with 4,500-digit sequence + valid sibling
    html_stops = f"""
    <div class="col-md-6">
      <div class="line-pass-header">KADIKÖY KALKIŞ</div>
      <div class="line-pass-item"><a href="?dkod=100001">x</a><p>{huge_digits}. BAD STOP</p></div>
      <div class="line-pass-item"><a href="?dkod=225652">x</a><p>1. KADIKÖY</p></div>
    </div>
    """
    parsed_stops = iett_parser.parse_route_stops_html(html_stops, "500T", strict=True)
    assert len(parsed_stops) == 1
    assert parsed_stops[0]["stop_code"] == "225652"
    assert parsed_stops[0]["sequence"] == 1

    # 3. YBS route buses with stop sequence 1e999 (float('inf')) preserves sibling bus
    ybs_payload = [
        {
            "K_ARAC_KAPINUMARASI": "C-466",
            "ENLEM": 41.02,
            "BOYLAM": 29.01,
            "H_GOREV_DURAK_GECIS_SIRANO": float("inf"),
            "SISTEMSAATI": "10:00:00",
        },
        {
            "K_ARAC_KAPINUMARASI": "C-467",
            "ENLEM": 41.03,
            "BOYLAM": 29.02,
            "H_GOREV_DURAK_GECIS_SIRANO": 5,
            "SISTEMSAATI": "10:00:01",
        },
    ]
    with patch(
        "app.services.ntcapi_client._call_service",
        new=AsyncMock(return_value=ybs_payload),
    ):
        buses = await ntcapi_client.get_route_buses_ybs(123, "500T", MagicMock())
    assert len(buses) == 2
    by_k = {b.kapino: b for b in buses}
    assert by_k["C-466"].stop_sequence is None
    assert by_k["C-467"].stop_sequence == 5

    # 4. Mixed NTCAPI arrivals: whitespace/dict/error siblings skipped while valid sibling preserved
    mixed_arrivals = [
        {"hatkodu": "   ", "saat": "   "},
        {"hatkodu": {"nested": "bad"}, "saat": "   "},
        {"error": "bad-record"},
        {"hatkodu": "15F", "saat": "10:05", "dakika": 5, "kapino": "C-467"},
    ]
    with patch(
        "app.services.ntcapi_client._call_service",
        new=AsyncMock(return_value=mixed_arrivals),
    ):
        valid_arrivals = await ntcapi_client.get_stop_arrivals("225652", MagicMock())
    assert len(valid_arrivals) == 1
    assert valid_arrivals[0]["hatkodu"] == "15F"


# ---------------------------------------------------------------------------
# M4 — Cancelled background SQLite read cannot reopen database after shutdown
# ---------------------------------------------------------------------------


async def test_cancelled_arrival_read_cannot_reopen_database(tmp_path) -> None:
    db_path = tmp_path / "vehicles_r10_m4.db"
    vehicle_cache.reopen_connection()
    vehicle_cache.close_connection()
    deps.clear_fleet_store()
    deps.reopen_plate_writes()

    read_entered = threading.Event()
    release_read = threading.Event()
    real_get_batch = vehicle_cache.get_vehicles_by_clean_kapinos

    def slow_read(clean_kapinos: list[str]) -> dict:
        read_entered.set()
        release_read.wait(timeout=3.0)
        return real_get_batch(clean_kapinos)

    try:
        with (
            patch.object(settings, "vehicle_cache_path", str(db_path)),
            patch.object(vehicle_cache, "get_vehicles_by_clean_kapinos", side_effect=slow_read),
        ):
            bg_task = asyncio.create_task(deps.get_plates_by_kapinos_async(["C-466"]))
            await asyncio.to_thread(read_entered.wait, 2.0)

            # Cancel background arrival task while its SQLite worker thread is blocked
            bg_task.cancel()
            try:
                await bg_task
            except asyncio.CancelledError:
                pass

            # Shutdown awaits tracked background reads BEFORE closing SQLite
            shutdown_task = asyncio.create_task(deps.shutdown_plate_writes())
            await asyncio.sleep(0.02)
            assert not shutdown_task.done()

            release_read.set()
            await asyncio.wait_for(shutdown_task, timeout=2.0)
            await asyncio.to_thread(vehicle_cache.close_connection, disallow_reopen=True)

            assert vehicle_cache._initialized is False
            assert len(vehicle_cache._all_conns) == 0

            # Even a stray late call after shutdown cannot reopen the closed SQLite DB
            try:
                vehicle_cache.get_db_connection()
                raise AssertionError("Expected RuntimeError when DB is closed")
            except RuntimeError:
                pass
            assert vehicle_cache._initialized is False
            assert len(vehicle_cache._all_conns) == 0
    finally:
        release_read.set()
        vehicle_cache.reopen_connection()
        await deps.shutdown_plate_writes()
        vehicle_cache.close_connection()
        deps.reopen_plate_writes()
        deps.clear_fleet_store()


# ---------------------------------------------------------------------------
# M5 & M6 — Strict wire UTF-8 decoding & explicit false-equivalent success
# ---------------------------------------------------------------------------


async def test_invalid_wire_encoding_and_false_success_are_uncached() -> None:
    # Part A (M5): read_bounded_json rejects invalid UTF-8 bytes strictly (no U+FFFD replacement)
    class FakeContent:
        def __init__(self, payload: bytes) -> None:
            self._chunks = [payload]

        async def readany(self) -> bytes:
            return self._chunks.pop(0) if self._chunks else b""

    class FakeResp:
        content_length = None
        charset = "utf-8"

        def __init__(self, payload: bytes) -> None:
            self.content = FakeContent(payload)

    try:
        await read_bounded_json(FakeResp(b'{"kapino":"C-\xff466"}'))
        raise AssertionError("Expected UnicodeDecodeError on invalid UTF-8 wire bytes")
    except UnicodeDecodeError:
        pass

    # TrafficClient rejects invalid UTF-8 bytes as IettApiError
    traffic.reset_traffic_throttle()
    with patch.object(settings, "soap_proxy_urls", ""):
        async with aiohttp.ClientSession() as session:
            with aioresponses() as m:
                m.get(
                    f"{settings.trafik_base}/SegmentData",
                    body=b'[{"I":1,"S":50,"T":"2026-\xff01-01"}]',
                    status=200,
                )
                tc = traffic.TrafficClient(session)
                try:
                    await tc.get_traffic_segments()
                    raise AssertionError("Expected IettApiError on invalid UTF-8 wire bytes")
                except IettApiError:
                    pass

    # Part B (M6): Mobiett {"success": 0} and {"success": "false"} with empty SOAP return uncached 502
    for bad_success in (0, 0.0, "false", "0"):
        cache._store.clear()
        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch(
                "app.services.iett_client.IettClient.get_announcements",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "app.routers.stops.get_routes_at_stop",
                new=AsyncMock(return_value={"500T"}),
            ),
            patch.object(
                MobiettClient,
                "_post_service",
                new=AsyncMock(return_value={"225652": {"success": bad_success, "duyuru": []}}),
            ),
        ):
            client = TestClient(app)
            resp = client.get("/v1/stops/225652/announcements")
        assert resp.status_code == 502, f"Expected 502 for success={bad_success!r}, got {resp.status_code}"
        assert cache._store.get("stops:announcements:225652") is None

    # Control: legitimate {"success": 1, "duyuru": []} returns HTTP 200 []
    cache._store.clear()
    with (
        patch("app.routers.stops.get_session", return_value=MagicMock()),
        patch("app.routers.routes.get_session", return_value=MagicMock()),
        patch(
            "app.services.iett_client.IettClient.get_announcements",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "app.routers.stops.get_routes_at_stop",
            new=AsyncMock(return_value={"500T"}),
        ),
        patch.object(
            MobiettClient,
            "_post_service",
            new=AsyncMock(return_value={"225652": {"success": 1, "duyuru": []}}),
        ),
    ):
        client = TestClient(app)
        resp_ok = client.get("/v1/stops/225652/announcements")
    assert resp_ok.status_code == 200
    assert resp_ok.json() == []
