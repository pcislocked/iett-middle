"""Tests for Metrobüs schedule microbundler and frequency-band grouping."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import external_policy
from app.services.cache import cache_clear
from app.services.metrobus_summary import group_departure_frequencies


def _seq(start_min: int, end_min: int, step_min: int) -> list[str]:
    return [
        f"{(m % 1440) // 60:02d}:{(m % 1440) % 60:02d}"
        for m in range(start_min, end_min + 1, step_min)
    ]


def test_frequency_grouping_splits_5min_to_3min_regime_shift():
    times = [*_seq(10 * 60, 16 * 60, 5), *_seq(16 * 60 + 3, 19 * 60 + 30, 3)]
    res = group_departure_frequencies(times, now_minutes=17 * 60 + 10)
    assert len(res["bands"]) == 2
    assert res["bands"][0]["start_time"] == "10:00"
    assert res["bands"][0]["end_time"] == "16:00"
    assert res["bands"][0]["min_interval_min"] == 5
    assert res["bands"][0]["max_interval_min"] == 5
    assert res["bands"][1]["start_time"] == "16:00"
    assert res["bands"][1]["end_time"] == "19:30"
    assert res["bands"][1]["min_interval_min"] == 3
    assert res["bands"][1]["max_interval_min"] == 3
    assert res["next_departure"] == "17:12"


def test_frequency_grouping_handles_midnight_rollover():
    times = [*_seq(6 * 60, 8 * 60, 10), "23:40", "23:50", "00:00", "00:10"]
    res = group_departure_frequencies(times, now_minutes=5)
    assert res["first_departure"] == "06:00"
    assert res["last_departure"] == "00:10"
    assert res["next_departure"] == "00:10"


@pytest.fixture
def client():
    asyncio.run(cache_clear())
    with TestClient(app) as c:
        yield c
    asyncio.run(cache_clear())


def test_metrobus_summary_endpoint_merges_regimes_and_lines(client: TestClient):
    async def fake_schedule(code: str):
        if code == "34G":
            times = [*_seq(0, 5 * 60, 10), *_seq(6 * 60, 23 * 60, 5)]
        elif code in {"34AS", "34BZ"}:
            times = [
                *_seq(6 * 60, 10 * 60, 3),
                *_seq(10 * 60, 16 * 60, 5),
                *_seq(16 * 60, 20 * 60, 3),
            ]
        else:
            times = []
        return [
            {
                "route_code": code,
                "route_name": code,
                "route_variant": f"{code}_G_D0",
                "direction": "G",
                "day_type": "H",
                "service_type": "Normal",
                "departure_time": t,
            }
            for t in times
        ]

    with (
        patch("app.routers.routes.fetch_route_schedule_data", side_effect=fake_schedule),
        patch(
            "app.routers.routes.fetch_filtered_announcements",
            new=AsyncMock(
                return_value=[
                    {
                        "route_code": "34AS",
                        "route_name": "34AS",
                        "type": "Bilgi",
                        "updated_at": "",
                        "message": "Test duyuru",
                    }
                ]
            ),
        ),
    ):
        resp = client.get("/v1/metrobus/summary?day_type=H")
        assert resp.status_code == 200
        body = resp.json()
        assert body["day_type"] == "H"
        night_regime = next(r for r in body["regimes"] if r["id"] == "night")
        assert night_regime["active_lines"] == ["34G"]
        assert night_regime["min_interval_min"] == 10
        assert night_regime["line_frequencies"] == [
            {
                "route_code": "34G",
                "min_interval_min": 10,
                "max_interval_min": 10,
                "trip_count": 24,
            }
        ]
        day_regime = next(r for r in body["regimes"] if r["id"] == "daytime")
        assert set(day_regime["active_lines"]) == {"34G", "34BZ", "34AS"}
        as_line = next(line for line in body["lines"] if line["route_code"] == "34AS")
        assert len(as_line["bands"]) == 3
        assert len(body["announcements"]) == 1


def test_metrobus_summary_excluded_from_external_public_rest():
    assert external_policy.is_external_rest_path_allowed("GET", "/v1/metrobus/summary", {}) is False


def test_summary_recovers_and_tracks_the_selected_service_day(client: TestClient):
    async def schedule(code):
        return [
            {"day_type": "H", "direction": "G", "departure_time": t}
            for t in ("00:10", "06:00", "23:50")
        ]

    with (
        patch(
            "app.services.metrobus_summary.current_istanbul_day_and_minutes",
            return_value=("H", 1435, "23:55"),
        ) as clock,
        patch("app.routers.routes.fetch_route_schedule_data", side_effect=schedule),
        patch("app.routers.routes.fetch_filtered_announcements", side_effect=[RuntimeError(), []]),
    ):
        url = "/v1/metrobus/summary?day_type=H"
        assert client.get(url).json()["announcements_degraded"]
        data = client.get(url).json()
        assert not data["announcements_degraded"]
        assert data["lines"][0]["active_now"]
        assert data["lines"][0]["next_departure"] == "00:10"
        assert any(r["is_active_now"] for r in data["regimes"])
        clock.return_value = ("P", 1435, "23:55")
        preview = client.get(url).json()
        assert not any(r["is_active_now"] for r in preview["regimes"])
        assert not preview["lines"][0]["active_now"]
        assert preview["lines"][0]["next_departure"] is None
