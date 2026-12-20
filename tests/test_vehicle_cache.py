"""Unit tests for app.services.vehicle_cache."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services import vehicle_cache


class TestVehicleCache:
    def setup_method(self) -> None:
        vehicle_cache.clear_cache()

    def teardown_method(self) -> None:
        vehicle_cache.clear_cache()

    def test_upsert_and_get_by_kapino(self) -> None:
        vehicle_cache.upsert_vehicle("M-2001", "34 TP 2001", "hash_2001")
        # Direct kapino
        res = vehicle_cache.get_vehicle("M-2001")
        assert res is not None
        assert res["door_number"] == "M-2001"
        assert res["plate"] == "34 TP 2001"
        assert res["hash_value"] == "hash_2001"

        # Dash-agnostic kapino
        res2 = vehicle_cache.get_vehicle("M2001")
        assert res2 is not None
        assert res2["door_number"] == "M-2001"

        # Space and dash agnostic plate
        res3 = vehicle_cache.get_vehicle("34TP2001")
        assert res3 is not None
        assert res3["door_number"] == "M-2001"

    def test_get_hash_dynamic_no_cache(self) -> None:
        vehicle_cache.upsert_vehicle("C-1753", "34 HO 1753", "fresh_hash")
        # ARAC dynamic hashes are single-use tokens; get_hash always returns None
        assert vehicle_cache.get_hash("C-1753", max_age=60.0) is None
        assert vehicle_cache.get_hash("C-1753", max_age=0.001) is None

    def test_batch_upsert_and_search(self) -> None:
        items = [
            {"doorNumber": "O-3001", "plate": "34 OA 3001", "value": "h1"},
            {"doorNumber": "O-3002", "plate": "34 OA 3002", "value": "h2"},
            {"doorNumber": "K-1234", "plate": "34 KA 1234", "value": "h3"},
        ]
        vehicle_cache.upsert_vehicles_batch(items)

        search_res = vehicle_cache.search_vehicles("300", limit=10)
        assert len(search_res) == 2
        doors = [r["door_number"] for r in search_res]
        assert "O-3001" in doors
        assert "O-3002" in doors

    def test_invalid_query_returns_none_or_empty(self) -> None:
        assert vehicle_cache.get_vehicle("") is None
        assert vehicle_cache.get_vehicle("---") is None
        assert vehicle_cache.get_vehicle("NONEXISTENT") is None
        assert vehicle_cache.get_hash("") is None
        assert vehicle_cache.get_hash("NONEXISTENT") is None
        assert vehicle_cache.search_vehicles("") == []
        assert vehicle_cache.search_vehicles("   ") == []

    def test_batch_upsert_empty_or_invalid_items(self) -> None:
        vehicle_cache.upsert_vehicles_batch([])
        vehicle_cache.upsert_vehicles_batch(
            [{}, {"doorNumber": ""}, {"doorNumber": "---"}, {"plate": "34 ONLY"}]
        )
        assert vehicle_cache.search_vehicles("ONLY") == []

    def test_upsert_vehicle_conflict_and_hash_none(self) -> None:
        # Upsert with empty clean string
        vehicle_cache.upsert_vehicle("---")
        assert vehicle_cache.get_vehicle("---") is None

        # Insert without hash
        vehicle_cache.upsert_vehicle("B-500", "34 BB 500")
        assert vehicle_cache.get_hash("B-500") is None
        veh = vehicle_cache.get_vehicle("B-500")
        assert veh is not None
        assert veh["plate"] == "34 BB 500"

        # Update existing vehicle with new plate and hash
        vehicle_cache.upsert_vehicle("B-500", "34 BB 501", "new_hash")
        veh_updated = vehicle_cache.get_vehicle("B-500")
        assert veh_updated is not None
        assert veh_updated["plate"] == "34 BB 501"
        assert vehicle_cache.get_hash("B-500") is None

        # Test close_connection and reconnect
        vehicle_cache.close_connection()
        conn = vehicle_cache.get_db_connection()
        assert conn is not None

    @pytest.mark.asyncio
    async def test_vehicle_cache_concurrent_read_write_no_event_loop_stall(
        self, tmp_path: Path
    ) -> None:
        import asyncio

        from app.config import settings

        db_file = tmp_path / "wal_vehicles.db"
        orig_path = settings.vehicle_cache_path
        settings.vehicle_cache_path = str(db_file)
        vehicle_cache.close_connection()

        try:
            # Prepopulate with 1 vehicle so reader can query it
            vehicle_cache.upsert_vehicle("TARGET-1", "34 TARGET 1")

            # 1,000 items to batch insert in background thread
            batch = [
                {"doorNumber": f"BUS-{i}", "plate": f"34 BUS {i}", "value": f"hash_{i}"}
                for i in range(1000)
            ]

            async def _reader():
                # Perform 50 rapid reads while batch write is proceeding
                for _ in range(50):
                    v = await asyncio.to_thread(vehicle_cache.get_vehicle, "TARGET-1")
                    assert v is not None
                    assert v["door_number"] == "TARGET-1"
                    await asyncio.sleep(0.001)

            async def _writer():
                await asyncio.to_thread(vehicle_cache.upsert_vehicles_batch, batch)

            # Run concurrently in WAL mode
            await asyncio.gather(_writer(), _reader())

            # Verify batch was written
            res = vehicle_cache.get_vehicle("BUS-500")
            assert res is not None
            assert res["plate"] == "34 BUS 500"

            info = vehicle_cache.get_cache_info()
            assert info["is_memory"] is False
            assert info["fallback_reason"] is None
            assert info["record_count"] == 1001
            assert info["active_path"] == str(db_file)
        finally:
            vehicle_cache.close_connection()
            settings.vehicle_cache_path = orig_path
