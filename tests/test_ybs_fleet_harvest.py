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


def test_partial_freshness_guard_rejects_over_12h_stale_midnight_and_missing_timestamps(
    monkeypatch: pytest.MonkeyPatch,
):
    """Explicit >12h old dates, 23:59 vs 00:01 midnight rollover, and empty last_seen must not overwrite."""
    import datetime

    tz_tr = datetime.timezone(datetime.timedelta(hours=3))
    today_tr = datetime.datetime.now(tz_tr).date()
    two_days_ago_tr = today_tr - datetime.timedelta(days=2)
    frozen_now = datetime.datetime(
        today_tr.year, today_tr.month, today_tr.day, 0, 2, 0, tzinfo=tz_tr
    ).timestamp()
    monkeypatch.setattr(deps.time, "time", lambda: frozen_now)

    fresh = BusPosition(
        kapino="C-3001",
        latitude=41.0600,
        longitude=29.0600,
        speed=40,
        last_seen=f"{today_tr.isoformat()} 00:01:00",
        route_code="15F",
    )
    deps.update_fleet([fresh], is_full_snapshot=True)

    # 1. Explicitly dated observation >12h older must be rejected
    very_old = BusPosition(
        kapino="C-3001",
        latitude=41.0001,
        longitude=29.0001,
        speed=5,
        last_seen=f"{two_days_ago_tr.isoformat()} 10:00:00",
        route_code="15F",
        has_usb=True,
    )
    deps.update_fleet([very_old], is_full_snapshot=False)
    bus, _ = deps.find_bus_in_fleet("C-3001")
    assert bus is not None
    assert bus["latitude"] == pytest.approx(41.0600)
    assert bus["has_usb"] is True

    # 2. Time-only "23:59:00" relative to today 00:01:00 resolves to previous day -> older -> rejected
    midnight_old = BusPosition(
        kapino="C-3001",
        latitude=41.0002,
        longitude=29.0002,
        speed=5,
        last_seen="23:59:00",
        route_code="15F",
        has_wifi=True,
    )
    deps.update_fleet([midnight_old], is_full_snapshot=False)
    bus, _ = deps.find_bus_in_fleet("C-3001")
    assert bus is not None
    assert bus["latitude"] == pytest.approx(41.0600)
    assert bus["has_wifi"] is True

    # 3. Missing timestamp cannot overwrite a timestamped position
    missing_ts = BusPosition(
        kapino="C-3001",
        latitude=41.0003,
        longitude=29.0003,
        speed=5,
        last_seen="",
        route_code="15F",
        accessible=True,
    )
    deps.update_fleet([missing_ts], is_full_snapshot=False)
    bus, _ = deps.find_bus_in_fleet("C-3001")
    assert bus is not None
    assert bus["latitude"] == pytest.approx(41.0600)
    assert bus["accessible"] is True


@pytest.mark.asyncio
async def test_home_stream_and_bus_lookup_work_when_full_fleet_endpoint_is_down(client):
    """When FiloDurum_json is down (0 buses in _fleet), Home stream & stop/bus lookups stay healthy."""
    from app.services import fleet_poller
    from app.services.iett_client import IettApiError

    deps.clear_fleet_store()
    assert deps.get_fleet_snapshot() == []
    assert deps.get_fleet_updated_at() is None

    # Simulate FiloDurum_json returning HTTP error / empty snapshot
    mock_iett = MagicMock()
    mock_iett.get_all_buses = AsyncMock(side_effect=IettApiError("500 Policy Falsified"))
    with patch("app.services.iett_client.IettClient", return_value=mock_iett):
        await fleet_poller.refresh_fleet_once()

    assert deps.get_fleet_snapshot() == []
    assert deps.get_fleet_updated_at() is None

    raw_items = [
        {
            "hatkodu": "500T",
            "hatadi": "TUZLA - CEVİZLİBAĞ",
            "dakika": "3",
            "saat": "17:03",
            "kapino": "O-2211",
            "son_konum": "29.0884,41.0912",
            "son_hiz": "42",
            "son_konum_saati": "2026-12-21 17:00:00",
            "usb": "1",
            "wifi": "0",
            "klima": "1",
            "engelli": "1",
        }
    ]
    with (
        patch(
            "app.routers.home.get_stop_info_by_code",
            return_value={"stop_name": "KAVACIK", "direction": "CEVİZLİBAĞ"},
        ),
        patch(
            "app.routers.stops.ntcapi_client.get_stop_arrivals",
            AsyncMock(return_value=raw_items),
        ),
        patch("app.routers.stops.get_session", return_value=MagicMock()),
        patch("app.routers.home.cache_get_stale_ok", new=AsyncMock(return_value=[])),
    ):
        resp = client.post(
            "/v1/home/bundle/stream",
            json={"stop_codes": ["301341"], "include_global_notices": False},
        )
        assert resp.status_code == 200
        assert '"type":"stop"' in resp.text
        assert '"500T"' in resp.text

        # Follow-up StopPage arrivals works from warm cache even with empty full fleet
        arr_resp = client.get("/v1/stops/301341/arrivals")
        assert arr_resp.status_code == 200
        assert arr_resp.json()[0]["kapino"] == "O-2211"

    # Harvested YBS bus is now queryable via /v1/fleet/{kapino} even while FiloDurum_json is down!
    bus_resp = client.get("/v1/fleet/O-2211")
    assert bus_resp.status_code == 200
    assert bus_resp.json()["route_code"] == "500T"

    # Subsequent empty FiloDurum_json poll must NOT wipe harvested YBS buses
    mock_iett.get_all_buses = AsyncMock(return_value=[])
    with patch("app.services.iett_client.IettClient", return_value=mock_iett):
        await fleet_poller.refresh_fleet_once()
    assert deps.find_bus_in_fleet("O-2211")[0] is not None
    # And fleet:stale watchdog timestamp remains None (not masked)
    assert deps.get_fleet_updated_at() is None


def test_partial_freshness_guard_accepts_live_time_only_ybs_during_over_12h_fleet_outage(
    monkeypatch: pytest.MonkeyPatch,
):
    """During a >12h FiloDurum outage, live time-only YBS updates must NOT be misresolved to yesterday."""
    import datetime

    tz_tr = datetime.timezone(datetime.timedelta(hours=3))
    # Freeze wall clock to 2026-12-21 17:00:05 TR (14 hours after last full snapshot at 03:00:00 TR)
    frozen_now = datetime.datetime(2026, 12, 21, 17, 0, 5, tzinfo=tz_tr).timestamp()
    monkeypatch.setattr(deps.time, "time", lambda: frozen_now)

    pre_outage = BusPosition(
        kapino="D-4001",
        latitude=41.0100,
        longitude=29.0100,
        speed=15,
        last_seen="2026-12-21 03:00:00",
        route_code="15F",
    )
    deps.update_fleet([pre_outage], is_full_snapshot=True)

    live_ybs = BusPosition(
        kapino="D-4001",
        latitude=41.0912,
        longitude=29.0884,
        speed=38,
        last_seen="17:00:00",
        route_code="15F",
    )
    deps.update_fleet([live_ybs], is_full_snapshot=False)

    bus, _ = deps.find_bus_in_fleet("D-4001")
    assert bus is not None
    assert bus["latitude"] == pytest.approx(41.0912)
    assert bus["longitude"] == pytest.approx(29.0884)
    assert bus["speed"] == 38
