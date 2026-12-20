"""Round 20 hardening regression tests for iett-middle v0.5.1.

Covers all Astra Round 20 findings & recommended regression tests:
- HIGH 1a: Ambiguous ARAC plate claims reject warm historical RAM owners in both response orders (preserving live-owner exclusion).
- HIGH 1b: Ambiguous ARAC plate claims with one missing hash still reject reverse lookup.
- HIGH 2: Preserved inactive live plates expire after their own 24h TTL, releasing live authority while retaining SQLite history.
- HIGH 3: /v1/arac/suggest performs final synchronous revalidation after async SQLite reads (and handles cold duplicates & self-conflicting doors order-independently).
- MEDIUM 1: Real SQLite transaction failures in stop_cache.upsert_stops_batch propagate through flush_stop_writes() (including multi-batch aggregation).
- MEDIUM 2: /v1/arac/suggest enforces the detail route's navigable door identifier grammar across upstream and cached responses.
- Perf/Hardening: Batched plate-only SQLite reads with error isolation, and bounded timestamp length before LRU caching.
"""

from __future__ import annotations

import threading
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

import app.deps as deps
from app.main import app
from app.models.bus import BusPosition
from app.services import arac_client, stop_cache, vehicle_cache
from app.services.cache import _store


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    db_file = tmp_path / "r20_vehicles.db"
    stop_db = tmp_path / "r20_stops.db"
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


