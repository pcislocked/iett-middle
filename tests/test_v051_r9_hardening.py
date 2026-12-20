"""Deterministic Round 9 Astra hardening tests for iett-middle v0.5.1."""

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
from app.services import cache, stop_cache, stop_indexer, traffic, vehicle_cache
from app.services.soap_router import SoapRouteManager

# ---------------------------------------------------------------------------
# H1 — Duplicate fleet observations preserve plate observation timestamps
# ---------------------------------------------------------------------------


async def test_duplicate_plate_keeps_original_observation_timestamp(tmp_path) -> None:
    db_path = tmp_path / "vehicles_r9_h1.db"
    vehicle_cache.close_connection()
    deps.clear_fleet_store()
    deps.reopen_plate_writes()
    try:
        with patch.object(settings, "vehicle_cache_path", str(db_path)):
            # Establish C-466 with accepted newer plate 34 NEW 02 at 10:00:30
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 NEW 02",
                        latitude=41.02,
                        longitude=29.01,
                        last_seen="10:00:30",
                    )
                ],
                is_full_snapshot=True,
            )
            await deps.flush_plate_writes()
            assert deps._fleet["C-466"]["plate"] == "34 NEW 02"

            older_dup = BusPosition(
                kapino="C-466",
                plate="34 OLD 01",
                latitude=41.01,
                longitude=29.00,
                last_seen="10:00:10",
            )
            newer_no_plate = BusPosition(
                kapino="C-466",
                plate=None,
                latitude=41.03,
                longitude=29.02,
                last_seen="10:00:40",
            )

            # Ordering 1: older duplicate with stale plate BEFORE newer position without plate
            deps.update_fleet([older_dup, newer_no_plate], is_full_snapshot=True)
            await deps.flush_plate_writes()
            assert deps._fleet["C-466"]["plate"] == "34 NEW 02"
            assert deps._fleet["C-466"]["latitude"] == 41.03
            assert deps._plate_fleet.get("34NEW02") is not None
            assert deps._plate_fleet.get("34OLD01") is None
            assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") == "34 NEW 02"
            assert deps._known_plate_obs_ts.get("C466") == "10:00:30"

            # Ordering 2: newer position without plate BEFORE older duplicate with stale plate
            newer_no_plate_2 = BusPosition(
                kapino="C-466",
                plate=None,
                latitude=41.04,
                longitude=29.03,
                last_seen="10:00:50",
            )
            deps.update_fleet([newer_no_plate_2, older_dup], is_full_snapshot=True)
            await deps.flush_plate_writes()
            assert deps._fleet["C-466"]["plate"] == "34 NEW 02"
            assert deps._fleet["C-466"]["latitude"] == 41.04
            assert deps._plate_fleet.get("34OLD01") is None
            assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") == "34 NEW 02"
            assert deps._known_plate_obs_ts.get("C466") == "10:00:30"

            # Routes SQLite fallback enrichment must not overwrite accepted newer plate or stamp newer ts
            cache._store.clear()
            ybs_bus = BusPosition(
                kapino="C-466",
                route_code="500T",
                plate=None,
                latitude=41.05,
                longitude=29.04,
                last_seen="10:01:00",
            )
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
                patch(
                    "app.deps.get_plates_by_kapinos_async",
                    new=AsyncMock(return_value={"C-466": "34 OLD 01"}),
                ),
            ):
                client = TestClient(app)
                resp = client.get("/v1/routes/500T/buses")
            assert resp.status_code == 200
            body = resp.json()
            assert len(body) == 1
            assert body[0]["plate"] == "34 NEW 02"
            assert deps._fleet["C-466"]["plate"] == "34 NEW 02"
            assert deps._known_plate_obs_ts.get("C466") == "10:00:30"
    finally:
        await deps.shutdown_plate_writes()
        vehicle_cache.close_connection()
        deps.reopen_plate_writes()
        deps.clear_fleet_store()


# ---------------------------------------------------------------------------
# H2 — Timestamp-less fleet polls honor captured plate revision
# ---------------------------------------------------------------------------


