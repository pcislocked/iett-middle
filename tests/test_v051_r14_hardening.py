"""Round 14 hardening regressions for iett-middle v0.5.1.

Covers Astra R14 findings:
- H1: Duplicate missing-timestamp observations & malformed confirmations preserve valid provenance.
- H2: Coalesced reassignments & batch collisions preserve durable SQLite displacements + independent hash order.
- H3: Released plates retain bounded displacement history rejecting delayed pre-displacement claims.
- M1: SQLite-only cached arrivals stay invalidated after new owner moves; mixed batch lookups revalidate RAM hits.
- M2: 24h expiration by normalized identity & capacity eviction protect active fleet ownership.
- M3: Malformed scraper HTML (error tables, contradictory totalItems, script-only empty text) preserves stale caches.
- M4: Strict ARAC envelope checks (`isSuccess is True` + explicit list `data`) fall back to SQLite.
- M5: ARAC `get_vehicle_hash` prefers exact current matches & revalidates cached aliases after persistence.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app import deps
from app.main import app
from app.models.bus import BusPosition
from app.services import iett_parser, iett_scraper, ntcapi_client, vehicle_cache
from app.services.arac_client import AracClient
from app.services.cache import _store
from app.services.iett_client import IettApiError

_CLEAN_RE = re.compile(r"[^A-Z0-9]")


def _assert_full_plate_invariants() -> None:
    """Assert forward, reverse, historical, and active-fleet plate invariants across all RAM stores."""
    seen_active_plates: dict[str, str] = {}
    for k, bus in deps._fleet.items():
        clean_k = _CLEAN_RE.sub("", k.upper())
        assert deps._clean_fleet.get(clean_k) is bus
        pl = bus.get("plate")
        if isinstance(pl, str) and pl:
            clean_p = _CLEAN_RE.sub("", pl.upper())
            assert clean_p not in seen_active_plates, (
                f"Duplicate active plate {clean_p} on {seen_active_plates[clean_p]} and {clean_k}"
            )
            seen_active_plates[clean_p] = clean_k
            assert deps._plate_fleet.get(clean_p) is bus
            assert deps._known_plate_mappings.get(clean_k) == pl
            if clean_k not in deps._known_plate_is_historical:
                assert deps._live_plate_owner.get(clean_p) == clean_k

    for clean_p, owner_k in deps._live_plate_owner.items():
        assert owner_k not in deps._known_plate_is_historical
        known_p = deps._known_plate_mappings.get(owner_k)
        assert isinstance(known_p, str) and _CLEAN_RE.sub("", known_p.upper()) == clean_p
        if owner_k in deps._clean_fleet:
            assert deps._clean_fleet[owner_k].get("plate") == known_p
            assert deps._plate_fleet.get(clean_p) is deps._clean_fleet[owner_k]

    for clean_k, plate in deps._known_plate_mappings.items():
        clean_p = _CLEAN_RE.sub("", plate.upper())
        if clean_k in deps._known_plate_is_historical:
            assert clean_k in deps._historical_plate_owners.get(clean_p, set())
            assert deps._live_plate_owner.get(clean_p) != clean_k
        else:
            assert deps._live_plate_owner.get(clean_p) == clean_k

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


class TestR14Hardening:
    @pytest.mark.asyncio
    async def test_duplicate_missing_timestamp_preserves_newest_plate_claim(self) -> None:
        """H1: Empty/malformed duplicate timestamps & 'N/A' confirmations preserve valid provenance."""
        for order in (
            [
                {
                    "KapiNo": "C-466",
                    "Plaka": "34 DUP 01",
                    "Enlem": "41.01",
                    "Boylam": "29.01",
                    "Saat": "10:05:00",
                    "HatKodu": "500T",
                },
                {
                    "KapiNo": "C466",
                    "Plaka": "34 DUP 01",
                    "Enlem": "41.011",
                    "Boylam": "29.011",
                    "Saat": "",
                    "HatKodu": "500T",
                },
                {
                    "KapiNo": "C-467",
                    "Plaka": "34 DUP 01",
                    "Enlem": "41.02",
                    "Boylam": "29.02",
                    "Saat": "10:04:00",
                    "HatKodu": "15F",
                },
            ],
            [
                {
                    "KapiNo": "C466",
                    "Plaka": "34 DUP 01",
                    "Enlem": "41.011",
                    "Boylam": "29.011",
                    "Saat": "",
                    "HatKodu": "500T",
                },
                {
                    "KapiNo": "C-466",
                    "Plaka": "34 DUP 01",
                    "Enlem": "41.01",
                    "Boylam": "29.01",
                    "Saat": "10:05:00",
                    "HatKodu": "500T",
                },
                {
                    "KapiNo": "C-467",
                    "Plaka": "34 DUP 01",
                    "Enlem": "41.02",
                    "Boylam": "29.02",
                    "Saat": "10:04:00",
                    "HatKodu": "15F",
                },
            ],
        ):
            deps.clear_fleet_store()
            vehicle_cache.reopen_connection()
            vehicle_cache.clear_cache()

            soap_xml = (
                "<soap:Envelope xmlns:soap='http://schemas.xmlsoap.org/soap/envelope/'>"
                "<soap:Body><GetFiloAracKonum_jsonResponse xmlns='http://tempuri.org/'>"
                f"<GetFiloAracKonum_jsonResult>{json.dumps(order)}</GetFiloAracKonum_jsonResult>"
                "</GetFiloAracKonum_jsonResponse></soap:Body></soap:Envelope>"
            )
            parsed_buses = iett_parser.parse_all_fleet_xml(soap_xml)
            assert len(parsed_buses) == 3
            deps.update_fleet(parsed_buses, is_full_snapshot=True)
            await deps.flush_plate_writes(timeout=3.0)

            assert deps._live_plate_owner.get("34DUP01") == "C466"
            assert deps._clean_fleet["C466"]["plate"] == "34 DUP 01"
            assert deps._clean_fleet["C467"]["plate"] is None
            assert deps._known_plate_obs_ts.get("C466") == "10:05:00"
            _assert_full_plate_invariants()

        # Malformed same-plate confirmation ("N/A") MUST NOT erase stored valid timestamp "10:05:00"
        deps.record_plate_mapping("C-466", "34 DUP 01", observation_ts="N/A")
        assert deps._known_plate_obs_ts.get("C466") == "10:05:00"
        # Older explicit claimant at 10:04:30 must still be rejected
        assert deps.record_plate_mapping("C-467", "34 DUP 01", observation_ts="10:04:30") is None
        assert deps._live_plate_owner.get("34DUP01") == "C466"
        _assert_full_plate_invariants()

    @pytest.mark.asyncio
    async def test_coalesced_reassignment_preserves_displacement_after_restart(self) -> None:
        """H2: Coalesced B->P->Q, batch collision clears, write-suppression reclaim, and hash-only batch order."""
        deps.clear_fleet_store()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()

        # 1. Persist A -> P with hash metadata
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 COA 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.persist_arac_vehicles_batch(
            [{"doorNumber": "C-466", "plate": "34 COA 01", "value": "hash-A-keep"}]
        )
        assert (vehicle_cache.get_vehicle("34COA01") or {}).get("clean_kapino") == "C466"

        # 2. Accept B -> P, then BEFORE writer drains accept B -> Q
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 COA 01",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:02:00",
                    route_code="15F",
                )
            ],
            is_full_snapshot=False,
        )
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 COA 02",
                    latitude=41.021,
                    longitude=29.021,
                    last_seen="10:03:00",
                    route_code="15F",
                )
            ],
            is_full_snapshot=False,
        )
        await deps.flush_plate_writes(timeout=3.0)
        _assert_full_plate_invariants()

        # SQLite MUST have cleared A->P while preserving A's hash, and persisted B->Q
        assert vehicle_cache.get_vehicle("34COA01") is None
        row_a = vehicle_cache.get_vehicle("C-466")
        assert row_a is not None and row_a["plate"] is None and row_a["hash_value"] == "hash-A-keep"
        assert (vehicle_cache.get_vehicle("34COA02") or {}).get("clean_kapino") == "C467"

        # Simulate RAM restart: neither async plate lookup nor reverse fleet lookup resurrects A->P
        deps.clear_fleet_store()
        assert await deps.get_plate_by_kapino_async("C-466") is None
        assert (await deps.get_plates_by_kapinos_async(["C-466"]))["C-466"] is None
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate=None,
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:04:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        bus, kap = await deps.find_bus_in_fleet_async("34COA01")
        assert bus is None and kap is None

        # 3. Write-suppression reclaim WITHOUT clearing RAM between displacement and reclaim
        deps.clear_fleet_store()
        vehicle_cache.clear_cache()
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 SUP 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 SUP 01",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:02:00",
                    route_code="15F",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert (vehicle_cache.get_vehicle("34SUP01") or {}).get("clean_kapino") == "C467"
        # NO clear_fleet_store() here: A reclaims 34 SUP 01 in the same live process
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 SUP 01",
                    latitude=41.03,
                    longitude=29.03,
                    last_seen="10:05:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert (vehicle_cache.get_vehicle("34SUP01") or {}).get("clean_kapino") == "C466"
        assert (vehicle_cache.get_vehicle("C-467") or {}).get("plate") is None
        _assert_full_plate_invariants()

        # 4. Batch collision clears loser's previous SQLite plate (both full and partial updates)
        for is_full in (True, False):
            deps.clear_fleet_store()
            vehicle_cache.clear_cache()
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
            await deps.persist_arac_vehicles_batch(
                [{"doorNumber": "C-466", "plate": "34 QQQ 01", "value": "hash-Q-keep"}]
            )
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
            assert vehicle_cache.get_vehicle("34QQQ01") is None
            row_q = vehicle_cache.get_vehicle("C-466")
            assert (
                row_q is not None
                and row_q["plate"] is None
                and row_q["hash_value"] == "hash-Q-keep"
            )
            assert (vehicle_cache.get_vehicle("34PPP02") or {}).get("clean_kapino") == "C467"
            _assert_full_plate_invariants()

        # 5. Low-level upsert_vehicles_batch: later hash-only item for A must NOT beat B's plate claim
        vehicle_cache.clear_cache()
        vehicle_cache.upsert_vehicles_batch(
            [
                {"door_number": "C-466", "plate": "34 HASH 01"},
                {"door_number": "C-467", "plate": "34 HASH 01"},
                {"door_number": "C-466", "hash_value": "hash-A-only"},
            ]
        )
        assert (vehicle_cache.get_vehicle("34HASH01") or {}).get("clean_kapino") == "C467"
        row_h = vehicle_cache.get_vehicle("C-466")
        assert row_h is not None and row_h["plate"] is None and row_h["hash_value"] == "hash-A-only"

    @pytest.mark.asyncio
    async def test_released_plate_rejects_delayed_pre_displacement_observation(self) -> None:
        """H3: Delayed pre-displacement observation cannot resurrect ownership after plate release."""
        deps.clear_fleet_store()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()

        # 1. A owns P at 10:00:00
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 REL 01",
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

        # 2. B claims P at 10:02:00, then moves to Q at 10:03:00 (releasing P from _live_plate_owner)
        deps.record_plate_mapping("C-467", "34 REL 01", observation_ts="10:02:00")
        deps.record_plate_mapping("C-467", "34 REL 02", observation_ts="10:03:00")
        assert "34REL01" not in deps._live_plate_owner
        _assert_full_plate_invariants()

        # 3. Earlier-started request completes with A -> P at 10:01:00 -> MUST be rejected
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 REL 01",
                    latitude=41.012,
                    longitude=29.012,
                    last_seen="10:01:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
            expected_gen=gen_before,
            expected_plate_rev=rev_before,
        )
        assert deps._fleet["C-466"]["plate"] is None
        assert "34REL01" not in deps._live_plate_owner

        # Direct delayed call without expected_plate_rev at 10:01:30 must also be rejected
        assert deps.record_plate_mapping("C-466", "34 REL 01", observation_ts="10:01:30") is None
        assert "34REL01" not in deps._live_plate_owner

        # 4. Genuinely newer claim after release succeeds cleanly
        cur_rev = deps.get_plate_mapping_revision()
        accepted = deps.record_plate_mapping(
            "C-468", "34 REL 01", expected_plate_rev=cur_rev, observation_ts="10:05:00"
        )
        assert accepted == "34 REL 01"
        assert deps._live_plate_owner.get("34REL01") == "C468"
        _assert_full_plate_invariants()

    @pytest.mark.asyncio
    async def test_sqlite_only_cached_arrival_stays_invalid_after_owner_moves(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M1: SQLite-only cached arrival stays null after B takes P and moves to Q; mixed batch revalidates."""
        deps.clear_fleet_store()
        _store.clear()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()

        # Seed SQLite ONLY (A not in RAM)
        vehicle_cache.upsert_vehicle("C-466", plate="34 ARR 01")

        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            ntcapi_client,
            "get_stop_arrivals",
            AsyncMock(
                return_value=[
                    {
                        "hatkodu": "500T",
                        "hatadi": "TUZLA",
                        "kapino": "C-466",
                        "dakika": 4,
                        "saat": "10:04",
                        "son_konum": "41.01,29.01",
                        "son_konum_saati": "10:00:00",
                    }
                ]
            ),
        )
        monkeypatch.setattr(ntcapi_client, "get_bus_location", AsyncMock(return_value=None))

        client = TestClient(app)
        r1 = client.get("/v1/stops/12345/arrivals")
        assert r1.status_code == 200 and r1.json()[0]["plate"] == "34 ARR 01"

        # ARAC assigns P to B
        await deps.persist_arac_vehicles_batch([{"doorNumber": "C-467", "plate": "34 ARR 01"}])
        r2 = client.get("/v1/stops/12345/arrivals")
        assert r2.status_code == 200 and r2.json()[0]["plate"] is None

        # ARAC moves B to Q -> cached arrival for A MUST stay None (never resurrect P!)
        await deps.persist_arac_vehicles_batch([{"doorNumber": "C-467", "plate": "34 ARR 02"}])
        r3 = client.get("/v1/stops/12345/arrivals")
        assert r3.status_code == 200 and r3.json()[0]["plate"] is None
        _assert_full_plate_invariants()

        # Mixed RAM + SQLite batch lookup: RAM hit for A must be revalidated after awaited SQLite read
        deps.clear_fleet_store()
        vehicle_cache.clear_cache()
        await deps.persist_arac_vehicles_batch([{"doorNumber": "C-466", "plate": "34 RAM 01"}])
        vehicle_cache.upsert_vehicle("C-467", plate="34 DB 02")

        entered = asyncio.Event()
        release = asyncio.Event()

        async def _paused_read(fn: Any, *args: Any) -> Any:
            entered.set()
            await release.wait()
            return fn(*args)

        monkeypatch.setattr(deps, "run_tracked_vehicle_read", _paused_read)

        batch_task = asyncio.create_task(deps.get_plates_by_kapinos_async(["C-466", "C-467"]))
        await entered.wait()
        # While C-467's SQLite read is pending, ARAC replaces C-466's RAM plate
        deps.record_arac_vehicles_batch([{"doorNumber": "C-466", "plate": "34 RAM 99"}])
        release.set()

        batch_out = await batch_task
        assert batch_out["C-466"] == "34 RAM 99"
        assert batch_out["C-467"] == "34 DB 02"
        _assert_full_plate_invariants()

    @pytest.mark.asyncio
    async def test_expiration_and_capacity_eviction_preserve_active_plate_indexes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2: 24h punctuation-variant expiration and capacity eviction never corrupt active fleet owners."""
        deps.clear_fleet_store()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()

        # Part A: Stale C-466 timestamp (>24h old) in _kapino_updated_at when returning vehicle uses C.466
        deps._kapino_updated_at["C-466"] = time.monotonic() - 90_000.0
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C.466",
                    plate="34 EXP 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert deps._clean_fleet["C466"]["plate"] == "34 EXP 01"
        assert deps._live_plate_owner.get("34EXP01") == "C466"
        assert "C-466" not in deps._kapino_updated_at
        _assert_full_plate_invariants()

        # Part B: Capacity eviction driven by historical ARAC entries MUST NEVER evict active live owner
        deps.clear_fleet_store()
        vehicle_cache.clear_cache()
        monkeypatch.setattr(deps, "_MAX_KNOWN_PLATE_MAPPINGS", 40)

        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 ACT 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:05:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        # Pump 80 historical ARAC entries (2x cap) to trigger multiple capacity evictions
        arac_items = [
            {"doorNumber": f"H-{i:04d}", "plate": f"34 HIS {1000 + i}"} for i in range(80)
        ]
        deps.record_arac_vehicles_batch(arac_items)
        await deps.flush_plate_writes(timeout=3.0)

        assert deps._live_plate_owner.get("34ACT01") == "C466"
        assert deps._known_plate_mappings.get("C466") == "34 ACT 01"
        assert deps._known_plate_obs_ts.get("C466") == "10:05:00"
        assert len(deps._historical_plate_rev) <= 40
        assert len(deps._known_plate_mappings) <= 40
        assert len(deps._persisted_plate_mappings) <= 40
        assert len(deps._persisted_plate_owner) <= 40
        # Older claimant at 10:01:00 MUST still be rejected
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 ACT 01",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:01:00",
                    route_code="15F",
                )
            ],
            is_full_snapshot=False,
        )
        assert deps._clean_fleet["C467"]["plate"] is None
        assert deps._live_plate_owner.get("34ACT01") == "C466"
        _assert_full_plate_invariants()

    @pytest.mark.asyncio
    async def test_malformed_scraper_and_arac_envelopes_preserve_valid_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M3 + M4 + M5: Malformed scraper shells, non-boolean ARAC envelopes, and ARAC hash selection."""
        _store.clear()
        now = time.monotonic()

        # --- M3: Malformed scraper HTML preserves valid stale caches ---
        stale_notes = {"KÖPRÜBAŞI KALKIŞ": {"H": {"06:10": "-1"}}}
        _store["official_notes:500T"] = (stale_notes, now - 10.0, now + 3600.0, now - 100.0)
        stale_ann = {
            "page": 0,
            "total_items": 1,
            "items": [
                {
                    "id": "99",
                    "title": "Duyuru",
                    "date": "20.12.2026",
                    "url": "https://iett.istanbul/tr/Announcement/99",
                }
            ],
        }
        _store["announcements:official:0"] = (stale_ann, now - 10.0, now + 3600.0, now - 100.0)

        # 1. table.line-table containing only an error message
        bad_table_html = (
            '<table class="line-table"><tbody><tr><td>503 Upstream Error</td></tr></tbody></table>'
        )
        # 2. Error page hiding Turkish empty-state marker inside <script>
        script_only_notes_html = (
            '<html><script>var emptyMsg = "sefer bulunamadı";</script><body>503 Error</body></html>'
        )
        from app.services import cache as cache_mod

        for bad_html in (bad_table_html, script_only_notes_html):
            sess = MagicMock()
            sess.post = MagicMock(side_effect=lambda *a, h=bad_html, **kw: _FakeHtmlResponse(h))
            with pytest.raises(IettApiError):
                await iett_scraper._fetch_official_footnotes("500T", sess, raise_on_error=True)
            assert await iett_scraper.get_official_footnotes("500T", sess) == stale_notes
            bg = cache_mod._inflight.get("official_notes:500T")
            if bg is not None:
                await asyncio.gather(bg, return_exceptions=True)
            assert _store["official_notes:500T"][0] == stale_notes

        # Valid schedule table with times and zero footnotes IS still accepted cleanly
        valid_no_fn_table = (
            '<table class="line-table"><thead><tr><th class="routedetailstartend">KALKIS</th></tr></thead>'
            "<tbody><tr><td>06:10</td><td>07:00</td><td>08:00</td></tr></tbody></table>"
        )
        ok_sess = MagicMock()
        ok_sess.post = MagicMock(side_effect=lambda *a, **kw: _FakeHtmlResponse(valid_no_fn_table))
        assert (
            await iett_scraper._fetch_official_footnotes("500T", ok_sess, raise_on_error=True) == {}
        )

        # 3. Announcements page 0 with totalItems=18 and zero usable rows + malformed row + script-only empty text
        for bad_ann_html in (
            '<div><input id="totalItems" value="18" /></div>',
            '<div><input id="totalItems" value="1" /><a class="mini-news-row" href="/x"></a></div>',
            '<html><script>const s = "duyuru bulunamadı";</script><body>Maintenance</body></html>',
        ):
            sess = MagicMock()
            sess.post = MagicMock(side_effect=lambda *a, h=bad_ann_html, **kw: _FakeHtmlResponse(h))
            with pytest.raises(IettApiError):
                await iett_scraper.fetch_official_announcements(
                    page=0, session=sess, raise_on_error=True
                )
            app.dependency_overrides[deps.get_session] = lambda s=sess: s
            try:
                resp = TestClient(app).get("/v1/announcements/official?page=0")
            finally:
                app.dependency_overrides.pop(deps.get_session, None)
            assert resp.status_code == 200 and resp.json()["items"][0]["id"] == "99"

        # --- M4: ARAC suggest requires strict `isSuccess is True` and explicit list `data` ---
        deps.clear_fleet_store()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()
        vehicle_cache.upsert_vehicle("C-466", plate="34 ENV 01")
        monkeypatch.setattr(
            "app.routers.arac._get_shared_or_temp_session", lambda: (MagicMock(), False)
        )
        client = TestClient(app)

        for malformed_env in (
            {"isSuccess": True},  # missing data key
            {"isSuccess": True, "data": None},
            {"isSuccess": "false", "data": [{"doorNumber": "C-999", "plate": "34 FAKE 99"}]},
        ):
            monkeypatch.setattr(
                "app.services.arac_client.AracClient._post_json",
                AsyncMock(return_value=malformed_env),
            )
            resp = client.get("/v1/arac/suggest?q=C-466")
            assert resp.status_code == 200
            assert resp.json() == [{"doorNumber": "C-466", "plate": "34 ENV 01", "source": "cache"}]
            assert "C999" not in deps._known_plate_mappings

        # Genuine {"isSuccess": True, "data": []} still returns 200 []
        monkeypatch.setattr(
            "app.services.arac_client.AracClient._post_json",
            AsyncMock(return_value={"isSuccess": True, "data": []}),
        )
        assert client.get("/v1/arac/suggest?q=C-466").json() == []

        # --- M5: ARAC get_vehicle_hash prefers exact current plate owner over stale SQLite alias ---
        for item_order in (
            [
                {"doorNumber": "C-467", "plate": "34 OWN 99", "value": "hash-B-correct"},
                {"doorNumber": "C-466", "plate": "34 OLD 00", "value": "hash-A-stale"},
            ],
            [
                {"doorNumber": "C-466", "plate": "34 OLD 00", "value": "hash-A-stale"},
                {"doorNumber": "C-467", "plate": "34 OWN 99", "value": "hash-B-correct"},
            ],
        ):
            deps.clear_fleet_store()
            vehicle_cache.clear_cache()
            # Pre-existing stale SQLite row assigns 34 OWN 99 to C-466
            vehicle_cache.upsert_vehicle("C-466", plate="34 OWN 99")

            arac_client = AracClient(MagicMock())
            monkeypatch.setattr(
                arac_client,
                "_post_json",
                AsyncMock(return_value={"isSuccess": True, "data": item_order}),
            )
            chosen_hash = await arac_client.get_vehicle_hash("34 OWN 99")
            assert chosen_hash == "hash-B-correct"
            assert (vehicle_cache.get_vehicle("34OWN99") or {}).get("clean_kapino") == "C467"
            _assert_full_plate_invariants()
