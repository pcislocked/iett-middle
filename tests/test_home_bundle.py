"""Tests for POST /v1/home/bundle."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import external_policy
from app.services.cache import cache_hit_time


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_home_bundle_returns_stops_nearby_routes_and_isolates_errors(client: TestClient):
    async def fake_detail(dcode: str):
        if dcode == "999999":
            raise RuntimeError("boom")
        return {
            "dcode": dcode,
            "name": "HACIOSMAN METRO" if dcode == "114071" else f"STOP {dcode}",
            "latitude": 41.0,
            "longitude": 29.0,
            "direction": "KADIKÖY",
        }

    async def fake_arrivals(dcode: str, via=None, force=False):
        if dcode == "999999":
            raise RuntimeError("upstream_fail")
        return [
            {
                "route_code": "14M",
                "destination": "KADIKÖY",
                "eta_minutes": 4,
                "eta_raw": "4 dk",
                "plate": "34 HO 1919",
                "kapino": "A-1608",
            }
        ]

    async def fake_nearby(lat: float, lon: float, radius: float = 500.0, limit: int = 15):
        return [
            {
                "stop_code": "401031",
                "stop_name": "KADIKÖY RIHTIM",
                "latitude": 40.9915,
                "longitude": 29.0239,
                "district": "Kadıköy",
                "direction": "KADIKÖY",
                "distance_m": 120.0,
            }
        ]

    with (
        patch("app.routers.stops.fetch_stop_detail_data", side_effect=fake_detail),
        patch("app.routers.stops.fetch_stop_arrivals_data", side_effect=fake_arrivals),
        patch("app.routers.stops.fetch_nearby_stops_data", side_effect=fake_nearby),
        patch("app.routers.routes.get_route_metadata", new=AsyncMock(return_value=[])),
        patch("app.routers.routes.fetch_route_schedule_data", new=AsyncMock(return_value=[])),
        patch("app.routers.home.cache_get_stale_ok", new=AsyncMock(return_value=[])),
    ):
        resp = client.post(
            "/v1/home/bundle",
            json={
                "stop_codes": ["114071", "114071", "invalid", "999999"],
                "route_codes": ["14m"],
                "lat": 40.9915,
                "lon": 29.0239,
                "include_nearby_arrivals": True,
                "include_global_notices": True,
                "include_official_announcements": False,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["server_time"]["timezone"] == "Europe/Istanbul"
        assert body["stops"]["114071"]["detail"]["name"] == "HACIOSMAN METRO"
        assert len(body["stops"]["114071"]["arrivals"]) == 1
        assert body["stops"]["114071"]["error"] is None
        # Nearby stop 401031 also hydrated automatically
        assert "401031" in body["stops"]
        # Failing stop isolated without failing the bundle
        assert body["stops"]["999999"]["error"] == "RuntimeError"
        assert body["stops"]["999999"]["arrivals"] == []
        assert "14M" in body["routes"]


def test_home_bundle_excluded_from_external_public_rest():
    assert external_policy.is_external_rest_path_allowed("POST", "/v1/home/bundle", {}) is False
    assert external_policy.is_external_rest_path_allowed("GET", "/v1/home/bundle", {}) is False


def test_bundle_preserves_each_stop_cache_timestamp(client: TestClient):
    async def arrivals(code, **kwargs):
        stamp = cache_hit_time.get()
        assert isinstance(stamp, dict)
        stamp["hit_time"] = 60 if code == "1234" else 120
        return []

    with (
        patch("app.routers.stops.fetch_stop_arrivals_data", side_effect=arrivals),
        patch("app.routers.home.get_stop_info_by_code", return_value={"stop_name": "A"}),
    ):
        stops = client.post("/v1/home/bundle", json={"stop_codes": ["1234", "5678"]}).json()[
            "stops"
        ]
    assert stops["1234"]["arrivals_updated_at"] == "1970-01-01T00:01:00+00:00"
    assert stops["5678"]["arrivals_updated_at"] == "1970-01-01T00:02:00+00:00"