async def test_timestamp_less_poll_cannot_overwrite_concurrent_plate(tmp_path) -> None:
    from app.services.fleet_poller import refresh_fleet_once

    db_path = tmp_path / "vehicles_r9_h2.db"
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
                plate="34 OLD 01",
                latitude=41.025,
                longitude=29.015,
                last_seen="",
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
            # Seed initial vehicle with no plate yet
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate=None,
                        latitude=41.02,
                        longitude=29.01,
                        last_seen="10:00:00",
                    )
                ],
                is_full_snapshot=True,
            )

            poll_task = asyncio.create_task(refresh_fleet_once())
            await asyncio.wait_for(poll_started.wait(), timeout=2.0)

            # While poll is suspended, accept a newer plate via arrival lookup
            accepted = deps.record_plate_mapping(
                "C-466",
                "34 NEW 02",
                observation_ts="10:00:30",
            )
            assert accepted == "34 NEW 02"
            await deps.flush_plate_writes()

            # Resume delayed timestamp-less full poll
            resume_poll.set()
            await asyncio.wait_for(poll_task, timeout=2.0)
            await deps.flush_plate_writes()

            assert deps._fleet["C-466"]["plate"] == "34 NEW 02"
            assert deps._plate_fleet.get("34NEW02") is not None
            assert deps._plate_fleet.get("34OLD01") is None
            assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") == "34 NEW 02"
            assert deps._known_plate_obs_ts.get("C466") == "10:00:30"
    finally:
        await deps.shutdown_plate_writes()
        vehicle_cache.close_connection()
        deps.reopen_plate_writes()
        deps.clear_fleet_store()


# ---------------------------------------------------------------------------
# H3 — Non-finite amenity flags & deeply nested optional fields never HTTP 500
# ---------------------------------------------------------------------------


def test_nonfinite_amenities_preserve_valid_siblings() -> None:
    cache._store.clear()
    deps.clear_fleet_store()

    # Build a deeply nested optional field (>1200 levels) that would trigger RecursionError recursively
    deep_nested: dict = {"leaf": "ok"}
    for _ in range(1200):
        deep_nested = {"child": deep_nested}

    for amenity_field in ("usb", "wifi", "klima", "engelli"):
        cache._store.clear()
        payload = [
            {
                "hatkodu": "500T",
                "hattip": "TUZLA - CEVIZLIBAG",
                "dakika": 4,
                "saat": "10:04",
                "kapino": "C-466",
                amenity_field: float("inf"),
                "extra_nested": deep_nested,
            },
            {
                "hatkodu": "15F",
                "hattip": "BEYKOZ - KADIKOY",
                "dakika": 7,
                "saat": "10:07",
                "kapino": "C-467",
                amenity_field: 1,
            },
        ]

        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch(
                "app.services.ntcapi_client._call_service",
                new=AsyncMock(return_value=payload),
            ),
            patch(
                "app.routers.stops.get_plates_by_kapinos_async",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "app.routers.stops.ntcapi_client.get_bus_location",
                new=AsyncMock(return_value=None),
            ),
        ):
            client = TestClient(app)
            resp = client.get("/v1/stops/225652/arrivals")

        assert resp.status_code == 200, f"Failed for amenity {amenity_field}: {resp.text}"
        data = resp.json()
        assert len(data) == 2
        codes = {item["route_code"] for item in data}
        assert codes == {"500T", "15F"}


# ---------------------------------------------------------------------------
# M1 — Route reconciliation uses normalized vehicle identities
# ---------------------------------------------------------------------------


def test_route_reconciliation_uses_normalized_identity() -> None:
    deps.clear_fleet_store()
    try:
        # Fleet initially contains C-466 on 500T
        gen_before = deps.get_fleet_generation()
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    route_code="500T",
                    latitude=41.02,
                    longitude=29.01,
                    last_seen="10:00:00",
                )
            ],
            is_full_snapshot=True,
        )

        # Case-variant duplicates from route feed deduplicate to one canonical bus
        dup_buses = [
            BusPosition(
                kapino="C-466",
                route_code="500T",
                latitude=41.02,
                longitude=29.01,
                last_seen="10:00:05",
            ),
            BusPosition(
                kapino="c-466",
                route_code="500T",
                latitude=41.02,
                longitude=29.01,
                last_seen="10:00:04",
            ),
        ]
        reconciled = deps.reconcile_partial_fleet_buses(dup_buses, gen_before, route_code="500T")
        assert len(reconciled) == 1
        assert reconciled[0].kapino == "C-466"

        # Now fleet reassigns C-466 to 14M; stale lowercase c-466 MUST be excluded from 500T
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    route_code="14M",
                    latitude=41.03,
                    longitude=29.02,
                    last_seen="10:00:15",
                )
            ],
            is_full_snapshot=True,
        )
        reconciled_after = deps.reconcile_partial_fleet_buses(
            [
                BusPosition(
                    kapino="c-466",
                    route_code="500T",
                    latitude=41.02,
                    longitude=29.01,
                    last_seen="10:00:05",
                )
            ],
            gen_before,
            route_code="500T",
        )
        assert reconciled_after == []
    finally:
        deps.clear_fleet_store()


