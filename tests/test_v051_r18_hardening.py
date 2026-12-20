"""Round 18 hardening regression tests for iett-middle v0.5.1.

Covers all Astra Round 18 findings:
- HIGH 1: Failed same-door plate replacement clears obsolete plate on shutdown without another observation.
- HIGH 2: Pending plate eviction (collision eviction, hash-only conversion, switch) preserves SQLite displacement.
- HIGH 3: Delayed ARAC responses validate pre-request revisions before mutating RAM/SQLite or returning hashes.
- MEDIUM 1: /v1/arac/suggest applies centralized ownership validation to both upstream and SQLite fallback sources.
- MEDIUM 2: Strict rowless announcement HTML rejects error pages even with explicit totalItems or page > 0.
- MEDIUM 3: Outstanding-clear lookup runs in O(1) via secondary indexes (zero linear scans of clear stores).
- MEDIUM 4: Legacy SQLite duplicate clean_plate rows are treated as ambiguous until reclaimed (preserving hashes).
- MEDIUM 5: Cached route bus responses reconcile authoritative route reassignment while preserving stale fallback.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import app.deps as deps
from app.main import app
from app.models.bus import BusPosition
from app.routers import routes as routes_router
from app.services import arac_client, iett_scraper, vehicle_cache
from app.services.cache import _store
from app.services.iett_client import IettApiError, IettClient


@pytest.fixture(autouse=True)
def _isolated_vehicle_db(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    db_file = tmp_path / "r18_vehicles.db"
    monkeypatch.setattr("app.config.settings.vehicle_cache_path", str(db_file))
    vehicle_cache.close_connection()
    deps.clear_fleet_store()
    deps.reopen_plate_writes()
    _store.clear()
    vehicle_cache.reopen_connection()
    vehicle_cache.clear_cache()
    yield
    deps.clear_fleet_store()
    _store.clear()
    vehicle_cache.close_connection()
    deps.reopen_plate_writes()


def _assert_clear_index_invariants() -> None:
    """Assert strict worst-case O(1) secondary clear indexes match pending ∪ deferred clear stores."""
    active_ops = set(deps._pending_plate_clears.keys()) | set(deps._deferred_plate_clears.keys())
    exp_door: set[str] = set()
    exp_targeted: set[tuple[str, str]] = set()
    exp_wildcard: set[str] = set()
    exp_displace: dict[str, set[str]] = {}
    exp_door_not: dict[str, set[str]] = {}
    for op in active_ops:
        if op.scope == "door" and op.kapino:
            exp_door.add(op.kapino)
        elif op.scope == "targeted" and op.kapino and op.plate:
            exp_targeted.add((op.kapino, op.plate))
        elif op.scope == "wildcard" and op.plate:
            exp_wildcard.add(op.plate)
        elif op.scope == "displace_other" and op.kapino and op.plate:
            exp_displace.setdefault(op.plate, set()).add(op.kapino)
        elif op.scope == "door_not_plate" and op.kapino and op.plate:
            exp_door_not.setdefault(op.kapino, set()).add(op.plate)
    assert deps._door_clears_active == exp_door
    assert deps._targeted_clears_active == exp_targeted
    assert deps._wildcard_clears_active == exp_wildcard
    assert deps._displace_other_by_plate == exp_displace
    assert deps._door_not_plate_by_kapino == exp_door_not


class TestRound18Hardening:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "mode",
        [
            "same_door_warm_failure",
            "same_door_cold_failure",
            "collision_eviction",
            "hash_only_conversion",
        ],
    )
    async def test_restart_preserves_displacement_after_failed_or_evicted_claim(
        self, mode: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """HIGH 1 & HIGH 2: Failed same-door replacements and evicted pending claims leave SQLite clean on restart."""
        if mode in ("same_door_warm_failure", "same_door_cold_failure"):
            if mode == "same_door_warm_failure":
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
                await deps.persist_arac_vehicles_batch(
                    [{"doorNumber": "C-466", "plate": "34 OLD 01", "value": "HASH_466"}]
                )
            else:
                vehicle_cache.upsert_vehicles_batch(
                    [{"door_number": "C-466", "plate": "34 OLD 01", "hash_value": "HASH_466"}]
                )
                deps.clear_fleet_store()
                deps.reopen_plate_writes()

            orig_upsert = vehicle_cache.upsert_vehicles_batch
            fail_once_flag = [True]

            def _fail_once(items: list[dict[str, Any]], **kwargs: Any) -> None:
                if fail_once_flag[0]:
                    fail_once_flag[0] = False
                    raise sqlite3.OperationalError("database is locked")
                orig_upsert(items, **kwargs)

            monkeypatch.setattr(vehicle_cache, "upsert_vehicles_batch", _fail_once)
            monkeypatch.setattr(deps, "_PLATE_CLEAR_RETRY_BASE_DELAY", 10.0)

            # Accept C466 -> 34 NEW 02 with one transient SQLite failure
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 NEW 02",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:01:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )
            await deps.flush_plate_writes(timeout=3.0)
            assert (
                deps.PlateClearOp("door_not_plate", "C466", "34NEW02")
                in deps._deferred_plate_clears
            )
            _assert_clear_index_invariants()

            # Restore SQLite and shut down WITHOUT another observation
            await deps.shutdown_plate_writes(timeout=3.0)
            deps.clear_fleet_store()
            deps.reopen_plate_writes()

            row = vehicle_cache.get_vehicle("C-466")
            assert row is not None
            assert row["plate"] is None
            assert row["hash_value"] == "HASH_466"
            assert vehicle_cache.get_vehicle("34OLD01") is None
            _assert_clear_index_invariants()
            return

        # HIGH 2: Seed SQLite-only C465 -> P (cold owner)
        vehicle_cache.upsert_vehicles_batch(
            [{"door_number": "C-465", "plate": "34 EVK 01", "hash_value": "HASH_465"}]
        )
        deps.clear_fleet_store()
        deps.reopen_plate_writes()

        # Queue C466 -> P without yielding to the SQLite worker
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 EVK 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        if mode == "hash_only_conversion":
            # Coalesce a hash onto C466's pending plate write so eviction converts it to hash-only
            deps._enqueue_vehicle_persist([("C-466", None, "HASH_466")])
            assert deps._pending_plate_writes["C466"][1] == "34 EVK 01"
            assert deps._pending_plate_writes["C466"][2] == "HASH_466"

        # Before yielding, submit colliding full snapshot where C466 loses Q to C467
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 COL 02",
                    latitude=41.011,
                    longitude=29.011,
                    last_seen="10:01:00",
                    route_code="500T",
                ),
                BusPosition(
                    kapino="C-467",
                    plate="34 COL 02",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:02:00",
                    route_code="500T",
                ),
            ],
            is_full_snapshot=True,
        )
        _assert_clear_index_invariants()
        await deps.shutdown_plate_writes(timeout=3.0)

        # Simulate restart: cold C465 -> P MUST NOT survive while hashes remain intact
        deps.clear_fleet_store()
        deps.reopen_plate_writes()
        row_465 = vehicle_cache.get_vehicle("C-465")
        assert row_465 is not None
        assert row_465["plate"] is None
        assert row_465["hash_value"] == "HASH_465"
        assert vehicle_cache.get_vehicle("34EVK01") is None
        row_466 = vehicle_cache.get_vehicle("C-466")
        if mode == "hash_only_conversion":
            assert row_466 is not None
            assert row_466["plate"] is None
            assert row_466["hash_value"] == "HASH_466"
        else:
            assert row_466 is None or row_466["plate"] is None
        assert (vehicle_cache.get_vehicle("C-467") or {}).get("plate") == "34 COL 02"
        _assert_clear_index_invariants()

    @pytest.mark.asyncio
    async def test_superseded_door_not_plate_clear_never_erases_newer_plate_behind_hash_write(
        self,
    ) -> None:
        """HIGH 1 ordering: a superseded door_not_plate clear cannot wipe a newer plate even when a hash-only write is pending."""
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 ONE 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        seq_1 = deps._persisted_plate_seq["C466"]

        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 TWO 02",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:01:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert deps._persisted_plate_seq["C466"] > seq_1

        # Queue a stale door_not_plate clear at seq_1 alongside a pending hash-only write
        deps._set_clear_op(
            deps._deferred_plate_clears,
            deps.PlateClearOp("door_not_plate", "C466", "34STALE99"),
            seq_1,
        )
        deps._enqueue_vehicle_persist([("C-466", None, "HASH_KEEP")])
        await deps.flush_plate_writes(timeout=3.0)

        row = vehicle_cache.get_vehicle("C-466")
        assert row is not None
        assert row["plate"] == "34 TWO 02"
        assert row["hash_value"] == "HASH_KEEP"
        _assert_clear_index_invariants()

    @pytest.mark.asyncio
    async def test_delayed_arac_response_cannot_restore_displaced_plate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """HIGH 3: Delayed ARAC responses must not restore invalidated ownership or return stale hashes."""
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 ARC 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)

        entered = asyncio.Event()
        release = asyncio.Event()

        async def _suspended_post(
            self: arac_client.AracClient, path: str, body: dict[str, Any]
        ) -> dict[str, Any]:
            entered.set()
            await release.wait()
            return {
                "isSuccess": True,
                "data": [
                    {
                        "doorNumber": "C-466",
                        "plate": "34 ARC 01",
                        "value": "hash-old",
                    }
                ],
            }

        monkeypatch.setattr(arac_client.AracClient, "_post_json", _suspended_post)
        client = arac_client.AracClient(MagicMock())

        # 1. Start get_vehicle_hash(P) while C466 -> P and suspend upstream response
        hash_task = asyncio.create_task(client.get_vehicle_hash("34 ARC 01"))
        await entered.wait()

        # 2. Transfer P to C467, then change C467 to Q, and flush SQLite
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 ARC 01",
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
                    plate="34 ARC 02",
                    latitude=41.021,
                    longitude=29.021,
                    last_seen="10:02:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") is None

        # 3. Resume stale ARAC response -> must NOT reinstall P or return hash-old
        release.set()
        with pytest.raises(arac_client.AracApiError):
            await hash_task

        assert deps.get_in_memory_plate_by_kapino("C-466") is None
        assert deps.is_vehicle_plate_invalidated("C466") is True
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") is None
        assert vehicle_cache.get_vehicle("34ARC01") is None
        bus_live, kap_live = await deps.find_bus_in_fleet_async("34ARC01")
        assert bus_live is None and kap_live is None

        # 4. Direct door-number lookup still succeeds with a valid hash
        monkeypatch.setattr(
            arac_client.AracClient,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [
                        {
                            "doorNumber": "C-466",
                            "plate": "34 ARC 01",
                            "value": "hash-direct-door",
                        }
                    ],
                }
            ),
        )
        assert await client.get_vehicle_hash("C-466") == "hash-direct-door"
        # Even fresh stale ARAC directory payload must not resurrect live-invalidated C466 -> P
        assert deps.get_in_memory_plate_by_kapino("C-466") is None
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") is None

    @pytest.mark.asyncio
    async def test_arac_suggestions_revalidate_upstream_and_sqlite_pairs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """MEDIUM 1: Both upstream ARAC and SQLite fallback suggestions enforce centralized ownership validation."""
        # Seed SQLite with stale C-466 -> 34 OLD 01, while RAM has authoritative live C-466 -> 34 NEW 02
        vehicle_cache.upsert_vehicle("C-466", plate="34 OLD 01")
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 NEW 02",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        # Re-inject stale SQLite row directly to simulate un-flushed/stale DB state
        conn = vehicle_cache.get_db_connection()
        with vehicle_cache._write_lock, conn:
            conn.execute(
                "UPDATE vehicle_cache SET plate = ?, clean_plate = ? WHERE clean_kapino = ?",
                ("34 OLD 01", "34OLD01", "C466"),
            )

        monkeypatch.setattr(
            "app.routers.arac._get_shared_or_temp_session", lambda: (MagicMock(), False)
        )
        client = TestClient(app)

        # 1. Upstream failure -> SQLite fallback rejects stale plate-only search, retains door match with live plate
        monkeypatch.setattr(
            arac_client.AracClient,
            "_post_json",
            AsyncMock(side_effect=arac_client.AracApiError("down", status_code=503)),
        )
        r_old_fb = client.get("/v1/arac/suggest?q=34OLD01")
        assert r_old_fb.status_code == 200
        assert r_old_fb.json() == []

        r_door_fb = client.get("/v1/arac/suggest?q=C-466")
        assert r_door_fb.status_code == 200
        assert r_door_fb.json() == [
            {"doorNumber": "C-466", "plate": "34 NEW 02", "source": "cache"}
        ]

        # 2. Upstream success returning stale pair -> drops stale plate-only hit, updates door hit to live plate
        monkeypatch.setattr(
            arac_client.AracClient,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [{"doorNumber": "C-466", "plate": "34 OLD 01"}],
                }
            ),
        )
        r_old_up = client.get("/v1/arac/suggest?q=34OLD01")
        assert r_old_up.status_code == 200
        assert r_old_up.json() == []

        r_door_up = client.get("/v1/arac/suggest?q=C-466")
        assert r_door_up.status_code == 200
        assert r_door_up.json() == [{"doorNumber": "C-466", "plate": "34 NEW 02", "source": "arac"}]

        # 3. Invalidated vehicle (no authoritative plate): door match keeps blank plate, plate search drops it
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 NEW 02",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:01:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        await deps.flush_plate_writes(timeout=3.0)
        r_inv_door = client.get("/v1/arac/suggest?q=C-466")
        assert r_inv_door.status_code == 200
        assert r_inv_door.json() == [{"doorNumber": "C-466", "plate": "", "source": "arac"}]

    @pytest.mark.asyncio
    async def test_announcement_error_with_explicit_total_preserves_stale_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """MEDIUM 2: Error pages carrying totalItems=0 or later-page totals must fail strict parsing and keep stale cache."""
        # 1. Direct parser verification for explicit totalItems error pages & malformed percent escapes
        with pytest.raises(IettApiError):
            iett_scraper._parse_official_announcements_html(
                '<input id="totalItems" value="0"><div>503 Service Unavailable Duyuru bulunamadı</div>',
                page=0,
                strict=True,
            )
        with pytest.raises(IettApiError):
            iett_scraper._parse_official_announcements_html(
                '<input id="totalItems" value="25"><div>503 Service Unavailable</div>',
                page=2,
                strict=True,
            )
        with pytest.raises(IettApiError):
            iett_scraper._parse_official_announcements_html(
                '<input id="totalItems" value="0"><div>Please log in to continue</div>',
                page=0,
                strict=True,
            )

        # Legitimate empty & end-of-pagination HTML remains accepted
        assert iett_scraper._parse_official_announcements_html(
            '<input id="totalItems" value="0"><div>Duyuru bulunamadı</div>',
            page=0,
            strict=True,
        ) == {"page": 0, "total_items": 0, "items": []}
        assert iett_scraper._parse_official_announcements_html(
            '<input id="totalItems" value="25">',
            page=2,
            strict=True,
        ) == {"page": 2, "total_items": 25, "items": []}

        # Malformed percent escapes outside final item ID are rejected too
        assert iett_scraper._validate_announcement_href("/tr/Announcement%ZZ/12345") == ("", "")
        assert iett_scraper._validate_announcement_href("/tr/Announcement/12345?next=%2") == (
            "",
            "",
        )
        good_url, good_id = iett_scraper._validate_announcement_href(
            "/tr/Announcement%20List/12345?a=%20"
        )
        assert good_url == "https://iett.istanbul/tr/Announcement%20List/12345?a=%20"
        assert good_id == "12345"

        # 2. Router integration: background refresh with explicit-total error page preserves stale cache
        stale_payload = {
            "page": 0,
            "total_items": 1,
            "items": [
                {
                    "id": "9001",
                    "title": "Valid Stale Notice",
                    "date": "20.12.2026",
                    "url": "https://iett.istanbul/tr/Announcement/9001",
                }
            ],
        }
        now = time.monotonic()
        # Seed cache as expired-fresh but still within stale_ttl window (4-tuple store entry)
        _store["announcements:official:0"] = (stale_payload, now - 10.0, now + 600.0, now - 20.0)

        class _FakeStreamContent:
            def __init__(self, body: bytes) -> None:
                self._chunks = [body]

            async def read(self, _n: int = -1) -> bytes:
                return self._chunks.pop(0) if self._chunks else b""

        class _FakeHttpResp:
            def __init__(self, body: bytes, status: int = 200) -> None:
                self.status = status
                self.headers: dict[str, str] = {"Content-Type": "text/html; charset=utf-8"}
                self.content = _FakeStreamContent(body)

            async def __aenter__(self) -> _FakeHttpResp:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            def get_encoding(self) -> str:
                return "utf-8"

        parse_calls: list[str] = []
        orig_parse = iett_scraper._parse_official_announcements_html
        loop = asyncio.get_running_loop()
        parse_done = asyncio.Event()

        def _spy_parse(html: str, page: int, *, strict: bool = False) -> dict[str, Any]:
            parse_calls.append(html)
            try:
                return orig_parse(html, page, strict=strict)
            finally:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(parse_done.set)

        monkeypatch.setattr(iett_scraper, "_parse_official_announcements_html", _spy_parse)

        error_html = (
            b'<input id="totalItems" value="0"><div>503 Service Unavailable Duyuru bulunamadi</div>'
        )
        valid_html = (
            b'<input id="totalItems" value="1">'
            b'<a class="mini-news-row" href="/tr/Announcement/9002">'
            b'<span class="date">21.12.2026</span>'
            b'<span class="info">Fresh Valid Notice</span>'
            b"</a>"
        )
        current_body = [error_html]

        fake_session = MagicMock()
        fake_session.post = MagicMock(side_effect=lambda *a, **kw: _FakeHttpResp(current_body[0]))
        app.dependency_overrides[deps.get_session] = lambda: fake_session
        try:
            # 2a. Explicit-total error HTML reaches the real parser, fails strict validation,
            # and preserves the stale cache instead of overwriting with [].
            client = TestClient(app)
            r1 = client.get("/v1/announcements/official?page=0")
            assert r1.status_code == 200
            assert r1.json() == stale_payload

            # Drive refresh deterministically via the real fetch path too
            with pytest.raises(IettApiError):
                await iett_scraper.fetch_official_announcements(
                    page=0, session=fake_session, raise_on_error=True
                )
            assert len(parse_calls) >= 1
            assert any("503 Service Unavailable" in h for h in parse_calls)

            r2 = client.get("/v1/announcements/official?page=0")
            assert r2.status_code == 200
            assert r2.json() == stale_payload

            # 2b. Positive control: valid replacement HTML via the SAME response fake replaces stale cache
            current_body[0] = valid_html
            _store.pop("announcements:official:0", None)
            r3 = client.get("/v1/announcements/official?page=0")
            assert r3.status_code == 200
            assert r3.json() == {
                "page": 0,
                "total_items": 1,
                "items": [
                    {
                        "id": "9002",
                        "title": "Fresh Valid Notice",
                        "date": "21.12.2026",
                        "url": "https://iett.istanbul/tr/Announcement/9002",
                    }
                ],
            }
        finally:
            app.dependency_overrides.pop(deps.get_session, None)

    @pytest.mark.asyncio
    async def test_mixed_displacement_clear_lookup_scales_linearly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """MEDIUM 3: Outstanding-clear lookups must use O(1) secondary indexes with zero linear store scans."""

        class _CountingDict(dict):
            def __init__(self) -> None:
                super().__init__()
                self.iter_count = 0

            def __iter__(self) -> Any:
                self.iter_count += 1
                return super().__iter__()

            def items(self) -> Any:
                self.iter_count += 1
                return super().items()

            def keys(self) -> Any:
                self.iter_count += 1
                return super().keys()

            def values(self) -> Any:
                self.iter_count += 1
                return super().values()

        pending_counted = _CountingDict()
        deferred_counted = _CountingDict()
        monkeypatch.setattr(deps, "_pending_plate_clears", pending_counted)
        monkeypatch.setattr(deps, "_deferred_plate_clears", deferred_counted)

        # Populate 500 persisted vehicles and 500 mixed pending + deferred clears
        for i in range(500):
            ck = f"C{i:04d}"
            cp = f"34LIN{i:03d}"
            deps._persisted_plate_mappings[ck] = f"34 LIN {i:03d}"
            deps._persisted_plate_owner[cp] = ck
            deps._persisted_plate_seq[ck] = i + 1
            if i % 2 == 0:
                deps._set_clear_op(
                    deps._pending_plate_clears,
                    deps.PlateClearOp("displace_other", f"X{i:04d}", f"34OTH{i:03d}"),
                    i + 1,
                )
            else:
                deps._set_clear_op(
                    deps._deferred_plate_clears,
                    deps.PlateClearOp("door_not_plate", f"Y{i:04d}", f"34OTH{i:03d}"),
                    i + 1,
                )

        # Reset counters after setup and query all 500 vehicles
        pending_counted.iter_count = 0
        deferred_counted.iter_count = 0

        for i in range(500):
            ck = f"C{i:04d}"
            cp = f"34LIN{i:03d}"
            assert deps._has_outstanding_plate_clear(ck, cp) is False
            assert deps._should_persist_plate_write(ck, f"34 LIN {i:03d}") is False

        # Positive O(1) hits for each scope
        assert deps._has_outstanding_plate_clear("C0001", "34OTH000") is True
        assert deps._has_outstanding_plate_clear("X0000", "34OTH000") is False
        assert deps._has_outstanding_plate_clear("Y0001", "34DIFF99") is True
        assert deps._has_outstanding_plate_clear("Y0001", "34OTH001") is False

        assert pending_counted.iter_count == 0
        assert deferred_counted.iter_count == 0
        _assert_clear_index_invariants()

    @pytest.mark.asyncio
    async def test_legacy_duplicate_plate_aliases_are_ambiguous_until_reclaimed(self) -> None:
        """MEDIUM 4: Legacy duplicate clean_plate SQLite rows are rejected until a verified claim heals them."""
        now = time.time()
        conn = vehicle_cache.get_db_connection()
        with vehicle_cache._write_lock, conn:
            conn.execute(
                """
                INSERT INTO vehicle_cache (
                    clean_kapino, door_number, plate, clean_plate, hash_value, hash_updated_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?), (?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    "C466",
                    "C-466",
                    "34 LEG 01",
                    "34LEG01",
                    "HASH_466",
                    now,
                    now - 10,
                    "C467",
                    "C-467",
                    "34 LEG 01",
                    "34LEG01",
                    "HASH_467",
                    now,
                    now,
                ),
            )

        # Reverse plate lookup is ambiguous -> None
        assert vehicle_cache.get_vehicle("34LEG01") is None
        # Door lookups preserve hashes while stripping ambiguous plate
        row_466 = vehicle_cache.get_vehicle("C-466")
        assert row_466 is not None
        assert row_466["plate"] is None and row_466["clean_plate"] is None
        assert row_466["hash_value"] == "HASH_466"

        bulk = vehicle_cache.get_vehicles_by_clean_kapinos(["C466", "C467"])
        assert bulk["C466"]["plate"] is None and bulk["C466"]["hash_value"] == "HASH_466"
        assert bulk["C467"]["plate"] is None and bulk["C467"]["hash_value"] == "HASH_467"

        assert vehicle_cache.search_vehicles("34LEG01") == []
        door_hits = vehicle_cache.search_vehicles("C466")
        assert len(door_hits) == 1 and door_hits[0]["plate"] is None

        async_plates = await deps.get_plates_by_kapinos_async(["C-466", "C-467"])
        assert async_plates == {"C-466": None, "C-467": None}

        # Verified live claim heals SQLite ownership while preserving displaced vehicle's hash
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 LEG 01",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:05:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)

        healed_owner = vehicle_cache.get_vehicle("34LEG01")
        assert healed_owner is not None and healed_owner["clean_kapino"] == "C467"
        healed_466 = vehicle_cache.get_vehicle("C-466")
        assert healed_466 is not None
        assert healed_466["plate"] is None
        assert healed_466["hash_value"] == "HASH_466"
        healed_467 = vehicle_cache.get_vehicle("C-467")
        assert healed_467 is not None
        assert healed_467["plate"] == "34 LEG 01"
        assert healed_467["hash_value"] == "HASH_467"

    @pytest.mark.asyncio
    async def test_cached_route_buses_reconcile_authoritative_reassignment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """MEDIUM 5: Cached route responses drop authoritatively reassigned buses while preserving stale fallback."""
        monkeypatch.setattr(routes_router, "get_session", lambda: MagicMock())
        monkeypatch.setattr(
            routes_router,
            "get_route_metadata",
            AsyncMock(return_value=[]),
        )
        soap_mock = AsyncMock(
            return_value=[
                BusPosition(
                    kapino="C-466",
                    plate="34 OLD 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                ),
                BusPosition(
                    kapino="C-468",
                    plate="34 STAY 01",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:00:00",
                    route_code="500T",
                ),
            ]
        )
        monkeypatch.setattr(IettClient, "get_route_buses", soap_mock)

        client = TestClient(app)

        # 1. Warm 500T route cache
        r1 = client.get("/v1/routes/500T/buses")
        assert r1.status_code == 200
        first = r1.json()
        assert {b["kapino"] for b in first} == {"C-466", "C-468"}
        assert soap_mock.await_count == 1

        # 2. Full fleet snapshot moves C-466 to 14M with a new plate and updates C-468's plate on 500T
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 NEW 02",
                    latitude=41.05,
                    longitude=29.05,
                    last_seen="10:02:00",
                    route_code="14M",
                ),
                BusPosition(
                    kapino="C-468",
                    plate="34 STAY 02",
                    latitude=41.021,
                    longitude=29.021,
                    last_seen="10:02:00",
                    route_code="500T",
                ),
            ],
            is_full_snapshot=True,
        )

        # 3. Cached 500T request excludes reassigned C-466 and keeps updated C-468
        r2 = client.get("/v1/routes/500T/buses")
        assert r2.status_code == 200
        second = r2.json()
        assert soap_mock.await_count == 1
        assert [b["kapino"] for b in second] == ["C-468"]
        assert second[0]["plate"] == "34 STAY 02"

        # 4. Unknown fleet membership (empty RAM fleet) preserves stale cached fallback
        deps.clear_fleet_store()
        deps.reopen_plate_writes()
        r3 = client.get("/v1/routes/500T/buses")
        assert r3.status_code == 200
        third = r3.json()
        assert soap_mock.await_count == 1
        assert {b["kapino"] for b in third} == {"C-466", "C-468"}
