"""Round 19 hardening regression tests for iett-middle v0.5.1.

Covers all Astra Round 19 findings & recommended tests:
- HIGH 1: Ambiguous ARAC duplicate eligible plate claims rejected in both permutations (live-excluded control succeeds).
- HIGH 2: Two-door historical reassignment in one ARAC batch is response-order independent while rejecting concurrent changes.
- HIGH 3: Ordinary 24h fleet position expiry preserves newly accepted pending ARAC plate replacements.
- MEDIUM 1: /v1/arac/suggest uses validated SQLite fallback when nonempty upstream response is all rejected and drops unnavigable empty doors.
- MEDIUM 2: Official announcement background refresh reaches the real HTML parser via aiohttp-compatible response stream, preserves stale cache on explicit-total error, and replaces stale cache on valid HTML.
- Performance / Code quality: Worst-case O(1) clear lookup with 500 concentrated keys on one door/plate + stop persistence degraded-outcome reporting.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import app.deps as deps
from app.main import app
from app.models.bus import BusPosition
from app.services import arac_client, iett_scraper, stop_cache, vehicle_cache
from app.services.cache import _bg_tasks, _store, cache_get_or_fetch
from app.services.iett_client import IettApiError


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    db_file = tmp_path / "r19_vehicles.db"
    stop_db = tmp_path / "r19_stops.db"
    monkeypatch.setattr("app.config.settings.vehicle_cache_path", str(db_file))
    monkeypatch.setattr("app.config.settings.stop_cache_path", str(stop_db))
    vehicle_cache.close_connection()
    stop_cache.close_connection()
    deps.clear_fleet_store()
    deps.clear_stop_store()
    deps.reopen_plate_writes()
    deps.reopen_stop_writes()
    _store.clear()
    vehicle_cache.reopen_connection()
    vehicle_cache.clear_cache()
    stop_cache.reopen_connection()
    stop_cache.clear_cache()
    yield
    deps.clear_fleet_store()
    deps.clear_stop_store()
    _store.clear()
    vehicle_cache.close_connection()
    stop_cache.close_connection()
    deps.reopen_plate_writes()
    deps.reopen_stop_writes()


class TestRound19Hardening:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("order", [("C-467", "C-466"), ("C-466", "C-467")])
    async def test_arac_duplicate_eligible_plate_claims_are_ambiguous(
        self, order: tuple[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """HIGH 1: Multiple eligible doors claiming the same plate in ARAC are rejected in BOTH permutations; live-excluded control succeeds."""
        first_door, second_door = order
        rows = [
            {"doorNumber": first_door, "plate": "34 AAA 01", "value": f"hash-{first_door}"},
            {"doorNumber": second_door, "plate": "34 AAA 01", "value": f"hash-{second_door}"},
        ]
        monkeypatch.setattr(
            arac_client.AracClient,
            "_post_json",
            AsyncMock(return_value={"isSuccess": True, "data": rows}),
        )
        client = arac_client.AracClient(MagicMock())

        # 1. Empty RAM + SQLite: reverse plate lookup MUST reject ambiguity (never pick first row)
        with pytest.raises(arac_client.AracApiError):
            await client.get_vehicle_hash("34 AAA 01")

        # Neither door gets arbitrary plate ownership in RAM or SQLite, while BOTH hashes persist
        assert deps.get_in_memory_plate_by_kapino("C-466") is None
        assert deps.get_in_memory_plate_by_kapino("C-467") is None
        assert vehicle_cache.get_vehicle("34AAA01") is None
        row_466 = vehicle_cache.get_vehicle("C-466")
        row_467 = vehicle_cache.get_vehicle("C-467")
        assert (
            row_466 is not None
            and row_466["plate"] is None
            and row_466["hash_value"] == "hash-C-466"
        )
        assert (
            row_467 is not None
            and row_467["plate"] is None
            and row_467["hash_value"] == "hash-C-467"
        )

        # Direct door-number lookups still succeed cleanly
        assert await client.get_vehicle_hash("C-466") == "hash-C-466"
        assert await client.get_vehicle_hash("C-467") == "hash-C-467"

        # 2. Control: live ownership excludes C-466 (C-466 live owns 34 OTH 99) -> C-467 wins in BOTH orders
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 OTH 99",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)

        resolved_hash = await client.get_vehicle_hash("34 AAA 01")
        assert resolved_hash == "hash-C-467"
        assert deps.get_in_memory_plate_by_kapino("C-467") == "34 AAA 01"
        assert (vehicle_cache.get_vehicle("34AAA01") or {}).get("clean_kapino") == "C467"
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") == "34 OTH 99"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reverse_order", [False, True])
    async def test_arac_two_door_reassignment_is_order_independent(
        self, reverse_order: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """HIGH 2: Reassigning C-466's historical plate to C-467 and giving C-466 a new plate succeeds in BOTH orders."""
        # Seed historical C-466 -> 34 AAA 01
        await deps.persist_arac_vehicles_batch(
            [{"doorNumber": "C-466", "plate": "34 AAA 01", "value": "hash-init"}]
        )
        assert deps.get_in_memory_plate_by_kapino("C-466") == "34 AAA 01"

        rows = [
            {"doorNumber": "C-467", "plate": "34 AAA 01", "value": "hash-467"},
            {"doorNumber": "C-466", "plate": "34 AAA 02", "value": "hash-466"},
        ]
        if reverse_order:
            rows = list(reversed(rows))

        monkeypatch.setattr(
            arac_client.AracClient,
            "_post_json",
            AsyncMock(return_value={"isSuccess": True, "data": rows}),
        )
        client = arac_client.AracClient(MagicMock())

        # Both hashes resolve cleanly regardless of response ordering
        assert await client.get_vehicle_hash("34 AAA 02") == "hash-466"
        assert await client.get_vehicle_hash("34 AAA 01") == "hash-467"

        # RAM and SQLite agree identically in both permutations
        assert deps.get_in_memory_plate_by_kapino("C-467") == "34 AAA 01"
        assert deps.get_in_memory_plate_by_kapino("C-466") == "34 AAA 02"
        assert (vehicle_cache.get_vehicle("C-467") or {}).get("plate") == "34 AAA 01"
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") == "34 AAA 02"
        assert (vehicle_cache.get_vehicle("34AAA01") or {}).get("clean_kapino") == "C467"
        assert (vehicle_cache.get_vehicle("34AAA02") or {}).get("clean_kapino") == "C466"

        # Genuine concurrent live change while ARAC request is suspended is STILL rejected
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _paused_post(
            self: arac_client.AracClient, path: str, body: dict[str, Any]
        ) -> dict[str, Any]:
            entered.set()
            await release.wait()
            return {
                "isSuccess": True,
                "data": [{"doorNumber": "C-466", "plate": "34 STALE 99", "value": "hash-stale"}],
            }

        monkeypatch.setattr(arac_client.AracClient, "_post_json", _paused_post)
        task = asyncio.create_task(client.get_vehicle_hash("34 STALE 99"))
        await entered.wait()

        # Live fleet assigns C-466 -> 34 LIVE 77 during the suspended ARAC call
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 LIVE 77",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:10:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        await deps.flush_plate_writes(timeout=3.0)
        release.set()

        with pytest.raises(arac_client.AracApiError):
            await task
        assert deps.get_in_memory_plate_by_kapino("C-466") == "34 LIVE 77"
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") == "34 LIVE 77"

    @pytest.mark.asyncio
    async def test_position_expiry_preserves_new_pending_arac_plate(self) -> None:
        """HIGH 3: Ordinary 24h fleet position expiry must NOT discard a newly accepted pending ARAC replacement."""
        # 1. Seed SQLite C-466 -> 34 AAA 01 and establish a live fleet position
        vehicle_cache.upsert_vehicle("C-466", plate="34 AAA 01", hash_value="HASH_OLD")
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
        # Age C-466's position beyond 24 hours
        deps._kapino_updated_at["C-466"] = time.monotonic() - (25 * 3600)

        # 2. Accept ARAC C-466 -> 34 AAA 02 with new hash WITHOUT yielding to persistence worker
        deps.record_arac_vehicles_batch(
            [{"doorNumber": "C-466", "plate": "34 AAA 02", "value": "HASH_NEW"}]
        )
        assert deps._pending_plate_writes["C466"][1] == "34 AAA 02"

        # 3. Trigger full-snapshot expiry BEFORE the persistence worker drains
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-999",
                    plate="34 ACT 99",
                    latitude=41.05,
                    longitude=29.05,
                    last_seen="10:05:00",
                    route_code="14M",
                )
            ],
            is_full_snapshot=True,
        )

        # Lookup BEFORE draining MUST already return 34 AAA 02 (never obsolete 34 AAA 01)
        assert deps.get_in_memory_plate_by_kapino("C-466") == "34 AAA 02"

        # 4. Drain persistence and verify SQLite has BOTH new plate and new hash
        await deps.flush_plate_writes(timeout=3.0)
        row = vehicle_cache.get_vehicle("C-466")
        assert row is not None
        assert row["plate"] == "34 AAA 02"
        assert row["hash_value"] == "HASH_NEW"
        assert vehicle_cache.get_vehicle("34AAA01") is None
        assert (vehicle_cache.get_vehicle("34AAA02") or {}).get("clean_kapino") == "C466"

        # 5. Cold RAM reload MUST return 34 AAA 02 (not obsolete 34 AAA 01)
        deps.clear_fleet_store()
        deps.reopen_plate_writes()
        assert await deps.get_plate_by_kapino_async("C-466") == "34 AAA 02"

    @pytest.mark.asyncio
    async def test_rejected_arac_suggestions_use_valid_cached_owner(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """MEDIUM 1: Rejected nonempty upstream suggestions fall back to validated SQLite; empty doors are resolved or dropped."""
        # Seed authoritative C-467 -> 34 NEW 01 in SQLite and live RAM
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 NEW 01",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)

        monkeypatch.setattr(
            "app.routers.arac._get_shared_or_temp_session", lambda: (MagicMock(), False)
        )
        client = TestClient(app)

        # 1. Upstream returns ONLY stale owner C-466 -> 34 NEW 01 -> rejected -> falls back to valid SQLite owner C-467
        monkeypatch.setattr(
            arac_client.AracClient,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [{"doorNumber": "C-466", "plate": "34 NEW 01"}],
                }
            ),
        )
        r1 = client.get("/v1/arac/suggest?q=34NEW01")
        assert r1.status_code == 200
        assert r1.json() == [{"doorNumber": "C-467", "plate": "34 NEW 01", "source": "cache"}]

        # 2. Plate-only upstream row with empty door resolves unique known owner C-467
        monkeypatch.setattr(
            arac_client.AracClient,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [{"doorNumber": "", "plate": "34 NEW 01"}],
                }
            ),
        )
        r2 = client.get("/v1/arac/suggest?q=34NEW01")
        assert r2.status_code == 200
        assert r2.json() == [{"doorNumber": "C-467", "plate": "34 NEW 01", "source": "arac"}]

        # 3. Plate-only upstream row with NO known owner is dropped (never returns empty unnavigable doorNumber)
        monkeypatch.setattr(
            arac_client.AracClient,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [{"doorNumber": "", "plate": "34 UNK 99"}],
                }
            ),
        )
        r3 = client.get("/v1/arac/suggest?q=34UNK99")
        assert r3.status_code == 200
        assert r3.json() == []

        # 4. Genuine upstream empty data: [] stays [] (does not spuriously fall back to SQLite)
        monkeypatch.setattr(
            arac_client.AracClient,
            "_post_json",
            AsyncMock(return_value={"isSuccess": True, "data": []}),
        )
        r4 = client.get("/v1/arac/suggest?q=34NEW01")
        assert r4.status_code == 200
        assert r4.json() == []

    @pytest.mark.asyncio
    async def test_official_refresh_reaches_parser_and_preserves_stale(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """MEDIUM 2: Background cache refresh streams through read_bounded_text -> parser, preserving stale cache on error and updating on valid HTML."""
        stale_payload = {
            "page": 0,
            "total_items": 1,
            "items": [
                {
                    "id": "8001",
                    "title": "Stale Cached Announcement",
                    "date": "20.12.2026",
                    "url": "https://iett.istanbul/tr/Announcement/8001",
                }
            ],
        }
        now = time.monotonic()
        _store["announcements:official:0"] = (stale_payload, now - 10.0, now + 600.0, now - 20.0)

        class _StreamContent:
            def __init__(self, body: bytes) -> None:
                self._buf = [body]

            async def read(self, _n: int = -1) -> bytes:
                return self._buf.pop(0) if self._buf else b""

        class _Resp:
            def __init__(self, body: bytes) -> None:
                self.status = 200
                self.headers = {"Content-Type": "text/html; charset=utf-8"}
                self.content = _StreamContent(body)

            async def __aenter__(self) -> _Resp:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            def get_encoding(self) -> str:
                return "utf-8"

        loop = asyncio.get_running_loop()
        parse_done = asyncio.Event()
        parse_invocations: list[tuple[str, bool]] = []
        orig_parse = iett_scraper._parse_official_announcements_html

        def _spy_parse(html: str, page: int, *, strict: bool = False) -> dict[str, Any]:
            try:
                out = orig_parse(html, page, strict=strict)
                parse_invocations.append((html, True))
                return out
            except IettApiError:
                parse_invocations.append((html, False))
                raise
            finally:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(parse_done.set)

        monkeypatch.setattr(iett_scraper, "_parse_official_announcements_html", _spy_parse)

        body_box = [
            b'<input id="totalItems" value="0"><div>503 Service Unavailable Duyuru bulunamadi</div>'
        ]
        fake_session = MagicMock()
        fake_session.post = MagicMock(side_effect=lambda *a, **kw: _Resp(body_box[0]))

        # 1. Background refresh triggered on stale hit reaches real parser, raises IettApiError, keeps stale cache
        before_tasks = set(_bg_tasks)
        res1 = await cache_get_or_fetch(
            "announcements:official:0",
            3600,
            lambda: iett_scraper.fetch_official_announcements(
                page=0, session=fake_session, raise_on_error=True
            ),
            stale_ttl=86400,
        )
        assert res1 == stale_payload
        new_tasks = list(_bg_tasks - before_tasks)
        assert new_tasks, "Expected background refresh task to be scheduled"
        await asyncio.wait_for(asyncio.gather(*new_tasks), timeout=5.0)
        assert parse_done.is_set()
        assert len(parse_invocations) == 1
        assert parse_invocations[0][1] is False
        assert _store["announcements:official:0"][0] == stale_payload

        # 2. Positive control: valid replacement HTML refreshes and replaces stale cache
        parse_done.clear()
        body_box[0] = (
            b'<input id="totalItems" value="1">'
            b'<a class="mini-news-row" href="/tr/Announcement/8002">'
            b'<span class="date">21.12.2026</span>'
            b'<span class="info">Updated Announcement</span>'
            b"</a>"
        )
        _store["announcements:official:0"] = (stale_payload, now - 10.0, now + 600.0, now - 20.0)
        before_tasks = set(_bg_tasks)
        await cache_get_or_fetch(
            "announcements:official:0",
            3600,
            lambda: iett_scraper.fetch_official_announcements(
                page=0, session=fake_session, raise_on_error=True
            ),
            stale_ttl=86400,
        )
        new_tasks = list(_bg_tasks - before_tasks)
        assert new_tasks, "Expected second background refresh task to be scheduled"
        await asyncio.wait_for(asyncio.gather(*new_tasks), timeout=5.0)
        assert parse_done.is_set()
        assert len(parse_invocations) == 2
        assert parse_invocations[1][1] is True
        assert _store["announcements:official:0"][0]["items"][0]["id"] == "8002"

    def test_outstanding_clear_lookup_with_concentrated_keys(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Perf: Worst-case O(1) lookup even with 500 targeted / exclusion clears concentrated on ONE door & plate."""

        class _NoIterSet(set):
            def __iter__(self) -> Any:
                raise AssertionError("Linear iteration over clear index set is forbidden")

        # Install 500 targeted clears on ONE door C466, plus concentrated displace_other and door_not_plate sets
        for i in range(500):
            deps._set_clear_op(
                deps._pending_plate_clears,
                deps.PlateClearOp("targeted", "C466", f"34TGT{i:03d}"),
                i + 1,
            )
            deps._set_clear_op(
                deps._deferred_plate_clears,
                deps.PlateClearOp("displace_other", f"D{i:04d}", "34HOT001"),
                i + 1,
            )
            deps._set_clear_op(
                deps._pending_plate_clears,
                deps.PlateClearOp("door_not_plate", "C777", f"34KPT{i:03d}"),
                i + 1,
            )

        # Wrap all index sets so ANY linear iteration raises AssertionError immediately
        monkeypatch.setattr(
            deps, "_targeted_clears_active", _NoIterSet(deps._targeted_clears_active)
        )
        monkeypatch.setattr(deps, "_door_clears_active", _NoIterSet(deps._door_clears_active))
        monkeypatch.setattr(
            deps, "_wildcard_clears_active", _NoIterSet(deps._wildcard_clears_active)
        )
        deps._displace_other_by_plate["34HOT001"] = _NoIterSet(
            deps._displace_other_by_plate["34HOT001"]
        )
        deps._door_not_plate_by_kapino["C777"] = _NoIterSet(deps._door_not_plate_by_kapino["C777"])

        # Negative and positive lookups must complete in O(1) with ZERO iterations
        assert deps._has_outstanding_plate_clear("C466", "34MISS99") is False
        assert deps._has_outstanding_plate_clear("C466", "34TGT250") is True
        assert deps._has_outstanding_plate_clear("D0001", "34HOT001") is True
        assert deps._has_outstanding_plate_clear("C777", "34KPT001") is True

    @pytest.mark.asyncio
    async def test_flush_stop_writes_reports_degraded_persistence(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Code quality: flush_stop_writes returns False when SQLite stop persistence fails and True on success."""
        monkeypatch.setattr(
            stop_cache,
            "upsert_stops_batch",
            MagicMock(side_effect=RuntimeError("disk full")),
        )
        deps.record_stops_batch([{"stop_code": "10001", "stop_name": "Kadikoy"}])
        assert await deps.flush_stop_writes(timeout=2.0) is False

        monkeypatch.undo()
        deps.record_stops_batch([{"stop_code": "10001", "stop_name": "Kadikoy"}])
        assert await deps.flush_stop_writes(timeout=2.0) is True

    @pytest.mark.asyncio
    async def test_ambiguous_arac_does_not_fallback_to_stale_historical_sqlite(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ambiguous multi-door live ARAC response (with no live RAM owner) must NOT fall back to stale historical SQLite."""
        # Seed historical SQLite row C-466 -> 34 AAA 01 with empty RAM
        vehicle_cache.upsert_vehicles_batch(
            [{"door_number": "C-466", "plate": "34 AAA 01", "hash_value": "oldhash"}]
        )
        items = [
            {"doorNumber": "C-467", "plate": "34 AAA 01", "value": "hash467"},
            {"doorNumber": "C-466", "plate": "34 AAA 01", "value": "hash466"},
        ]
        client = arac_client.AracClient(MagicMock())
        monkeypatch.setattr(
            client,
            "_post_json",
            AsyncMock(return_value={"isSuccess": True, "data": items}),
        )
        with pytest.raises(arac_client.AracApiError) as exc_info:
            await client.get_vehicle_hash("34 AAA 01")
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_fresh_live_plate_survives_24h_position_expiry_and_resists_older_obs(
        self,
    ) -> None:
        """A freshly accepted live plate (already flushed to SQLite) must survive 24h position expiry and keep timestamp provenance."""
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 OLD 01",
                    latitude=41.01,
                    longitude=29.01,
                    speed=20,
                    last_seen="09:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=2.0)

        # Age ONLY C-466's position beyond 24h
        deps._kapino_updated_at["C-466"] = time.monotonic() - 90_000.0

        # Accept a fresh live plate at 10:00:30 and flush to SQLite (so _pending_plate_writes is empty)
        deps.record_plate_mapping("C-466", "34 NEW 02", observation_ts="10:00:30")
        await deps.flush_plate_writes(timeout=2.0)
        assert "C466" not in deps._pending_plate_writes

        # Full snapshot omits C-466 -> 24h position expiry fires
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-999",
                    plate="34 OTH 99",
                    latitude=41.02,
                    longitude=29.02,
                    speed=15,
                    last_seen="10:01:00",
                    route_code="15F",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=2.0)

        # Fresh live plate and provenance must survive in RAM & SQLite
        assert deps.get_in_memory_plate_by_kapino("C-466") == "34 NEW 02"
        # An older delayed observation (10:00:10) must NOT overwrite the newer plate
        deps.record_plate_mapping("C-466", "34 OLD 01", observation_ts="10:00:10")
        await deps.flush_plate_writes(timeout=2.0)
        assert deps.get_in_memory_plate_by_kapino("C-466") == "34 NEW 02"
        row = vehicle_cache.get_vehicle("C466")
        assert row is not None and row["plate"] == "34 NEW 02"
