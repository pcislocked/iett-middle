"""Tests for zero-waste YBS fleet harvesting, freshness guard, and O(M) incremental fleet indexing."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import deps
from app.models.bus import BusPosition
from app.routers import stops as stops_router


@pytest.mark.asyncio
async def test_ybs_arrivals_harvest_valid_buses_into_fleet_without_masking_fleet_stale():
    """ybs arrival fetch must populate _fleet without touching _fleet_updated_at."""
    raw_items = [
        {
            "hatkodu": "15F",
            "hatadi": "BEYKOZ - KADIKÖY",
            "dakika": "4",
            "saat": "17:04",
            "kapino": "C-1753",
            "son_konum": "29.0884,41.0912",
            "son_hiz": "38",
            "son_konum_saati": "2026-12-21 17:00:00",
            "usb": "1",
            "wifi": "1",
            "klima": "1",
            "engelli": "1",
        },
        {
            # Invalid null-island coordinates must NOT enter _fleet
            "hatkodu": "15F",
            "hatadi": "BEYKOZ - KADIKÖY",
            "dakika": "8",
            "saat": "17:08",
            "kapino": "C-9999",
            "son_konum": "0,0",
            "son_hiz": "0",
            "son_konum_saati": "2026-12-21 17:00:00",
        },
    ]

    with (
        patch(
            "app.routers.stops.ntcapi_client.get_stop_arrivals", AsyncMock(return_value=raw_items)
        ),
        patch("app.routers.stops.get_session", return_value=MagicMock()),
    ):
        arrivals = await stops_router.fetch_stop_arrivals_data("301341", bundle_fast=True)

    assert len(arrivals) == 2
    bus, canonical_k = deps.find_bus_in_fleet("C-1753")
    assert bus is not None
    assert canonical_k == "C-1753"
    assert bus["latitude"] == pytest.approx(41.0912)
    assert bus["longitude"] == pytest.approx(29.0884)
    assert bus["speed"] == 38
    assert bus["has_usb"] is True
    assert bus["has_wifi"] is True
    assert bus["is_air_conditioned"] is True
    assert bus["accessible"] is True

    # Invalid coordinate bus was ignored
    bad_bus, _ = deps.find_bus_in_fleet("C-9999")
    assert bad_bus is None

    # Critical regression guard: partial harvest MUST NOT update _fleet_updated_at (fleet:stale alarm)
    assert deps.get_fleet_updated_at() is None


def test_partial_update_fleet_freshness_guard_preserves_newer_position_and_backfills_amenities():
    """Older partial YBS record must never overwrite a newer fleet_poller position."""
    newer = BusPosition(
        kapino="A-1608",
        plate="34 HO 1608",
        latitude=41.0500,
        longitude=29.0500,
        speed=45,
        last_seen="2026-12-21 17:05:30",
        route_code="UK",
        route_variant="UK_D_KISA",
        direction_letter="D",
    )
    deps.update_fleet([newer], is_full_snapshot=True)

    older_ybs = BusPosition(
        kapino="A-1608",
        latitude=41.0100,
        longitude=29.0100,
        speed=10,
        last_seen="2026-12-21 17:04:10",
        route_code="UK",
        has_usb=True,
        has_wifi=True,
        is_air_conditioned=True,
        accessible=True,
    )
    deps.update_fleet([older_ybs], is_full_snapshot=False)

    bus, _ = deps.find_bus_in_fleet("A-1608")
    assert bus is not None
    # Newer coordinates, speed, timestamp, and route_variant remain untouched
    assert bus["latitude"] == pytest.approx(41.0500)
    assert bus["longitude"] == pytest.approx(29.0500)
    assert bus["speed"] == 45
    assert bus["last_seen"] == "2026-12-21 17:05:30"
    assert bus["route_variant"] == "UK_D_KISA"
    assert deps.get_trail("A-1608") == []
    # Missing amenity flags were still backfilled
    assert bus["has_usb"] is True
    assert bus["has_wifi"] is True
    assert bus["is_air_conditioned"] is True
    assert bus["accessible"] is True


def test_partial_update_fleet_accepts_newer_ybs_and_keeps_incremental_indexes_consistent():
    """Newer partial YBS record updates coordinates, preserves route_variant, and updates O(1) indexes."""
    initial = BusPosition(
        kapino="B-2001",
        plate="34 HO 2001",
        latitude=41.0200,
        longitude=29.0200,
        speed=20,
        last_seen="2026-12-21 17:00:00",
        route_code="UK",
        route_variant="UK_D_KISA",
        direction_letter="D",
    )
    deps.update_fleet([initial], is_full_snapshot=True)

    newer_ybs = BusPosition(
        kapino="B-2001",
        plate="34 HO 2002",
        latitude=41.0300,
        longitude=29.0300,
        speed=35,
        last_seen="2026-12-21 17:01:30",
        route_code="UK",
    )
    deps.update_fleet([newer_ybs], is_full_snapshot=False)

    bus, _ = deps.find_bus_in_fleet("B-2001")
    assert bus is not None
    assert bus["latitude"] == pytest.approx(41.0300)
    assert bus["route_variant"] == "UK_D_KISA"
    assert len(deps.get_trail("B-2001")) == 1

    # Incremental plate index replaced old plate cleanly
    by_new_plate, _ = deps.find_bus_in_fleet("34 HO 2002")
    assert by_new_plate is not None and by_new_plate["kapino"] == "B-2001"
    by_old_plate, _ = deps.find_bus_in_fleet("34 HO 2001")
    assert by_old_plate is None
