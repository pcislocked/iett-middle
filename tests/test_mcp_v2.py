"""Tests for MCP v2 identity, live_url links, composite tools, and stop search district ranking."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app import deps
from app.config import settings
from app.main import app
from app.models.stop import NearbyStop
from app.services import external_policy

_MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-11-25",
}


@pytest.fixture
def client():
    external_policy.reset_external_policy_state()
    with TestClient(app) as c:
        yield c
    external_policy.reset_external_policy_state()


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
        patch("app.routers.routes.fetch_route_schedule_data", new=AsyncMock(return_value=[])),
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
