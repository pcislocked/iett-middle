"""Tests for non-blocking background plate enrichment and zero-SOAP warm destination resolution."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import deps
from app.routers import stops as stops_router
from app.services.cache import cache_set


@pytest.mark.asyncio
async def test_bundle_fast_offloads_plate_enrichment_and_warms_followup_stop_page():
    """bundle_fast=True must not block on get_bus_location, while background warmer fills plates."""
    plate_gate = asyncio.Event()
    bus_loc_calls: list[str] = []

    async def slow_bus_location(kapino: str, session):
        bus_loc_calls.append(kapino)
        await plate_gate.wait()
        return {"kapino": kapino, "plate": "34 HO 7777"}

    raw_items = [
        {
            "hatkodu": "15F",
            "hatadi": "BEYKOZ - KADIKÖY",
            "dakika": "3",
            "saat": "17:03",
            "kapino": "M-7777",
            "son_konum": "29.0884,41.0912",
            "son_hiz": "30",
            "son_konum_saati": "2026-12-21 17:00:00",
        }
    ]
    ntcapi_arrivals = AsyncMock(return_value=raw_items)

    try:
        with (
            patch("app.routers.stops.ntcapi_client.get_stop_arrivals", ntcapi_arrivals),
            patch(
                "app.routers.stops.ntcapi_client.get_bus_location", side_effect=slow_bus_location
            ),
            patch("app.routers.stops.get_session", return_value=MagicMock()),
        ):
            # Returns immediately even though plate_gate is not set!
            first = await asyncio.wait_for(
                stops_router.fetch_stop_arrivals_data("301341", bundle_fast=True),
                timeout=0.5,
            )
            assert len(first) == 1
            assert first[0].kapino == "M-7777"
            assert first[0].plate is None

            # Let background task run and complete
            await asyncio.sleep(0.02)
            assert bus_loc_calls == ["M-7777"]
            plate_gate.set()
            await asyncio.sleep(0.05)

            assert deps.get_plate_by_kapino("M-7777") == "34 HO 7777"

            # Follow-up StopPage call hits warm cache (0 extra ntcapi_arrivals calls) AND gets plate!
            followup = await stops_router.fetch_stop_arrivals_data("301341", bundle_fast=False)
            assert followup[0].plate == "34 HO 7777"
            assert ntcapi_arrivals.await_count == 1
    finally:
        plate_gate.set()
        await stops_router.cancel_plate_enrichment_tasks()


@pytest.mark.asyncio
async def test_bundle_fast_uses_warm_route_name_and_skips_cold_soap_search():
    """bundle_fast=True resolves incomplete destinations from RAM cache and skips cold SOAP."""
    await cache_set("routes:name:15F", "BEYKOZ - KADIKÖY", 86400)

    raw_items = [
        {"hatkodu": "15F", "hatadi": "BEYKOZ -", "dakika": "2", "saat": "17:02"},
        {"hatkodu": "99Z", "hatadi": "COLD -", "dakika": "5", "saat": "17:05"},
    ]
    mock_iett = MagicMock()
    mock_iett.search_routes = AsyncMock(return_value=[])

    with (
        patch(
            "app.routers.stops.ntcapi_client.get_stop_arrivals", AsyncMock(return_value=raw_items)
        ),
        patch("app.routers.stops.IettClient", return_value=mock_iett),
        patch("app.routers.stops.get_session", return_value=MagicMock()),
    ):
        arrivals = await stops_router.fetch_stop_arrivals_data("301341", bundle_fast=True)

    by_rc = {a.route_code: a for a in arrivals}
    assert by_rc["15F"].destination == "BEYKOZ - KADIKÖY"
    assert by_rc["99Z"].destination == "COLD"
    mock_iett.search_routes.assert_not_called()

    # Once routes:name:99Z warms later, follow-up StopPage read repairs the cached "COLD -" destination!
    await cache_set("routes:name:99Z", "COLD - MERKEZ", 86400)
    with patch("app.routers.stops.get_session", return_value=MagicMock()):
        repaired = await stops_router.fetch_stop_arrivals_data("301341", bundle_fast=False)
    repaired_by_rc = {a.route_code: a for a in repaired}
    assert repaired_by_rc["99Z"].destination == "COLD - MERKEZ"
    await stops_router.cancel_plate_enrichment_tasks()