# ---------------------------------------------------------------------------
# M2 — Pending stop writes merge non-null metadata without overwriting rich fields
# ---------------------------------------------------------------------------


async def test_pending_stop_writes_merge_non_null_fields(tmp_path) -> None:
    db_path = tmp_path / "stops_r9_m2.db"
    stop_cache.close_connection()
    deps.clear_stop_store()
    deps.reopen_stop_writes()

    first_batch_entered = threading.Event()
    release_first_batch = threading.Event()
    real_upsert = stop_cache.upsert_stops_batch
    call_count = 0

    def gated_upsert(stops: list[dict]) -> bool:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            first_batch_entered.set()
            release_first_batch.wait(timeout=3.0)
        return real_upsert(stops)

    try:
        with (
            patch.object(settings, "stop_cache_path", str(db_path)),
            patch.object(stop_cache, "upsert_stops_batch", side_effect=gated_upsert),
        ):
            # Trigger worker with an unrelated stop so subsequent writes queue in _pending_stop_writes
            deps.record_stops_batch([{"stop_code": "100001", "stop_name": "GATE"}])
            await asyncio.to_thread(first_batch_entered.wait, 2.0)

            # Queue complete metadata record followed immediately by name-only sparse record
            deps.record_stops_batch(
                [
                    {
                        "stop_code": "260211",
                        "stop_name": "KAVACIK",
                        "latitude": 41.088,
                        "longitude": 29.087,
                        "ilce": "Beykoz",
                        "akilli_durak": True,
                        "fiziki_durum": "FULL KAPALI",
                    }
                ]
            )
            deps.record_stops_batch(
                [
                    {
                        "stop_code": "260211",
                        "stop_name": "KAVACIK",
                        "latitude": None,
                        "longitude": None,
                        "ilce": None,
                        "akilli_durak": None,
                        "fiziki_durum": None,
                    }
                ]
            )

            release_first_batch.set()
            await deps.flush_stop_writes()

            row = stop_cache.get_stop("260211")
            assert row is not None
            assert row["latitude"] == 41.088
            assert row["longitude"] == 29.087
            assert row["district"] == "Beykoz"
            assert row["akilli_durak"] is True
            assert row["fiziki_durum"] == "FULL KAPALI"
    finally:
        release_first_batch.set()
        await deps.shutdown_stop_writes()
        stop_cache.close_connection()
        deps.reopen_stop_writes()
        deps.clear_stop_store()


# ---------------------------------------------------------------------------
# M3 — Cancelled startup preload worker cannot reopen SQLite after shutdown
# ---------------------------------------------------------------------------


async def test_cancelled_preload_cannot_reopen_sqlite(tmp_path) -> None:
    db_path = tmp_path / "stops_r9_m3.db"
    stop_cache.close_connection()
    deps.clear_stop_store()
    deps.reopen_stop_writes()

    preload_entered = threading.Event()
    release_preload = threading.Event()
    real_get_all = stop_cache.get_all_stops

    def slow_preload() -> list[dict]:
        preload_entered.set()
        release_preload.wait(timeout=3.0)
        return real_get_all()

    try:
        with (
            patch.object(settings, "stop_cache_path", str(db_path)),
            patch.object(stop_cache, "get_all_stops", side_effect=slow_preload),
        ):
            indexer_task = asyncio.create_task(stop_indexer.index_stops_forever())
            await asyncio.to_thread(preload_entered.wait, 2.0)

            # Cancel stop_indexer while its SQLite preload worker is still blocked
            indexer_task.cancel()
            try:
                await indexer_task
            except asyncio.CancelledError:
                pass

            # Shutdown sequence awaits active preload worker BEFORE closing SQLite
            shutdown_task = asyncio.create_task(deps.shutdown_stop_writes())
            await asyncio.sleep(0.02)
            assert not shutdown_task.done()

            release_preload.set()
            await asyncio.wait_for(shutdown_task, timeout=2.0)
            await asyncio.to_thread(stop_cache.close_connection)

            # No active SQLite connections remain and DB stays closed
            assert stop_cache._initialized is False
            assert len(stop_cache._all_conns) == 0
    finally:
        release_preload.set()
        await deps.shutdown_stop_writes()
        stop_cache.close_connection()
        deps.reopen_stop_writes()
        deps.clear_stop_store()