class TestRound20Hardening:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("order", [("C-466", "C-467"), ("C-467", "C-466")])
    async def test_arac_ambiguous_plate_rejects_warm_historical_owner(
        self, order: tuple[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """HIGH 1a: Warm historical RAM ownership must NOT narrow an ambiguous ARAC batch."""
        # Seed warm historical RAM + SQLite ownership for C-466 -> 34 AAA 01
        await deps.persist_arac_vehicles_batch(
            [{"doorNumber": "C-466", "plate": "34 AAA 01", "value": "seed-hash"}]
        )
        assert "C466" in deps._known_plate_is_historical
        assert "C466" in deps._historical_plate_owners.get("34AAA01", set())

        first_door, second_door = order
        rows = [
            {"doorNumber": first_door, "plate": "34 AAA 01", "value": f"hash-{first_door}"},
            {"doorNumber": second_door, "plate": "34 AAA 01", "value": f"hash-{second_door}"},
        ]
        client = arac_client.AracClient(MagicMock())
        monkeypatch.setattr(
            client,
            "_post_json",
            AsyncMock(return_value={"isSuccess": True, "data": rows}),
        )

        # Must reject ambiguous plate lookup with 404 in BOTH response orders
        with pytest.raises(arac_client.AracApiError) as exc_info:
            await client.get_vehicle_hash("34 AAA 01")
        assert exc_info.value.status_code == 404

        # Positive control: when C-466 is an authoritative LIVE owner, C-467 is excluded and C-466 wins
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 AAA 01",
                    latitude=41.01,
                    longitude=29.01,
                    speed=20,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=2.0)
        resolved = await client.get_vehicle_hash("34 AAA 01")
        assert resolved == "hash-C-466"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "rows",
        [
            [
                {"doorNumber": "C-466", "plate": "34 AAA 01", "value": "hash-466"},
                {"doorNumber": "C-467", "plate": "34 AAA 01", "value": ""},
            ],
            [
                {"doorNumber": "C-467", "plate": "34 AAA 01", "value": None},
                {"doorNumber": "C-466", "plate": "34 AAA 01", "value": "hash-466"},
            ],
        ],
    )
    async def test_arac_ambiguous_plate_with_missing_hash(
        self, rows: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """HIGH 1b: Missing hash on one competing door must NOT collapse ambiguity to the other door."""
        client = arac_client.AracClient(MagicMock())
        monkeypatch.setattr(
            client,
            "_post_json",
            AsyncMock(return_value={"isSuccess": True, "data": rows}),
        )
        with pytest.raises(arac_client.AracApiError) as exc_info:
            await client.get_vehicle_hash("34 AAA 01")
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_preserved_live_plate_expires_after_own_ttl(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """HIGH 2: Preserved inactive live plate expires after its own 24h TTL and allows fresh ARAC replacement."""
        fake_now = [1_000_000.0]
        monkeypatch.setattr(deps.time, "monotonic", lambda: fake_now[0])

        # 1. Seed C-466 at t=1_000_000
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

        # 2. Advance 25h so position expires, then accept a fresh live arrival plate at t + 90_000
        fake_now[0] += 90_000.0
        deps.record_plate_mapping("C-466", "34 LIVE 02", observation_ts="10:00:30")
        await deps.flush_plate_writes(timeout=2.0)

        # 3. Full snapshot omits C-466 -> position expires, fresh live plate is preserved
        fake_now[0] += 10.0
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-999",
                    plate="34 OTH 99",
                    latitude=41.02,
                    longitude=29.02,
                    speed=10,
                    last_seen="10:01:00",
                    route_code="15F",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=2.0)
        assert "C-466" not in deps._kapino_updated_at
        assert deps.get_in_memory_plate_by_kapino("C-466") == "34 LIVE 02"

        # 4. Advance well past the preserved live plate's own 24h TTL
        fake_now[0] += 200_000.0
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-999",
                    plate="34 OTH 99",
                    latitude=41.02,
                    longitude=29.02,
                    speed=10,
                    last_seen="10:02:00",
                    route_code="15F",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=2.0)

        # Live RAM authority is released, SQLite history remains intact, and fresh ARAC replacement succeeds
        assert "C466" not in deps._known_plate_mappings
        assert "34LIVE02" not in deps._live_plate_owner
        assert (vehicle_cache.get_vehicle("C466") or {}).get("plate") == "34 LIVE 02"

        await deps.persist_arac_vehicles_batch(
            [{"doorNumber": "C-466", "plate": "34 ARAC 03", "value": "hash-new"}]
        )
        assert (vehicle_cache.get_vehicle("C466") or {}).get("plate") == "34 ARAC 03"

    def test_suggest_revalidates_after_intervening_plate_transfer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """HIGH 3: Intervening live transfer during SQLite read invalidates displaced suggestions; cold duplicates & conflicting doors are deterministic."""
        # Seed SQLite owner for plate-only row #2
        vehicle_cache.upsert_vehicles_batch(
            [{"door_number": "C-500", "plate": "34 PLT 50", "hash_value": "h500"}]
        )

        # Gate the batched SQLite read to simulate an intervening live transfer of 34 TRF 01 -> C-999
        orig_batched = vehicle_cache.get_vehicles_by_clean_plates
        transfer_fired = threading.Event()

        def gated_batched(clean_plates: list[str]) -> dict[str, dict[str, Any]]:
            result = orig_batched(clean_plates)
            # While suggestion #2 resolves in SQLite, live fleet transfers 34 TRF 01 from C-466 to C-999
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-999",
                        plate="34 TRF 01",
                        latitude=41.01,
                        longitude=29.01,
                        speed=25,
                        last_seen="11:00:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )
            transfer_fired.set()
            return result

        monkeypatch.setattr(vehicle_cache, "get_vehicles_by_clean_plates", gated_batched)
        monkeypatch.setattr(
            arac_client.AracClient,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [
                        {"doorNumber": "C-466", "plate": "34 TRF 01"},
                        {"doorNumber": "", "plate": "34 PLT 50"},
                    ],
                }
            ),
        )

        client = TestClient(app)
        resp = client.get("/v1/arac/suggest?q=34TRF01")
        assert resp.status_code == 200
        assert transfer_fired.is_set()
        # C-466 was displaced by C-999 during the async boundary -> C-466 must NOT be returned for 34TRF01
        doors = [item["doorNumber"] for item in resp.json()]
        assert "C-466" not in doors

        # Cold duplicate claims for the same plate must NOT return both doors
        deps.clear_fleet_store()
        vehicle_cache.clear_cache()
        monkeypatch.setattr(vehicle_cache, "get_vehicles_by_clean_plates", orig_batched)
        monkeypatch.setattr(
            arac_client.AracClient,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [
                        {"doorNumber": "C-466", "plate": "34 DUP 01"},
                        {"doorNumber": "C-467", "plate": "34 DUP 01"},
                    ],
                }
            ),
        )
        r_dup = client.get("/v1/arac/suggest?q=34DUP01")
        assert r_dup.status_code == 200
        assert r_dup.json() == []

        # Conflicting plates for ONE door produce identical results regardless of response order
        for order in (
            [
                {"doorNumber": "C-466", "plate": "34 ONE 01"},
                {"doorNumber": "C-466", "plate": "34 TWO 02"},
            ],
            [
                {"doorNumber": "C-466", "plate": "34 TWO 02"},
                {"doorNumber": "C-466", "plate": "34 ONE 01"},
            ],
        ):
            deps.clear_fleet_store()
            vehicle_cache.clear_cache()
            monkeypatch.setattr(
                arac_client.AracClient,
                "_post_json",
                AsyncMock(return_value={"isSuccess": True, "data": order}),
            )
            r_door = client.get("/v1/arac/suggest?q=C-466")
            assert r_door.status_code == 200
            assert r_door.json() == [{"doorNumber": "C-466", "plate": "", "source": "arac"}]

    def test_suggest_rejects_non_navigable_door_identifiers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """MEDIUM 2: /v1/arac/suggest rejects door IDs that fail the detail endpoint regex (e.g. 'C 466', 'C/466')."""
        # Seed invalid AND valid door identifiers in SQLite
        vehicle_cache.upsert_vehicles_batch(
            [
                {"door_number": "C 466", "plate": "34 BAD 01"},
                {"door_number": "C/466", "plate": "34 BAD 02"},
                {"door_number": "C-466", "plate": "34 OK 03"},
            ]
        )

        # 1. Upstream returns invalid door IDs -> rejected, falls back to validated SQLite cache (only C-466)
        monkeypatch.setattr(
            arac_client.AracClient,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [
                        {"doorNumber": "C 466", "plate": "34 BAD 01"},
                        {"doorNumber": "C/466", "plate": "34 BAD 02"},
                    ],
                }
            ),
        )
        client = TestClient(app)
        resp = client.get("/v1/arac/suggest?q=466")
        assert resp.status_code == 200
        assert resp.json() == [{"doorNumber": "C-466", "plate": "34 OK 03", "source": "cache"}]

    @pytest.mark.asyncio
    async def test_stop_flush_reports_real_sqlite_transaction_failure(self) -> None:
        """MEDIUM 1: Real SQLite constraint/trigger failure propagates False through flush_stop_writes()."""
        conn = stop_cache.get_db_connection()
        conn.execute(
            """
            CREATE TRIGGER reject_bad_stop
            BEFORE INSERT ON stop_cache
            WHEN NEW.stop_code = 'BAD_STOP'
            BEGIN
                SELECT RAISE(ABORT, 'simulated sqlite write failure');
            END;
            """
        )
        conn.commit()

        # Real SQLite failure inside upsert_stops_batch must return False and fail flush_stop_writes()
        deps.record_stops_batch([{"stop_code": "BAD_STOP", "stop_name": "Broken"}])
        assert await deps.flush_stop_writes(timeout=3.0) is False
        assert stop_cache.get_stop("BAD_STOP") is None

        # Multi-batch aggregation: if batch 1 fails and batch 2 succeeds during one flush window, flush returns False
        deps.record_stops_batch([{"stop_code": "BAD_STOP", "stop_name": "Broken"}])
        deps.record_stops_batch([{"stop_code": "GOOD_STOP", "stop_name": "Valid"}])
        assert await deps.flush_stop_writes(timeout=3.0) is False

        # Clean standalone write succeeds
        deps.record_stops_batch([{"stop_code": "OK_STOP", "stop_name": "Healthy"}])
        assert await deps.flush_stop_writes(timeout=3.0) is True
        assert (stop_cache.get_stop("OK_STOP") or {}).get("stop_name") == "Healthy"

    def test_suggest_batches_plate_only_reads_and_isolates_sqlite_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Perf: 20 unresolved plate-only suggestions execute <=1 batched SQLite query, and SQLite errors do not cause 500."""
        batch_calls: list[list[str]] = []
        orig_batched = vehicle_cache.get_vehicles_by_clean_plates

        def spy_batched(plates: list[str]) -> dict[str, dict[str, Any]]:
            batch_calls.append(list(plates))
            return orig_batched(plates)

        monkeypatch.setattr(vehicle_cache, "get_vehicles_by_clean_plates", spy_batched)
        monkeypatch.setattr(
            arac_client.AracClient,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [{"doorNumber": "", "plate": f"34 UNK {i:02d}"} for i in range(20)],
                }
            ),
        )
        client = TestClient(app)
        r1 = client.get("/v1/arac/suggest?q=34UNK")
        assert r1.status_code == 200
        assert len(batch_calls) == 1
        assert len(batch_calls[0]) == 20

        # Simulated SQLite read error must NOT return HTTP 500 when another valid upstream suggestion exists
        monkeypatch.setattr(
            vehicle_cache,
            "get_vehicles_by_clean_plates",
            MagicMock(side_effect=RuntimeError("sqlite locked")),
        )
        monkeypatch.setattr(
            arac_client.AracClient,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [
                        {"doorNumber": "", "plate": "34 UNK 99"},
                        {"doorNumber": "C-466", "plate": "34 OK 46"},
                    ],
                }
            ),
        )
        r2 = client.get("/v1/arac/suggest?q=34OK46")
        assert r2.status_code == 200
        assert r2.json() == [{"doorNumber": "C-466", "plate": "34 OK 46", "source": "arac"}]

    def test_parse_observation_ts_rejects_oversized_strings_before_lru(self) -> None:
        """Perf: Oversized malformed timestamp strings (>64 chars) are rejected before LRU cache insertion."""
        deps._parse_observation_ts_str.cache_clear()
        before = deps._parse_observation_ts_str.cache_info().currsize
        huge = "2026-12-20T10:00:00+" + ("9" * 1000)
        assert deps._parse_observation_ts(huge) is None
        after = deps._parse_observation_ts_str.cache_info().currsize
        assert after == before
        # Normal valid timestamp still parses and caches
        assert deps._parse_observation_ts("10:15:30") == ("tod", 10 * 3600.0 + 15 * 60.0 + 30.0)
        assert time.monotonic() >= 0.0
