"""Round 15 regression hardening tests for iett-middle v0.5.1.

Covers Astra Round 15 High 1–4 and Medium 1–4:
  H1: SQLite-only and pending collision losers clear obsolete SQLite plates (preserving hashes)
  H2: In-flight SQLite writer completion never corrupts write-suppression state on reclaim
  H3: Failed displacement transactions retain clears for bounded retry and repair on recovery
  H4: Displaced vehicles retain bounded per-vehicle ordering floors across plates & collisions
  M1: Malformed confirmations (e.g. "N/A") preserve position timestamps and block GPS regression
  M2: ARAC direct plate matching respects post-persistence door/plate ownership & 502 on bad data
  M3: Strict HTML validation rejects malformed departure cells, date-only rows, and container errors
  M4: Plate mapping capacity enforcement across fleet snapshot turnover and persisted reverse maps
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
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
    parse_all_fleet_xml,
    parse_routes_from_html,
    parse_stop_arrivals_html,
)
from app.services.ntcapi_client import NtcApiError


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


def _soap_fleet_xml(records_json: str) -> str:
    return (
        "<soap:Envelope xmlns:soap='http://schemas.xmlsoap.org/soap/envelope/'>"
        "<soap:Body><GetFiloAracKonum_jsonResponse xmlns='http://tempuri.org/'>"
        f"<GetFiloAracKonum_jsonResult>{records_json}</GetFiloAracKonum_jsonResult>"
        "</GetFiloAracKonum_jsonResponse></soap:Body></soap:Envelope>"
    )


def _assert_plate_invariants() -> None:
    """Assert bidirectional consistency across RAM ownership and persisted suppression maps."""
    for clean_p, owner_k in deps._live_plate_owner.items():
        mapped = deps._known_plate_mappings.get(owner_k)
        assert isinstance(mapped, str) and deps._CLEAN_ID_RE.sub("", mapped.upper()) == clean_p
        assert owner_k not in deps._known_plate_is_historical
    for clean_p, owner_k in deps._persisted_plate_owner.items():
        pers = deps._persisted_plate_mappings.get(owner_k)
        assert isinstance(pers, str) and deps._CLEAN_ID_RE.sub("", pers.upper()) == clean_p
    for clean_k, bus in deps._clean_fleet.items():
        pl = bus.get("plate")
        if isinstance(pl, str) and pl:
            cp = deps._CLEAN_ID_RE.sub("", pl.upper())
            if clean_k not in deps._known_plate_is_historical:
                assert deps._live_plate_owner.get(cp) == clean_k


@pytest.fixture(autouse=True)
async def _isolate_r15_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any):
    """Run every test with isolated SQLite + clean RAM fleet & cache stores."""
    await deps.shutdown_plate_writes(timeout=3.0)
    deps.clear_fleet_store()
    cache_mod._store.clear()
    cache_mod._inflight.clear()
    cache_mod._strict_inflight.clear()
    vehicle_cache.close_connection()
    monkeypatch.setattr("app.config.settings.vehicle_cache_path", str(tmp_path / "r15_vehicles.db"))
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


class TestV051R15Hardening:
    @pytest.mark.asyncio
    async def test_sqlite_only_and_pending_collision_loser_clear_previous_plate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H1: Cold SQLite-only and pending collision losers clear obsolete SQLite plates while preserving hashes."""
        # --- Case 1: SQLite-only A -> Q (full and partial snapshots) ---
        for is_full in (True, False):
            deps.clear_fleet_store()
            vehicle_cache.clear_cache()
            # Seed A -> Q + hash exclusively in SQLite (RAM knows nothing about A)
            vehicle_cache.upsert_vehicles_batch(
                [{"door_number": "C-466", "plate": "34 OLD 99", "hash_value": "hash-A-keep"}]
            )
            assert (vehicle_cache.get_vehicle("34OLD99") or {}).get("clean_kapino") == "C466"

            # Submit competing A -> P @10:01 and B -> P @10:02 together
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 NEW 01",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="10:01:00",
                        route_code="500T",
                    ),
                    BusPosition(
                        kapino="C-467",
                        plate="34 NEW 01",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:02:00",
                        route_code="500T",
                    ),
                ],
                is_full_snapshot=is_full,
            )
            await deps.flush_plate_writes(timeout=3.0)

            assert deps._clean_fleet["C466"]["plate"] is None
            assert deps._clean_fleet["C467"]["plate"] == "34 NEW 01"
            # SQLite MUST have cleared A's obsolete Q while preserving A's hash
            assert vehicle_cache.get_vehicle("34OLD99") is None
            row_a = vehicle_cache.get_vehicle("C-466")
            assert row_a is not None
            assert row_a["plate"] is None
            assert row_a["hash_value"] == "hash-A-keep"
            assert (vehicle_cache.get_vehicle("34NEW01") or {}).get("clean_kapino") == "C467"

            # Fleet lookup by Q MUST return 404 (not A)
            client = TestClient(app)
            resp = client.get("/v1/fleet/34OLD99")
            assert resp.status_code == 404
            _assert_plate_invariants()

        # --- Case 2: A switches from persisted Q to pending P, then B takes P before drain ---
        deps.clear_fleet_store()
        vehicle_cache.clear_cache()
        vehicle_cache.upsert_vehicles_batch(
            [{"door_number": "C-466", "plate": "34 OLD 99", "hash_value": "hash-A-pend"}]
        )
        # Pause the worker while A switches Q -> P, then B claims P before A -> P drains
        entered = threading.Event()
        release = threading.Event()
        orig_upsert = vehicle_cache.upsert_vehicles_batch
        call_count = [0]

        def blocked_first_upsert(items: list[dict[str, Any]], **kwargs: Any) -> None:
            call_count[0] += 1
            if call_count[0] == 1:
                entered.set()
                release.wait(timeout=3.0)
            orig_upsert(items, **kwargs)

        monkeypatch.setattr(vehicle_cache, "upsert_vehicles_batch", blocked_first_upsert)
        try:
            # Start an unrelated write to hold the single-flight worker busy
            deps.record_plate_mapping("C-900", "34 BUSY 00", observation_ts="10:00:00")
            await asyncio.to_thread(entered.wait, 3.0)

            # Now A switches to P (queued pending) and B immediately claims P (newer) before drain
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 NEW 01",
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
                        plate="34 NEW 01",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:02:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=False,
            )
            release.set()
            await deps.flush_plate_writes(timeout=3.0)
        finally:
            release.set()

        assert vehicle_cache.get_vehicle("34OLD99") is None
        row_a2 = vehicle_cache.get_vehicle("C-466")
        assert (
            row_a2 is not None and row_a2["plate"] is None and row_a2["hash_value"] == "hash-A-pend"
        )
        assert (vehicle_cache.get_vehicle("34NEW01") or {}).get("clean_kapino") == "C467"
        _assert_plate_invariants()

    @pytest.mark.asyncio
    async def test_inflight_plate_clear_does_not_suppress_valid_reclaim(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H2: In-flight worker completion must not reinstall superseded suppression entries."""
        entered = threading.Event()
        release = threading.Event()
        orig_upsert = vehicle_cache.upsert_vehicles_batch
        call_count = [0]

        def pause_first_worker(items: list[dict[str, Any]], **kwargs: Any) -> None:
            call_count[0] += 1
            if call_count[0] == 1:
                entered.set()
                release.wait(timeout=3.0)
            orig_upsert(items, **kwargs)

        monkeypatch.setattr(vehicle_cache, "upsert_vehicles_batch", pause_first_worker)
        try:
            # 1. Start persisting A -> P and pause inside the SQLite worker
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 PLT 01",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="10:00:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )
            await asyncio.to_thread(entered.wait, 3.0)
            assert entered.is_set()

            # 2. While worker 1 is paused: B claims P, then B switches to Q
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-467",
                        plate="34 PLT 01",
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
                        plate="34 PLT 02",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:02:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=False,
            )

            # 3. Release worker 1 and drain both batches
            release.set()
            await deps.flush_plate_writes(timeout=3.0)

            assert vehicle_cache.get_vehicle("34PLT01") is None
            assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") is None
            assert (vehicle_cache.get_vehicle("C-467") or {}).get("plate") == "34 PLT 02"
            assert deps._persisted_plate_mappings.get("C466") is None

            # 4. Accept a genuinely newer A -> P: must NOT be suppressed
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 PLT 01",
                        latitude=41.03,
                        longitude=29.03,
                        last_seen="10:05:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=False,
            )
            await deps.flush_plate_writes(timeout=3.0)
        finally:
            release.set()

        # After RAM reset, SQLite MUST hold A -> P
        deps.clear_fleet_store()
        row_a = vehicle_cache.get_vehicle("C-466")
        assert row_a is not None and row_a["plate"] == "34 PLT 01"
        assert (vehicle_cache.get_vehicle("34PLT01") or {}).get("clean_kapino") == "C466"

    @pytest.mark.asyncio
    async def test_failed_displacement_transaction_retries_after_recovery(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """H3: Failed displacement clears are retained, logged at WARNING, and repair SQLite on recovery."""
        # Persist A -> P first
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 LOCK 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert (vehicle_cache.get_vehicle("34LOCK01") or {}).get("clean_kapino") == "C466"

        # Inject a single sqlite3.OperationalError("database is locked") during coalesced B -> P -> Q
        orig_upsert = vehicle_cache.upsert_vehicles_batch
        fail_once = [True]

        def flaky_upsert(items: list[dict[str, Any]], **kwargs: Any) -> None:
            if fail_once[0]:
                fail_once[0] = False
                raise sqlite3.OperationalError("database is locked")
            orig_upsert(items, **kwargs)

        monkeypatch.setattr(vehicle_cache, "upsert_vehicles_batch", flaky_upsert)
        monkeypatch.setattr(deps, "_PLATE_CLEAR_RETRY_BASE_DELAY", 60.0)

        with caplog.at_level(logging.WARNING, logger="app.deps"):
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-467",
                        plate="34 LOCK 01",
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
                        plate="34 LOCK 02",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:02:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=False,
            )
            await deps.flush_plate_writes(timeout=3.0)

        # Observable warning emitted above debug level and failed clears retained
        assert any("database is locked" in rec.message for rec in caplog.records)
        assert deps._deferred_plate_clears

        # Subsequent successful fleet update (even unrelated/same plate) MUST repair A's obsolete P
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 LOCK 02",
                    latitude=41.03,
                    longitude=29.03,
                    last_seen="10:03:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)

        assert not deps._deferred_plate_clears
        assert vehicle_cache.get_vehicle("34LOCK01") is None
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") is None
        assert (vehicle_cache.get_vehicle("C-467") or {}).get("plate") == "34 LOCK 02"

        # Also verify autonomous backoff timer repairs deferred clears even without new observations
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 BACK 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:10:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)

        fail_once[0] = True
        monkeypatch.setattr(deps, "_PLATE_CLEAR_RETRY_BASE_DELAY", 0.05)
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 BACK 01",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:11:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert deps._deferred_plate_clears
        # Wait for backoff timer to fire and drain cleanly
        for _ in range(40):
            if not deps._deferred_plate_clears and not deps._pending_plate_clears:
                await deps.flush_plate_writes(timeout=1.0)
                break
            await asyncio.sleep(0.02)
        assert not deps._deferred_plate_clears
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") is None

    @pytest.mark.asyncio
    async def test_displaced_vehicle_rejects_older_alternative_plate_and_position(self) -> None:
        """H4 + M1: Displaced vehicles reject older alternative plates, collision reclaims, and N/A position regressions."""
        # --- Part A (H4): A owns P @10:05, B takes P @10:06, delayed A -> R @10:03 rejected across all paths ---
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 PLT 01",
                    latitude=41.05,
                    longitude=29.05,
                    last_seen="10:05:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        rev_before_disp = deps.get_plate_mapping_revision()
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 PLT 01",
                    latitude=41.06,
                    longitude=29.06,
                    last_seen="10:06:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert deps._clean_fleet["C466"]["plate"] is None

        # 1. Direct record_plate_mapping with older alternative plate R @10:03
        assert deps.record_plate_mapping("C-466", "34 ALT 03", observation_ts="10:03:00") is None
        # 2. Direct timestamp-less concurrent request started before displacement
        assert (
            deps.record_plate_mapping("C-466", "34 ALT 03", expected_plate_rev=rev_before_disp)
            is None
        )
        # 3. Partial & full updates with older R @10:03
        for is_full in (False, True):
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 ALT 03",
                        latitude=41.03,
                        longitude=29.03,
                        last_seen="10:03:00",
                        route_code="15F",
                    )
                ],
                is_full_snapshot=is_full,
            )
        await deps.flush_plate_writes(timeout=3.0)
        assert deps._clean_fleet["C466"]["plate"] is None
        assert deps._known_plate_mappings.get("C466") is None
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") is None

        # --- Part B (H4 collision loser timestamp): A owned Q @10:00, loses P @10:04 to B @10:05 ---
        deps.clear_fleet_store()
        vehicle_cache.clear_cache()
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 PRV 00",
                    latitude=41.00,
                    longitude=29.00,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 WIN 05",
                    latitude=41.04,
                    longitude=29.04,
                    last_seen="10:04:00",
                    route_code="500T",
                ),
                BusPosition(
                    kapino="C-467",
                    plate="34 WIN 05",
                    latitude=41.05,
                    longitude=29.05,
                    last_seen="10:05:00",
                    route_code="500T",
                ),
            ],
            is_full_snapshot=True,
        )
        # Delayed reclaim between 10:00 and 10:04 (A -> Q @10:02 and A -> R @10:02) MUST be rejected
        assert deps.record_plate_mapping("C-466", "34 PRV 00", observation_ts="10:02:00") is None
        assert deps.record_plate_mapping("C-466", "34 OTH 02", observation_ts="10:02:00") is None
        # Genuinely newer A -> R @10:06 IS accepted
        assert (
            deps.record_plate_mapping("C-466", "34 OTH 06", observation_ts="10:06:00")
            == "34 OTH 06"
        )
        await deps.flush_plate_writes(timeout=3.0)
        _assert_plate_invariants()

        # --- Part C (M1): SOAP snapshots 10:05 -> N/A -> 10:03 never regress GPS position or route ---
        deps.clear_fleet_store()
        snap_1005 = parse_all_fleet_xml(
            _soap_fleet_xml(
                '[{"KapiNo":"C-466","Plaka":"34 POS 05","HatKodu":"500T",'
                '"Enlem":41.05,"Boylam":29.05,"Saat":"10:05:00"}]'
            )
        )
        snap_na = parse_all_fleet_xml(
            _soap_fleet_xml(
                '[{"KapiNo":"C-466","Plaka":"34 POS 05","HatKodu":"500T",'
                '"Enlem":41.051,"Boylam":29.051,"Saat":"N/A"}]'
            )
        )
        snap_1003 = parse_all_fleet_xml(
            _soap_fleet_xml(
                '[{"KapiNo":"C-466","Plaka":"34 POS 05","HatKodu":"15F",'
                '"Enlem":41.03,"Boylam":29.03,"Saat":"10:03:00"}]'
            )
        )
        deps.update_fleet(snap_1005, is_full_snapshot=True)
        deps.update_fleet(snap_na, is_full_snapshot=True)
        deps.update_fleet(snap_1003, is_full_snapshot=True)

        bus = deps._clean_fleet["C466"]
        assert bus["route_code"] == "500T"
        assert bus["latitude"] == pytest.approx(41.051)
        assert bus["longitude"] == pytest.approx(29.051)
        assert deps._kapino_pos_obs_ts.get("C-466") == "10:05:00"
        _assert_plate_invariants()

    @pytest.mark.asyncio
    async def test_arac_direct_plate_matches_post_persistence_owner(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2: ARAC hash lookup validates door-to-plate and plate-to-door ownership and 502s on bad data."""
        # 1. Live A -> Q; mocked ARAC returns [A -> P/hash-A, B -> P/hash-B] -> MUST pick hash-B
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 LIVE 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:05:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)

        arac_client = AracClient(MagicMock())
        monkeypatch.setattr(
            arac_client,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [
                        {"doorNumber": "C-466", "plate": "34 TGT 99", "value": "hash-A-wrong"},
                        {"doorNumber": "C-467", "plate": "34 TGT 99", "value": "hash-B-right"},
                    ],
                }
            ),
        )
        assert await arac_client.get_vehicle_hash("34 TGT 99") == "hash-B-right"
        assert deps._clean_fleet["C466"]["plate"] == "34 LIVE 01"
        assert (vehicle_cache.get_vehicle("34TGT99") or {}).get("clean_kapino") == "C467"

        # 2. Missing-door plate-only item MUST NOT beat a valid door-identified owner
        monkeypatch.setattr(
            arac_client,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [
                        {"doorNumber": "", "plate": "34 TGT 99", "value": "hash-nodoor-wrong"},
                        {"doorNumber": "C-467", "plate": "34 TGT 99", "value": "hash-B-valid"},
                    ],
                }
            ),
        )
        assert await arac_client.get_vehicle_hash("34 TGT 99") == "hash-B-valid"

        # 3. Missing or non-list `data` raises 502 AracApiError (NOT 404)
        for bad_payload in ({"isSuccess": True}, {"isSuccess": True, "data": None}):
            monkeypatch.setattr(arac_client, "_post_json", AsyncMock(return_value=bad_payload))
            with pytest.raises(AracApiError) as exc:
                await arac_client.get_vehicle_hash("34 TGT 99")
            assert exc.value.status_code == 502

    @pytest.mark.asyncio
    async def test_malformed_html_cannot_replace_stale_or_cache_false_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M3: Malformed schedule cells, date-only announcements, and error text inside line-list fail strictly."""
        now = time.monotonic()
        stale_notes = {"KÖPRÜBAŞI KALKIŞ": {"H": {"06:10": "-1"}}}
        cache_mod._store["official_notes:500T"] = (
            stale_notes,
            now - 10.0,
            now + 3600.0,
            now - 100.0,
        )

        # 1. Invalid schedule cells (99:99 and "Service unavailable since 10:11") fail strictly & keep stale
        for bad_cell in ("99:99", "Service unavailable since 10:11", "24:00", "10:65"):
            bad_fn_html = (
                '<table class="line-table"><thead><tr>'
                '<th class="routedetailstartend">KALKIS</th></tr></thead>'
                f"<tbody><tr><td>{bad_cell}</td></tr></tbody></table>"
            )
            sess = MagicMock()
            sess.post = MagicMock(side_effect=lambda *a, h=bad_fn_html, **kw: _FakeHtmlResponse(h))
            with pytest.raises(IettApiError, match="Unrecognized IETT footnotes HTML payload"):
                await iett_scraper._fetch_official_footnotes("500T", sess, raise_on_error=True)
            res = await iett_scraper.get_official_footnotes("500T", sess)
            assert res == stale_notes
            bg = cache_mod._inflight.get("official_notes:500T")
            if bg is not None:
                await asyncio.gather(bg, return_exceptions=True)
            assert cache_mod._store["official_notes:500T"][0] == stale_notes

        # 2. Announcement row containing only a date (no title or usable href) fails strictly
        date_only_ann = (
            '<div><input id="totalItems" value="1" />'
            '<a class="mini-news-row"><span class="date">20.12.2026</span></a></div>'
        )
        missing_href_ann = (
            '<div><input id="totalItems" value="1" />'
            '<a class="mini-news-row" href="javascript:void(0)"><span class="info">Başlık</span></a></div>'
        )
        for bad_ann in (date_only_ann, missing_href_ann):
            sess = MagicMock()
            sess.post = MagicMock(side_effect=lambda *a, h=bad_ann, **kw: _FakeHtmlResponse(h))
            with pytest.raises(IettApiError, match="Malformed IETT official announcements rows"):
                await iett_scraper.fetch_official_announcements(
                    page=0, session=sess, raise_on_error=True
                )

        # 3. Error text inside recognized div.line-list / div.content-header raises SoapPayloadError
        for error_html in (
            '<div class="line-list">503 Service Unavailable</div>',
            '<div class="line-list"><div class="content-header">502 Bad Gateway</div></div>',
        ):
            with pytest.raises(SoapPayloadError):
                parse_stop_arrivals_html(error_html, strict=True)
            with pytest.raises(SoapPayloadError):
                parse_routes_from_html(error_html, strict=True)

        # Legitimate empty station widgets still return [] / set()
        assert parse_stop_arrivals_html('<div class="line-list"></div>', strict=True) == []
        assert (
            parse_stop_arrivals_html(
                '<div class="line-list"><div class="line-item">'
                '<div class="content content-header"><p>Duraktan Geçen Otobüsler</p></div>'
                "</div></div>",
                strict=True,
            )
            == []
        )
        assert (
            parse_stop_arrivals_html(
                '<div class="line-list">Yaklaşan araç bulunamadı</div>', strict=True
            )
            == []
        )
        assert parse_routes_from_html('<div class="line-list"></div>', strict=True) == set()

        # Verify /v1/stops/{dcode}/arrivals and /announcements return 502 (not cached 200 []) on container error HTML
        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.services.ntcapi_client.get_stop_arrivals",
            AsyncMock(side_effect=NtcApiError("ntcapi down")),
        )
        monkeypatch.setattr(
            "app.services.iett_client.IettClient._get_text",
            AsyncMock(return_value='<div class="line-list">503 Service Unavailable</div>'),
        )
        client = TestClient(app)
        resp = client.get("/v1/stops/225652/arrivals")
        assert resp.status_code == 502
        assert "stops:arrivals:225652" not in cache_mod._store

        # Also verify /v1/stops/{dcode}/announcements does not cache false-empty on container error HTML
        monkeypatch.setattr(
            "app.services.iett_client.IettClient.get_announcements",
            AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "app.services.mobiett_client.MobiettClient.get_stop_announcements",
            AsyncMock(return_value=[]),
        )
        resp_ann = client.get("/v1/stops/225652/announcements")
        assert resp_ann.status_code == 502
        assert "stops:announcements:225652" not in cache_mod._store

    @pytest.mark.asyncio
    async def test_fleet_turnover_enforces_known_and_persisted_plate_capacity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M4: Successive fleet snapshots keep known, live, persisted, and reverse plate maps bounded."""
        monkeypatch.setattr(deps, "_MAX_KNOWN_PLATE_MAPPINGS", 40)

        for i in range(90):
            deps.update_fleet(
                [
                    BusPosition(
                        kapino=f"T-{i:04d}",
                        plate=f"34 TRN {1000 + i}",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen=f"10:{(i // 60):02d}:{(i % 60):02d}",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )
        await deps.flush_plate_writes(timeout=3.0)

        assert len(deps._clean_fleet) == 1
        assert "T0089" in deps._clean_fleet
        assert deps._known_plate_mappings.get("T0089") == "34 TRN 1089"
        assert deps._live_plate_owner.get("34TRN1089") == "T0089"
        assert len(deps._known_plate_mappings) <= 40
        assert len(deps._live_plate_owner) <= 40
        assert len(deps._persisted_plate_mappings) <= 40
        assert len(deps._persisted_plate_owner) <= 40
        _assert_plate_invariants()