# ---------------------------------------------------------------------------
# M4 — Unusable arrival payloads trigger HTML fallback & reject error HTML
# ---------------------------------------------------------------------------


def test_unusable_arrivals_trigger_fallback_and_reject_error_html() -> None:
    cache._store.clear()
    deps.clear_fleet_store()

    # Case 1: NTCAPI returns [{}] and HTML fallback returns 200 service-unavailable shell -> uncached 502
    with (
        patch("app.routers.stops.get_session", return_value=MagicMock()),
        patch(
            "app.services.ntcapi_client._call_service",
            new=AsyncMock(return_value=[{}]),
        ),
        patch(
            "app.services.iett_client.IettClient._get_text",
            new=AsyncMock(
                return_value="<html><body><h1>503 Service Unavailable</h1></body></html>"
            ),
        ),
    ):
        client = TestClient(app)
        resp = client.get("/v1/stops/225652/arrivals")
        assert resp.status_code == 502
        assert cache._store.get("stops:arrivals:225652") is None

    # Case 2: Legitimate empty HTML widget fragment returns 200 []
    cache._store.clear()
    with (
        patch("app.routers.stops.get_session", return_value=MagicMock()),
        patch(
            "app.services.ntcapi_client._call_service",
            new=AsyncMock(return_value=[{}]),
        ),
        patch(
            "app.services.iett_client.IettClient._get_text",
            new=AsyncMock(return_value='<div class="line-list"></div>'),
        ),
    ):
        client = TestClient(app)
        resp_empty = client.get("/v1/stops/225652/arrivals")
        assert resp_empty.status_code == 200
        assert resp_empty.json() == []


# ---------------------------------------------------------------------------
# M5 — Rejected proxy fragments do not consume traffic retry slots
# ---------------------------------------------------------------------------


async def test_rejected_proxy_fragments_do_not_consume_traffic_retry_slots() -> None:
    from app.services import soap_router as sr_mod

    fresh_router = SoapRouteManager()
    traffic._traffic_throttled_until = 0.0

    # Delimiter-split credential precedes one healthy proxy; direct fails.
    # TrafficClient must filter the 2 ambiguous fragments BEFORE attempt budgeting
    # so the VERY FIRST request immediately contacts the healthy proxy and succeeds.
    raw_proxy_cfg = "http://user:1234,pass@bad.local:8080,http://good.proxy:8080"
    used_proxies: list[str | None] = []

    with (
        patch.object(settings, "soap_proxy_urls", raw_proxy_cfg),
        patch.object(sr_mod, "soap_router", fresh_router),
    ):
        async with aiohttp.ClientSession() as session:
            with aioresponses() as m:

                def _handler(url, **kwargs):
                    px = kwargs.get("proxy")
                    used_proxies.append(str(px) if px is not None else None)
                    if px is None:
                        raise aiohttp.ClientConnectionError("direct blocked")
                    from aioresponses import CallbackResult

                    return CallbackResult(status=200, body="42")

                m.get(
                    f"{settings.trafik_base}/TrafficIndex_Sc1_Cont",
                    callback=_handler,
                    repeat=True,
                )

                tc = traffic.TrafficClient(session)
                res = await tc.get_traffic_index()

    assert res.percent == 42
    assert "http://good.proxy:8080" in used_proxies
    assert not any("bad.local" in (p or "") for p in used_proxies)
    assert not any("user:1234" in (p or "") for p in used_proxies)
