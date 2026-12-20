"""Round 16 regression hardening tests for iett-middle v0.5.1.

Covers Astra Round 16 High 1–3 and Medium 1–4:
  H1: Pending door-level clears never suppress same-vehicle valid reclaims before drain
  H2: Failed wildcard/targeted clears never erase newer committed assignments
  H3: Delayed route SQLite reads cannot restore cold collision losers
  M1: Shutdown retries newly failed displacement clears within deadline and logs unresolved clears
  M2: ARAC SQLite alias fallback revalidates live door-to-plate and plate-to-door ownership
  M3: Strict HTML validation rejects Turkish error headers, route-stop container errors, and placeholder links
  M4: Oversized active snapshots followed by membership contraction reconcile all four ownership maps
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app import deps
from app.main import app
from app.models.bus import BusPosition
from app.services import cache as cache_mod
from app.services import iett_scraper, vehicle_cache
from app.services.arac_client import AracApiError, AracClient
from app.services.iett_client import IettApiError
from app.services.iett_parser import (
    SoapPayloadError,
    parse_route_stops_html,
    parse_stop_arrivals_html,
)


class _FakeHtmlResponse:
    def __init__(self, text: str, status: int = 200) -> None:
        self.status = status
        self._raw = text.encode("utf-8")
        self.headers = {"content-type": "text/html; charset=utf-8"}

        class _Stream:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload
                self._sent = False

            async def readany(self) -> bytes:
                if self._sent:
                    return b""
                self._sent = True
                return self._payload

        self.content = _Stream(self._raw)

    async def __aenter__(self) -> _FakeHtmlResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


def _assert_plate_invariants() -> None:
    for clean_p, owner_k in deps._live_plate_owner.items():
        mapped = deps._known_plate_mappings.get(owner_k)
        assert isinstance(mapped, str) and deps._CLEAN_ID_RE.sub("", mapped.upper()) == clean_p
        assert owner_k not in deps._known_plate_is_historical
    for clean_p, owner_k in deps._persisted_plate_owner.items():
        pers = deps._persisted_plate_mappings.get(owner_k)
        assert isinstance(pers, str) and deps._CLEAN_ID_RE.sub("", pers.upper()) == clean_p


@pytest.fixture(autouse=True)
async def _isolate_r16_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any):
    await deps.shutdown_plate_writes(timeout=3.0)
    deps.clear_fleet_store()
    cache_mod._store.clear()
    cache_mod._inflight.clear()
    cache_mod._strict_inflight.clear()
    vehicle_cache.close_connection()
    monkeypatch.setattr("app.config.settings.vehicle_cache_path", str(tmp_path / "r16_vehicles.db"))
    vehicle_cache.reopen_connection()
    deps.reopen_plate_writes()
    yield
    await deps.shutdown_plate_writes(timeout=3.0)
    deps.clear_fleet_store()
    cache_mod._store.clear()
    cache_mod._inflight.clear()
    cache_mod._strict_inflight.clear()
    vehicle_cache.close_connection()
    deps.reopen_plate_writes()


class TestV051R16Hardening:
    @pytest.mark.asyncio
    async def test_pending_door_clear_does_not_suppress_same_vehicle_reclaim(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H1: Persisting A -> Q, then before drain A -> P, B -> P, A -> Q must retain Q in SQLite."""
        # 1. Persist A -> Q cleanly
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 QQQ 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") == "34 QQQ 01"

        # Hold the single-flight worker busy so steps 2–4 coalesce before draining
        entered = threading.Event()
        release = threading.Event()
        orig_upsert = vehicle_cache.upsert_vehicles_batch
        calls = [0]

        def pause_once(items: list[dict[str, Any]], **kwargs: Any) -> None:
            calls[0] += 1
            if calls[0] == 1:
                entered.set()
                release.wait(timeout=3.0)
            orig_upsert(items, **kwargs)

        monkeypatch.setattr(vehicle_cache, "upsert_vehicles_batch", pause_once)
        try:
            deps.record_plate_mapping("C-900", "34 BUSY 99", observation_ts="10:00:30")
            await asyncio.to_thread(entered.wait, 3.0)
            assert entered.is_set()

            # 2. A -> P, then B -> P (A loses P and receives a door-level clear)
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 PPP 01",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="10:01:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=False,
            )
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-467",
                        plate="34 PPP 01",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:02:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=False,
            )
            assert deps._clean_fleet["C466"]["plate"] is None

            # 3. Valid reclaim: A -> Q again BEFORE draining
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 QQQ 01",
                        latitude=41.03,
                        longitude=29.03,
                        last_seen="10:03:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=False,
            )
            release.set()
            await deps.flush_plate_writes(timeout=3.0)
        finally:
            release.set()

        # Both RAM and SQLite MUST hold A -> Q and B -> P
        assert deps._clean_fleet["C466"]["plate"] == "34 QQQ 01"
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") == "34 QQQ 01"
        assert (vehicle_cache.get_vehicle("34QQQ01") or {}).get("clean_kapino") == "C466"
        assert (vehicle_cache.get_vehicle("C-467") or {}).get("plate") == "34 PPP 01"
        _assert_plate_invariants()

    @pytest.mark.asyncio
    async def test_failed_wildcard_clear_cannot_erase_newer_committed_owner(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H2: Deferred wildcard clear from failed displacement must never erase newer committed B -> P."""
        # 1. Persist A -> P
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 WLD 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)

        entered = threading.Event()
        release = threading.Event()
        orig_upsert = vehicle_cache.upsert_vehicles_batch
        attempt = [0]

        def fail_first_displacement(items: list[dict[str, Any]], **kwargs: Any) -> None:
            attempt[0] += 1
            if attempt[0] == 1:
                entered.set()
                release.wait(timeout=3.0)
                raise sqlite3.OperationalError("database is locked")
            orig_upsert(items, **kwargs)

        monkeypatch.setattr(vehicle_cache, "upsert_vehicles_batch", fail_first_displacement)
        monkeypatch.setattr(deps, "_PLATE_CLEAR_RETRY_BASE_DELAY", 0.03)
        try:
            # 2. Start B -> P displacement (blocks in worker attempt 1)
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-467",
                        plate="34 WLD 01",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:01:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=False,
            )
            await asyncio.to_thread(entered.wait, 3.0)
            assert entered.is_set()

            # 3. While attempt 1 is blocked, confirm B -> P again (queues newer write seq)
            deps.record_plate_mapping("C-467", "34 WLD 01", observation_ts="10:02:00")

            # 4. Release attempt 1 -> fails with OperationalError; attempt 2 succeeds
            release.set()
            await deps.flush_plate_writes(timeout=3.0)

            # 5. Also simulate an explicit stale wildcard clear surviving into deferred recovery
            deps._set_clear_op(
                deps._deferred_plate_clears,
                deps.PlateClearOp("wildcard", "", "34WLD01"),
                1,
            )
            deps._merge_deferred_plate_clears()
            deps._schedule_plate_persist()
            await deps.flush_plate_writes(timeout=3.0)
        finally:
            release.set()

        # B -> P MUST remain intact in SQLite, A MUST be cleared, and suppression stays consistent
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") is None
        assert (vehicle_cache.get_vehicle("C-467") or {}).get("plate") == "34 WLD 01"
        assert (vehicle_cache.get_vehicle("34WLD01") or {}).get("clean_kapino") == "C467"
        assert not deps._deferred_plate_clears
        _assert_plate_invariants()

    @pytest.mark.asyncio
    async def test_delayed_route_sqlite_read_cannot_restore_cold_collision_loser(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H3: Delayed YBS route SQLite lookup must not restore Q onto cold collision loser A."""
        # Seed A -> Q exclusively in SQLite (no RAM mapping for A)
        vehicle_cache.upsert_vehicles_batch([{"door_number": "C-466", "plate": "34 CLD 99"}])
        assert "C466" not in deps._known_plate_mappings

        # Pause get_plates_by_kapinos_async after SQLite reads A -> Q, before returning to routes.py
        read_started = asyncio.Event()
        read_release = asyncio.Event()
        orig_get_by_kapinos = vehicle_cache.get_vehicles_by_clean_kapinos

        def paused_sqlite_read(clean_ks: list[str]) -> dict[str, dict[str, Any]]:
            rows = orig_get_by_kapinos(clean_ks)
            # Signal event loop from worker thread and wait until full fleet snapshot commits
            loop_ref[0].call_soon_threadsafe(read_started.set)
            barrier_evt.wait(timeout=3.0)
            return rows

        loop_ref = [asyncio.get_running_loop()]
        barrier_evt = threading.Event()
        monkeypatch.setattr(vehicle_cache, "get_vehicles_by_clean_kapinos", paused_sqlite_read)
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.services.ntcapi_client.get_route_buses_ybs",
            AsyncMock(
                return_value=[
                    BusPosition(
                        kapino="C-466",
                        plate=None,
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="10:00:00",
                        route_code="500T",
                    )
                ]
            ),
        )
        monkeypatch.setattr(
            "app.routers.routes.get_route_metadata",
            AsyncMock(return_value=[{"hat_id": 12345}]),
        )

        from starlette.requests import Request

        from app.routers import routes as routes_router

        fake_req = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/v1/routes/500T/buses",
                "headers": [],
                "client": ("127.0.0.1", 12345),
            }
        )

        try:
            # Start YBS route fetch (reads SQLite A -> Q and pauses inside executor)
            route_task = asyncio.create_task(routes_router.get_route_buses(fake_req, "500T"))
            await asyncio.wait_for(read_started.wait(), timeout=3.0)

            # While route lookup is paused, full snapshot makes A lose P @10:01 to B @10:02
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 WIN 02",
                        latitude=41.015,
                        longitude=29.015,
                        last_seen="10:01:00",
                        route_code="500T",
                    ),
                    BusPosition(
                        kapino="C-467",
                        plate="34 WIN 02",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:02:00",
                        route_code="500T",
                    ),
                ],
                is_full_snapshot=True,
            )
            await deps.flush_plate_writes(timeout=3.0)
            assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") is None

            # Release delayed YBS route lookup
            barrier_evt.set()
            read_release.set()
            buses_out = await asyncio.wait_for(route_task, timeout=3.0)
        finally:
            barrier_evt.set()

        # Route response, RAM, and SQLite MUST NOT resurrect Q for A
        by_k = {b.kapino: b for b in buses_out}
        assert "C-466" in by_k
        assert by_k["C-466"].plate is None
        assert deps._clean_fleet["C466"]["plate"] is None
        assert deps.get_in_memory_plate_by_kapino("C-466") is None
        assert "34CLD99" not in deps._plate_fleet
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") is None
        _assert_plate_invariants()

    @pytest.mark.asyncio
    async def test_shutdown_retries_displacement_failure_during_drain(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """M1: Transient failure during shutdown itself is retried within deadline; persistent failure is logged."""
        # Persist A -> P first
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 SHD 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)

        # Inject a single transient failure that hits DURING shutdown_plate_writes()
        orig_upsert = vehicle_cache.upsert_vehicles_batch
        fail_first = [True]

        def fail_once_on_shutdown(items: list[dict[str, Any]], **kwargs: Any) -> None:
            if fail_first[0]:
                fail_first[0] = False
                raise sqlite3.OperationalError("database is locked during shutdown")
            orig_upsert(items, **kwargs)

        monkeypatch.setattr(vehicle_cache, "upsert_vehicles_batch", fail_once_on_shutdown)
        monkeypatch.setattr(deps, "_PLATE_CLEAR_RETRY_BASE_DELAY", 0.03)

        # Queue displacement B -> P -> Q right before shutdown
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 SHD 01",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:01:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 SHD 02",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:02:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        await deps.shutdown_plate_writes(timeout=2.0)

        # Shutdown MUST have retried the newly deferred clear and removed A's obsolete P
        assert vehicle_cache.get_vehicle("34SHD01") is None
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") is None

        # Verify persistent failure during shutdown logs explicit unresolved clears warning
        deps.clear_fleet_store()
        deps.reopen_plate_writes()
        monkeypatch.setattr(
            vehicle_cache,
            "upsert_vehicles_batch",
            MagicMock(side_effect=sqlite3.OperationalError("permanently locked")),
        )
        deps._queue_plate_clear("C466", "34SHD01")
        with caplog.at_level(logging.WARNING, logger="app.deps"):
            await deps.shutdown_plate_writes(timeout=0.12)
        assert any(
            "unresolved SQLite plate displacement clear" in rec.message for rec in caplog.records
        )

    @pytest.mark.asyncio
    async def test_arac_sqlite_alias_revalidates_live_door_ownership(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2: ARAC SQLite fallback alias must be rejected when live RAM shows door A owns a different plate Q."""
        # SQLite has stale A -> P; live RAM has A -> Q (simulating failed persistence)
        vehicle_cache.upsert_vehicles_batch([{"door_number": "C-466", "plate": "34 OLD 11"}])
        monkeypatch.setattr(
            vehicle_cache,
            "upsert_vehicles_batch",
            MagicMock(side_effect=sqlite3.OperationalError("write failed")),
        )
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 NEW 22",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:05:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=2.0)

        assert not deps.is_plate_owner_valid_for_lookup("34OLD11", "C466")
        assert (vehicle_cache.get_vehicle("34OLD11") or {}).get("clean_kapino") == "C466"

        # Mock ARAC returning A -> P (stale) with no other valid owner for P -> MUST raise 404 (not hash-A)
        arac_client = AracClient(MagicMock())
        monkeypatch.setattr(
            arac_client,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [
                        {
                            "doorNumber": "C-466",
                            "plate": "34 OLD 11",
                            "value": "hash-A-stale-wrong",
                        },
                    ],
                }
            ),
        )
        with pytest.raises(AracApiError) as exc:
            await arac_client.get_vehicle_hash("34 OLD 11")
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_strict_html_rejects_turkish_errors_and_placeholder_links(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M3: Reject Turkish error .content-header, route-stop container errors, and placeholder hrefs."""
        # 1. Turkish error headers inside .content-header MUST fail strict parsing
        for err_header in (
            '<div class="line-list"><div class="content-header">Hata</div></div>',
            '<div class="line-list"><div class="content-header">Sistem hatası</div></div>',
            '<div class="line-list"><div class="content-header">Durak bilgisi alınamadı</div></div>',
        ):
            with pytest.raises(SoapPayloadError):
                parse_stop_arrivals_html(err_header, strict=True)

        # Legitimate empty station header still passes
        assert (
            parse_stop_arrivals_html(
                '<div class="line-list"><div class="line-item">'
                '<div class="content content-header"><p>Duraktan Geçen Otobüsler <small>Varış Süresi</small></p></div>'
                "</div></div>",
                strict=True,
            )
            == []
        )

        # 2. Route-stop container error MUST raise SoapPayloadError and return 502 (not cached empty)
        with pytest.raises(SoapPayloadError):
            parse_route_stops_html(
                '<div class="line-pass-list">503 Service Unavailable</div>',
                "500T",
                strict=True,
            )
        assert (
            parse_route_stops_html('<div class="line-pass-list"></div>', "500T", strict=True) == []
        )

        # Verify route announcements endpoint does not cache false-empty on route-stop container error HTML
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.services.ntcapi_client.get_route_stops",
            AsyncMock(side_effect=RuntimeError("ntcapi down")),
        )
        monkeypatch.setattr(
            "app.services.iett_client.IettClient.get_route_stops_soap",
            AsyncMock(side_effect=IettApiError("soap down")),
        )
        monkeypatch.setattr(
            "app.services.iett_client.IettClient._get_text",
            AsyncMock(return_value='<div class="line-pass-list">503 Service Unavailable</div>'),
        )
        monkeypatch.setattr(
            "app.services.iett_client.IettClient.get_announcements",
            AsyncMock(return_value=[]),
        )
        resp = TestClient(app).get("/v1/routes/500T/announcements")
        assert resp.status_code == 502
        assert "routes:announcements:500T" not in cache_mod._store

        # 3. Placeholder announcement links (#, https://, //evil) fail strict validation
        for bad_href in ("#", "https://", "http://", "//evil.example/1", "javascript:alert(1)"):
            bad_ann_html = (
                '<div><input id="totalItems" value="1" />'
                f'<a class="mini-news-row" href="{bad_href}">'
                '<span class="date">20.12.2026</span>'
                '<span class="info">Önemli Duyuru</span>'
                "</a></div>"
            )
            sess = MagicMock()
            sess.post = MagicMock(side_effect=lambda *a, h=bad_ann_html, **kw: _FakeHtmlResponse(h))
            with pytest.raises(IettApiError, match="Malformed IETT official announcements rows"):
                await iett_scraper.fetch_official_announcements(
                    page=0, session=sess, raise_on_error=True
                )

    @pytest.mark.asyncio
    async def test_oversized_active_snapshot_reconciles_capacity_on_contraction(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M4: Oversized active snapshot protects active owners, then contraction reclaims all 4 maps <= limit."""
        monkeypatch.setattr(deps, "_MAX_KNOWN_PLATE_MAPPINGS", 40)

        # Single full snapshot with 90 active vehicles (> cap 40)
        buses_90 = [
            BusPosition(
                kapino=f"A-{i:04d}",
                plate=f"34 BIG {1000 + i}",
                latitude=41.01,
                longitude=29.01,
                last_seen="10:00:00",
                route_code="500T",
            )
            for i in range(90)
        ]
        deps.update_fleet(buses_90, is_full_snapshot=True)
        await deps.flush_plate_writes(timeout=3.0)
        assert len(deps._clean_fleet) == 90
        assert len(deps._known_plate_mappings) == 90

        # Subsequent full snapshot contracts active fleet to 1 existing vehicle
        deps.update_fleet(
            [
                BusPosition(
                    kapino="A-0000",
                    plate="34 BIG 1000",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:05:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)

        assert len(deps._clean_fleet) == 1
        assert deps._known_plate_mappings.get("A0000") == "34 BIG 1000"
        assert deps._live_plate_owner.get("34BIG1000") == "A0000"
        assert len(deps._known_plate_mappings) <= 40
        assert len(deps._live_plate_owner) <= 40
        assert len(deps._persisted_plate_mappings) <= 40
        assert len(deps._persisted_plate_owner) <= 40
        _assert_plate_invariants()
