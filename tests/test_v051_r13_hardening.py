"""Round 13 hardening regressions for iett-middle v0.5.1.

Covers Astra R13 findings:
- H1: Cross-vehicle live plate ordering + deterministic in-batch collision resolution.
- H2: Transactional SQLite displaced-plate invalidation preserving hashes + RAM/pending sync.
- M1: ARAC historical plate replacements superseding in-flight SQLite reads & cached arrivals.
- M2: Full/partial batch collisions cleanly releasing previous reverse live ownership.
- M3: HTML scraper rejecting HTTP 200 error shells while preserving valid stale caches & empty states.
- M4: ARAC suggestion scalar/identity validation falling back to SQLite when all items are unusable.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app import deps
from app.main import app
from app.models.bus import BusPosition
from app.services import iett_scraper, ntcapi_client, vehicle_cache
from app.services.cache import _store
from app.services.iett_client import IettApiError

_CLEAN_RE = re.compile(r"[^A-Z0-9]")


def _assert_plate_index_invariants() -> None:
    """Verify forward/reverse plate index consistency across RAM tables."""
    # Every reverse live owner must match its forward _known_plate_mappings entry
    # and must NOT simultaneously be marked historical.
    for clean_p, owner_k in deps._live_plate_owner.items():
        assert owner_k not in deps._known_plate_is_historical, (
            f"Live owner {owner_k} for {clean_p} is also marked historical"
        )
        known_p = deps._known_plate_mappings.get(owner_k)
        assert isinstance(known_p, str) and _CLEAN_RE.sub("", known_p.upper()) == clean_p, (
            f"Stale reverse live owner {clean_p}->{owner_k}, forward={known_p!r}"
        )

    # Every non-historical _known_plate_mappings entry must match _live_plate_owner
    for clean_k, plate in deps._known_plate_mappings.items():
        clean_p = _CLEAN_RE.sub("", plate.upper())
        if clean_k in deps._known_plate_is_historical:
            assert clean_p in deps._historical_plate_owners
            assert clean_k in deps._historical_plate_owners[clean_p]
            assert deps._live_plate_owner.get(clean_p) != clean_k
        else:
            assert deps._live_plate_owner.get(clean_p) == clean_k, (
                f"Forward live mapping {clean_k}->{plate} missing in _live_plate_owner"
            )

    # Every _plate_fleet entry must match its bus's actual plate
    for clean_p, bus in deps._plate_fleet.items():
        pl = bus.get("plate")
        assert isinstance(pl, str) and _CLEAN_RE.sub("", pl.upper()) == clean_p


class _FakeHtmlResponse:
    def __init__(self, body: str, status: int = 200) -> None:
        self.status = status
        self._body = body.encode("utf-8")
        self.headers = {"content-type": "text/html; charset=utf-8"}
        self.content = self._Stream(self._body)

    class _Stream:
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._sent = False

        async def readany(self) -> bytes:
            if self._sent:
                return b""
            self._sent = True
            return self._data

    async def __aenter__(self) -> _FakeHtmlResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


class TestR13Hardening:
    @pytest.mark.asyncio
    async def test_delayed_live_claim_cannot_displace_newer_owner(self) -> None:
        """H1: Older delayed explicit claim cannot reclaim a reassigned plate; batch collisions pick newest."""
        deps.clear_fleet_store()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()

        # 1. C-466 owns 34 ABC 99 at 10:00:00
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 ABC 99",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                ),
                BusPosition(
                    kapino="C-467",
                    plate=None,
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:00:00",
                    route_code="15F",
                ),
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        _assert_plate_index_invariants()

        # Capture generation/revision for an earlier-started fleet poll
        gen_before = deps.get_fleet_generation()
        rev_before = deps.get_plate_mapping_revision()

        # 2. C-467 claims 34 ABC 99 at 10:02:00 through an arrival observation
        accepted = deps.record_plate_mapping(
            "C-467",
            "34 ABC 99",
            expected_gen=gen_before,
            expected_plate_rev=rev_before,
            observation_ts="10:02:00",
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert accepted == "34 ABC 99"
        assert deps._live_plate_owner.get("34ABC99") == "C467"
        assert deps._fleet["C-466"]["plate"] is None
        assert deps._fleet["C-467"]["plate"] == "34 ABC 99"
        _assert_plate_index_invariants()

        # 3. Earlier-started fleet request completes with C-466 explicitly reporting 34 ABC 99 at 10:01:00
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 ABC 99",
                    latitude=41.015,
                    longitude=29.015,
                    last_seen="10:01:00",
                    route_code="500T",
                ),
                BusPosition(
                    kapino="C-467",
                    plate=None,
                    latitude=41.021,
                    longitude=29.021,
                    last_seen="10:01:00",
                    route_code="15F",
                ),
            ],
            is_full_snapshot=True,
            expected_gen=gen_before,
            expected_plate_rev=rev_before,
        )
        await deps.flush_plate_writes(timeout=3.0)

        # C-467 MUST keep 34 ABC 99; C-466 keeps its newer 10:01:00 position without reclaiming the plate
        assert deps._live_plate_owner.get("34ABC99") == "C467"
        assert deps._fleet["C-467"]["plate"] == "34 ABC 99"
        assert deps._fleet["C-466"]["plate"] is None
        assert deps._fleet["C-466"]["latitude"] == pytest.approx(41.015)
        assert (vehicle_cache.get_vehicle("34ABC99") or {}).get("clean_kapino") == "C467"
        _assert_plate_index_invariants()

        # Even a direct call without expected_plate_rev carrying an older timestamp must not steal ownership
        rejected = deps.record_plate_mapping("C-466", "34 ABC 99", observation_ts="10:01:30")
        assert rejected is None
        assert deps._live_plate_owner.get("34ABC99") == "C467"
        _assert_plate_index_invariants()

        # 4. Single-snapshot competing claims: newest timestamp wins regardless of list order
        for order in (
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 XYZ 77",
                    latitude=41.03,
                    longitude=29.03,
                    last_seen="10:05:00",
                    route_code="500T",
                ),
                BusPosition(
                    kapino="C-467",
                    plate="34 XYZ 77",
                    latitude=41.04,
                    longitude=29.04,
                    last_seen="10:04:00",
                    route_code="15F",
                ),
            ],
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 XYZ 77",
                    latitude=41.04,
                    longitude=29.04,
                    last_seen="10:04:00",
                    route_code="15F",
                ),
                BusPosition(
                    kapino="C-466",
                    plate="34 XYZ 77",
                    latitude=41.03,
                    longitude=29.03,
                    last_seen="10:05:00",
                    route_code="500T",
                ),
            ],
        ):
            deps.clear_fleet_store()
            vehicle_cache.clear_cache()
            deps.update_fleet(order, is_full_snapshot=True)
            await deps.flush_plate_writes(timeout=3.0)
            assert deps._live_plate_owner.get("34XYZ77") == "C466"
            assert deps._fleet["C-466"]["plate"] == "34 XYZ 77"
            assert deps._fleet["C-467"]["plate"] is None
            assert deps._fleet["C-467"]["latitude"] == pytest.approx(41.04)
            assert (vehicle_cache.get_vehicle("34XYZ77") or {}).get("clean_kapino") == "C466"
            _assert_plate_index_invariants()

    @pytest.mark.asyncio
    async def test_reassigned_plate_has_single_owner_after_ram_restart(self) -> None:
        """H2: SQLite transactionally clears displaced owner's plate while preserving hashes & restart lookup."""
        deps.clear_fleet_store()
        _store.clear()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()

        # 1. Assign 34 ABC 99 to C-466 and persist a vehicle hash for C-466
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
        await deps.persist_arac_vehicles_batch(
            [{"doorNumber": "C-466", "plate": "34 ABC 99", "value": "hash-c466-keep"}]
        )
        assert (vehicle_cache.get_vehicle("34ABC99") or {}).get("clean_kapino") == "C466"

        # 2. Next full snapshot reassigns 34 ABC 99 to C-467
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 ABC 99",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:02:00",
                    route_code="15F",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        _assert_plate_index_invariants()

        # SQLite MUST have ONLY C-467 owning 34 ABC 99, while C-466 retains its hash_value
        owner_row = vehicle_cache.get_vehicle("34ABC99")
        assert owner_row is not None and owner_row["clean_kapino"] == "C467"
        displaced_row = vehicle_cache.get_vehicle("C-466")
        assert displaced_row is not None
        assert displaced_row["plate"] is None
        assert displaced_row["hash_value"] == "hash-c466-keep"

        # ARAC suggestion SQLite search returns ONLY C-467
        search_hits = vehicle_cache.search_vehicles("34ABC99", limit=10)
        assert [h["clean_kapino"] for h in search_hits] == ["C467"]

        # Conflicting ARAC update for displaced C-466 must NOT wipe C-467's live plate in SQLite,
        # while still updating C-466's hash_value.
        await deps.persist_arac_vehicles_batch(
            [{"doorNumber": "C-466", "plate": "34 ABC 99", "value": "hash-c466-v2"}]
        )
        assert (vehicle_cache.get_vehicle("34ABC99") or {}).get("clean_kapino") == "C467"
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") is None
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("hash_value") == "hash-c466-v2"

        # 3. Simulate RAM restart + plate-less positions for both vehicles
        deps.clear_fleet_store()
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate=None,
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:03:00",
                    route_code="500T",
                ),
                BusPosition(
                    kapino="C-467",
                    plate=None,
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:03:00",
                    route_code="15F",
                ),
            ],
            is_full_snapshot=True,
        )
        bus, kap = await deps.find_bus_in_fleet_async("34ABC99")
        assert bus is not None and kap == "C-467"

        # 4. Verify write-suppression reconciliation: if C-466 legitimately reclaims 34 ABC 99 later,
        # the write is NOT suppressed by stale _persisted_plate_mappings state.
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 ABC 99",
                    latitude=41.05,
                    longitude=29.05,
                    last_seen="10:05:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert (vehicle_cache.get_vehicle("34ABC99") or {}).get("clean_kapino") == "C466"
        assert (vehicle_cache.get_vehicle("C-467") or {}).get("plate") is None
        _assert_plate_index_invariants()

    @pytest.mark.asyncio
    async def test_arac_replacement_supersedes_inflight_and_cached_history(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M1: ARAC replacement tracks history independently of RAM, beating in-flight reads & cached arrivals."""
        deps.clear_fleet_store()
        _store.clear()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()

        # Seed SQLite ONLY (RAM has no historical alias for C-466)
        vehicle_cache.upsert_vehicle("C-466", plate="34 OLD 01")
        assert "C466" not in deps._known_plate_mappings
        assert "C466" not in deps._known_plate_is_historical

        # Part A: In-flight SQLite batch read paused while ARAC replaces 34 OLD 01 -> 34 NEW 02
        entered = asyncio.Event()
        release = asyncio.Event()
        hist_rev_before = deps.get_historical_plate_revision()

        async def _paused_read(fn: Any, *args: Any) -> Any:
            entered.set()
            await release.wait()
            return {"C466": {"clean_kapino": "C466", "door_number": "C-466", "plate": "34 OLD 01"}}

        monkeypatch.setattr(deps, "run_tracked_vehicle_read", _paused_read)

        lookup_task = asyncio.create_task(deps.get_plates_by_kapinos_async(["C-466"]))
        await entered.wait()

        # ARAC commits replacement Q while C-466 is NOT yet in _known_plate_is_historical
        await deps.persist_arac_vehicles_batch(
            [{"doorNumber": "C-466", "plate": "34 NEW 02", "value": "hash-new"}]
        )
        release.set()

        batch_res = await lookup_task
        assert batch_res["C-466"] == "34 NEW 02"
        assert deps.get_in_memory_plate_by_kapino("C-466") == "34 NEW 02"
        # Late historical write with stale hist_rev_before must not revert to 34 OLD 01
        assert (
            deps.record_plate_mapping(
                "C-466",
                "34 OLD 01",
                expected_hist_rev=hist_rev_before,
                is_historical=True,
            )
            == "34 NEW 02"
        )
        _assert_plate_index_invariants()

        # Part B: Cached arrival enriched solely from SQLite immediately reflects ARAC replacement
        deps.clear_fleet_store()
        _store.clear()
        vehicle_cache.clear_cache()
        vehicle_cache.upsert_vehicle("C-466", plate="34 OLD 01")
        monkeypatch.undo()

        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            ntcapi_client,
            "get_stop_arrivals",
            AsyncMock(
                return_value=[
                    {
                        "hatkodu": "500T",
                        "hatadi": "TUZLA - CEVİZLİBAĞ",
                        "kapino": "C-466",
                        "dakika": 4,
                        "saat": "10:04",
                        "son_konum": "41.01,29.01",
                        "son_konum_saati": "10:00:00",
                    }
                ]
            ),
        )
        monkeypatch.setattr(
            ntcapi_client, "get_bus_location", AsyncMock(return_value=None)
        )

        client = TestClient(app)
        resp1 = client.get("/v1/stops/12345/arrivals")
        assert resp1.status_code == 200
        assert resp1.json()[0]["plate"] == "34 OLD 01"
        assert "C466" not in deps._known_plate_is_historical

        # ARAC replaces C-466's plate to 34 NEW 02
        await deps.persist_arac_vehicles_batch(
            [{"doorNumber": "C-466", "plate": "34 NEW 02"}]
        )
        # Cached hit MUST return 34 NEW 02 (never stale cached 34 OLD 01)
        resp2 = client.get("/v1/stops/12345/arrivals")
        assert resp2.status_code == 200
        assert resp2.json()[0]["plate"] == "34 NEW 02"

        # Cross-vehicle ARAC reassignment: if ARAC assigns 34 NEW 02 to C-467, C-466 cached arrival strips it
        await deps.persist_arac_vehicles_batch(
            [{"doorNumber": "C-467", "plate": "34 NEW 02"}]
        )
        resp3 = client.get("/v1/stops/12345/arrivals")
        assert resp3.status_code == 200
        assert resp3.json()[0]["plate"] is None
        _assert_plate_index_invariants()

    @pytest.mark.asyncio
    async def test_batch_collision_releases_previous_reverse_owner(self) -> None:
        """M2: Colliding full and partial snapshots release loser's prior reverse ownership."""
        for is_full in (True, False):
            deps.clear_fleet_store()
            vehicle_cache.reopen_connection()
            vehicle_cache.clear_cache()

            # 1. Vehicle A initially owns live plate Q (34 QQQ 01)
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
            assert deps._live_plate_owner.get("34QQQ01") == "C466"
            _assert_plate_index_invariants()

            # 2. A and B both claim plate P (34 PPP 02) in one batch; B has newer timestamp
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 PPP 02",
                        latitude=41.011,
                        longitude=29.011,
                        last_seen="10:01:00",
                        route_code="500T",
                    ),
                    BusPosition(
                        kapino="C-467",
                        plate="34 PPP 02",
                        latitude=41.021,
                        longitude=29.021,
                        last_seen="10:02:00",
                        route_code="15F",
                    ),
                ],
                is_full_snapshot=is_full,
            )
            await deps.flush_plate_writes(timeout=3.0)

            assert deps._fleet["C-467"]["plate"] == "34 PPP 02"
            assert deps._fleet["C-466"]["plate"] is None
            assert deps._live_plate_owner.get("34PPP02") == "C467"
            assert "34QQQ01" not in deps._live_plate_owner
            _assert_plate_index_invariants()

            # 3. Legitimate historical lookup/assignment for Q must NOT be blocked by stale reverse owner
            accepted_hist = deps.record_plate_mapping("C-468", "34 QQQ 01", is_historical=True)
            assert accepted_hist == "34 QQQ 01"
            assert deps.resolve_valid_plate_for_response("C-468", "34 QQQ 01") == "34 QQQ 01"
            _assert_plate_index_invariants()

    @pytest.mark.asyncio
    async def test_scraper_http_200_error_shell_preserves_stale(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M3: Unrecognized HTTP 200 HTML error shells raise errors and preserve stale caches."""
        _store.clear()
        now = time.monotonic()

        # Seed expired-but-stale cache entries for both footnotes and official announcements
        stale_notes = {"KÖPRÜBAŞI KALKIŞ": {"H": {"06:10": "-1"}}}
        _store["official_notes:500T"] = (stale_notes, now - 10.0, now + 3600.0, now - 100.0)
        stale_ann = {
            "page": 0,
            "total_items": 1,
            "items": [
                {
                    "id": "42",
                    "title": "Planlı Bakım",
                    "date": "20.12.2026",
                    "url": "https://iett.istanbul/tr/Announcement/42",
                }
            ],
        }
        _store["announcements:official:0"] = (stale_ann, now - 10.0, now + 3600.0, now - 100.0)

        error_shell = (
            "<html><head><title>503 Service Unavailable</title></head>"
            "<body><h1>503 Service Temporarily Unavailable</h1>"
            "<p>The upstream service is currently undergoing maintenance.</p></body></html>"
        )
        fake_session = MagicMock()
        fake_session.post = MagicMock(
            side_effect=lambda *args, **kwargs: _FakeHtmlResponse(error_shell, status=200)
        )

        # Strict direct fetches raise IettApiError specifically on unrecognized HTML structure
        with pytest.raises(IettApiError, match="Unrecognized IETT footnotes HTML payload"):
            await iett_scraper._fetch_official_footnotes(
                "500T", fake_session, raise_on_error=True
            )
        with pytest.raises(
            IettApiError, match="Unrecognized IETT official announcements HTML payload"
        ):
            await iett_scraper.fetch_official_announcements(
                page=0, session=fake_session, raise_on_error=True
            )

        # 1. Footnotes must preserve stale data when upstream serves an HTTP 200 error shell
        notes_result = await iett_scraper.get_official_footnotes("500T", fake_session)
        assert notes_result == stale_notes
        assert _store["official_notes:500T"][0] == stale_notes

        # 2. Official announcements endpoint must preserve valid stale entry on HTTP 200 error shell
        app.dependency_overrides[deps.get_session] = lambda: fake_session
        try:
            client = TestClient(app)
            resp = client.get("/v1/announcements/official?page=0")
        finally:
            app.dependency_overrides.pop(deps.get_session, None)
        assert resp.status_code == 200
        body = resp.json()
        assert body["total_items"] == 1
        assert body["items"][0]["id"] == "42"
        assert _store["announcements:official:0"][0] == stale_ann

        # 3. Legitimate empty Turkish responses are still accepted cleanly
        empty_notes_session = MagicMock()
        empty_notes_session.post = MagicMock(
            side_effect=lambda *args, **kwargs: _FakeHtmlResponse(
                "<div>Bu hat için sefer bulunamadı</div>", status=200
            )
        )
        assert (
            await iett_scraper._fetch_official_footnotes(
                "999X", empty_notes_session, raise_on_error=True
            )
            == {}
        )

        empty_ann_session = MagicMock()
        empty_ann_session.post = MagicMock(
            side_effect=lambda *args, **kwargs: _FakeHtmlResponse(
                '<div><input id="totalItems" value="0" /></div>', status=200
            )
        )
        empty_ann = await iett_scraper.fetch_official_announcements(
            page=0, session=empty_ann_session, raise_on_error=True
        )
        assert empty_ann == {"page": 0, "total_items": 0, "items": []}

    @pytest.mark.asyncio
    async def test_arac_unusable_suggestions_fall_back_to_sqlite(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M4: Non-scalar/empty-identifier ARAC suggestions fall back to SQLite; genuine [] stays []."""
        deps.clear_fleet_store()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()
        vehicle_cache.upsert_vehicle("C-466", plate="34 ABC 99")

        monkeypatch.setattr(
            "app.routers.arac._get_shared_or_temp_session", lambda: (MagicMock(), False)
        )
        client = TestClient(app)

        # 1. Nonempty upstream list containing only unusable records (bool, dict/list, punctuation/blank)
        unusable_payload = {
            "isSuccess": True,
            "data": [
                {"doorNumber": True, "plate": False},
                {"doorNumber": {}, "plate": []},
                {"doorNumber": "   ", "plate": "---"},
                {"doorNumber": None, "plate": None},
            ],
        }
        monkeypatch.setattr(
            "app.services.arac_client.AracClient._post_json",
            AsyncMock(return_value=unusable_payload),
        )
        resp = client.get("/v1/arac/suggest?q=C-466")
        assert resp.status_code == 200
        assert resp.json() == [{"doorNumber": "C-466", "plate": "34 ABC 99", "source": "cache"}]

        # 2. Genuine empty list from ARAC must remain HTTP 200 []
        monkeypatch.setattr(
            "app.services.arac_client.AracClient._post_json",
            AsyncMock(return_value={"isSuccess": True, "data": []}),
        )
        resp_empty = client.get("/v1/arac/suggest?q=C-466")
        assert resp_empty.status_code == 200
        assert resp_empty.json() == []

        # 3. Mixed valid and invalid records keep valid ones and strip punctuation-only fields
        mixed_payload = {
            "isSuccess": True,
            "data": [
                {"doorNumber": True, "plate": "34 BAD 01"},
                {"doorNumber": "C-466", "plate": "---"},
                {"doorNumber": "C-467", "plate": "34 OK 02"},
            ],
        }
        monkeypatch.setattr(
            "app.services.arac_client.AracClient._post_json",
            AsyncMock(return_value=mixed_payload),
        )
        resp_mixed = client.get("/v1/arac/suggest?q=C-46")
        assert resp_mixed.status_code == 200
        assert resp_mixed.json() == [
            {"doorNumber": "C-466", "plate": "", "source": "arac"},
            {"doorNumber": "C-467", "plate": "34 OK 02", "source": "arac"},
        ]

    def test_warm_full_update_scales_linearly_with_historical_aliases(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Scaling check: warm full updates stay O(N) as historical alias count grows 10x."""
        monkeypatch.setattr(deps, "_enqueue_plate_persist", lambda _pairs: None)

        def _measure(hist_count: int) -> float:
            deps.clear_fleet_store()
            for i in range(hist_count):
                deps.record_plate_mapping(f"H-{i:04d}", f"34 HS {1000 + i}", is_historical=True)
            buses = [
                BusPosition(
                    kapino=f"L-{i:04d}",
                    plate=f"34 LV {1000 + i}",
                    latitude=41.0 + (i % 100) * 1e-4,
                    longitude=29.0 + (i % 100) * 1e-4,
                    last_seen="10:00:00",
                    route_code="500T",
                )
                for i in range(500)
            ]
            deps.update_fleet(buses, is_full_snapshot=True)
            t0 = time.perf_counter()
            for tick in range(3):
                tick_buses = [
                    b.model_copy(update={"last_seen": f"10:00:0{tick + 1}"})
                    for b in buses
                ]
                deps.update_fleet(tick_buses, is_full_snapshot=True)
            return time.perf_counter() - t0

        t_small = _measure(50)
        t_large = _measure(500)
        # 10x historical aliases must NOT cause quadratic (10x) growth in warm full-update time
        assert t_large < max(t_small * 4.0, 0.25)
        _assert_plate_index_invariants()
