"""Tests for MCP v2 identity, live_url links, composite tools, and stop search district ranking."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app import deps
from app.config import settings
from app.models.stop import NearbyStop
from app.routers.mcp import _enrich_route, _gather_cancel_on_error
from app.services.ntcapi_client import ExternalNtcApiBudgetError

_MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-11-25",
}


def test_metrobus_link_opens_the_whole_corridor_separately_from_route():
    route = _enrich_route({"hat_kodu": "34G"})
    assert route["live_url"].endswith("/routes/34G")
    assert route["metrobus_url"].endswith("/metrobus")
    assert "metrobus_url" not in _enrich_route({"hat_kodu": "134G"})


@pytest.mark.asyncio
async def test_composite_fanout_cancels_siblings_after_budget_failure():
    sibling_cancelled = asyncio.Event()
    sibling_started = asyncio.Event()

    async def sibling() -> None:
        sibling_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            sibling_cancelled.set()
            raise

    async def budget_failure() -> None:
        await sibling_started.wait()
        raise ExternalNtcApiBudgetError("external cap")

    with pytest.raises(ExternalNtcApiBudgetError):
        await _gather_cancel_on_error(sibling(), budget_failure())

    assert sibling_cancelled.is_set()


@pytest.mark.parametrize(
    ("name", "target", "source"),
    [
        ("get_route_schedule", "route", "routes.fetch_route_schedule_data"),
        ("get_route_buses", "route", "routes.fetch_route_buses_data"),
        ("get_announcements", "route", "routes.fetch_route_announcements_data"),
        ("get_announcements", "stop", "stops.fetch_stop_announcements_data"),
    ],
)
def test_scoped_tools_keep_live_links_even_for_empty_results(
    client, monkeypatch, name, target, source
):
    monkeypatch.setattr(settings, "enable_mcp", True)
    args = {"route_code": "34G"} if target == "route" else {"stop_code": "301341"}
    with patch(f"app.routers.{source}", new=AsyncMock(return_value=[])):
        result = client.post(
            "/mcp",
            headers=_MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": args},
            },
        ).json()["result"]
    assert not result["isError"]
    payload = json.loads(result["content"][0]["text"])
    if target == "route":
        assert payload["live_url"].endswith("/routes/34G")
        assert payload["metrobus_url"].endswith("/metrobus")
    else:
        assert payload["live_url"].endswith("/stops/301341")
        assert "metrobus_url" not in payload


def test_stop_search_prioritizes_matching_district_over_rural_exact_name():
    deps.clear_stop_store()
    try:
        deps.update_stop_index(
            [
                NearbyStop(
                    stop_code="202951",
                    stop_name="KADIKÖY",
                    latitude=41.17,
                    longitude=29.61,
                    district="Şile",
                ),
                NearbyStop(
                    stop_code="401031",
                    stop_name="KADIKÖY RIHTIM1 PERON",
                    latitude=40.9915,
                    longitude=29.0239,
                    district="Kadıköy",
                ),
            ]
        )
        results = deps.search_stops_in_memory("Kadıköy", limit=10)
        assert [s["stop_code"] for s in results] == ["401031", "202951"]
    finally:
        deps.clear_stop_store()


def test_mcp_v2_identity_and_composite_tools(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "enable_mcp", True)
    init_resp = client.post(
        "/mcp",
        headers=_MCP_HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25"},
        },
    )
    assert init_resp.status_code == 200
    init_result = init_resp.json()["result"]
    assert init_result["serverInfo"]["title"] == "iett-pwa (pcislocked)"
    assert "Google Maps" in init_result["instructions"]
    assert "live_url" in init_result["instructions"]

    list_resp = client.post(
        "/mcp",
        headers=_MCP_HEADERS,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    tool_names = {t["name"] for t in list_resp.json()["result"]["tools"]}
    assert {"get_nearby_departures", "get_stop_overview", "get_route_overview"}.issubset(tool_names)

    with (
        patch(
            "app.routers.stops.fetch_nearby_stops_data",
            new=AsyncMock(
                return_value=[
                    {
                        "stop_code": "401031",
                        "stop_name": "KADIKÖY RIHTIM1 PERON",
                        "latitude": 40.9915,
                        "longitude": 29.0239,
                        "district": "Kadıköy",
                        "direction": "KADIKÖY",
                        "distance_m": 240.0,
                    }
                ]
            ),
        ),
        patch(
            "app.routers.stops.fetch_stop_arrivals_data",
            new=AsyncMock(
                return_value=[
                    {
                        "route_code": "14M",
                        "destination": "KADIKÖY",
                        "eta_minutes": 4,
                        "eta_raw": "4 dk",
                        "kapino": "A-1608",
                    }
                ]
            ),
        ),
    ):
        nd_resp = client.post(
            "/mcp",
            headers=_MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "get_nearby_departures",
                    "arguments": {"lat": 40.9915, "lon": 29.0239},
                },
            },
        )
        assert nd_resp.status_code == 200
        payload = json.loads(nd_resp.json()["result"]["content"][0]["text"])
        stop = payload["stops"][0]
        assert stop["live_url"] == "https://iett.pcislocked.net/stops/401031"
        assert stop["walk_minutes"] == 3
        assert stop["arrivals"][0]["live_url"] == "https://iett.pcislocked.net/arac/bus/A-1608"

    with (
        patch(
            "app.routers.routes.get_route_metadata",
            new=AsyncMock(return_value=[{"full_name": "KAVACIK - KADIKÖY"}]),
        ),
        patch(
            "app.routers.routes.fetch_route_buses_data",
            new=AsyncMock(return_value=[{"kapino": "A-1608", "latitude": 41.0, "longitude": 29.0}]),
        ),
        patch(
            "app.routers.mcp.current_istanbul_day_and_minutes", return_value=("H", 1435, "23:55")
        ),
        patch(
            "app.routers.routes.fetch_route_schedule_data",
            return_value=[
                {"day_type": "H", "direction": "G", "departure_time": t}
                for t in ("00:10", "06:00", "23:50")
            ],
        ),
        patch("app.routers.routes.fetch_route_announcements_data", new=AsyncMock(return_value=[])),
    ):
        ro_resp = client.post(
            "/mcp",
            headers=_MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "get_route_overview", "arguments": {"route_code": "14M"}},
            },
        )
        assert ro_resp.status_code == 200
        ro_payload = json.loads(ro_resp.json()["result"]["content"][0]["text"])
        assert ro_payload["live_url"] == "https://iett.pcislocked.net/routes/14M"
        assert ro_payload["buses"][0]["live_url"] == "https://iett.pcislocked.net/arac/bus/A-1608"
        assert ro_payload["schedule"]["directions"]["G"]["upcoming_departures"] == ["00:10"]


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("get_stop_overview", {"stop_code": "401031"}),
        ("get_nearby_departures", {"lat": 41, "lon": 29}),
        (
            "get_route_overview",
            {
                "route_code": "14M",
                "include_buses": False,
                "include_schedule": False,
                "include_announcements": False,
            },
        ),
    ],
)
def test_composites_propagate_budget_exhaustion(client, monkeypatch, name, arguments):
    monkeypatch.setattr(settings, "enable_mcp", True)
    with (
        patch("app.routers.stops.fetch_nearby_stops_data", return_value=[{"stop_code": "401031"}]),
        patch("app.routers.stops.fetch_stop_detail_data", return_value={"dcode": "401031"}),
        patch(
            "app.routers.stops.fetch_stop_arrivals_data",
            side_effect=ExternalNtcApiBudgetError("limit"),
        ),
        patch(
            "app.routers.routes.get_route_metadata", side_effect=ExternalNtcApiBudgetError("limit")
        ),
    ):
        result = client.post(
            "/mcp",
            headers=_MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        ).json()["result"]
    assert result["isError"] is True
    assert "budget" in result["content"][0]["text"].lower()
