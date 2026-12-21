"""Tests for POST /v1/home/bundle/stream (NDJSON progressive streaming) & ?lite=1 schedule."""

from __future__ import annotations

import asyncio
import datetime
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.routers import home as home_router
from app.routers import routes as routes_router
from app.services import cache, external_policy


def _parse_ndjson(raw_text: str) -> list[dict]:
    return [json.loads(line) for line in raw_text.splitlines() if line.strip()]


@pytest.fixture(autouse=True)
def _reset_stream_state():
    home_router.reset_home_bundle_stats()
    yield
    home_router.reset_home_bundle_stats()


def test_home_bundle_stream_excluded_from_external_public_rest():
    assert (
        external_policy.is_external_rest_path_allowed("POST", "/v1/home/bundle/stream", {}) is False
    )
    assert (
        external_policy.is_external_rest_path_allowed("GET", "/v1/home/bundle/stream", {}) is False
    )


def test_home_bundle_stream_progressive_order_and_headers(client: TestClient):
    """Fast stop must be yielded BEFORE slow stop; meta first, done last."""

    async def fake_arrivals(dcode: str, via=None, force=False, bundle_fast=False):
        if dcode == "200002":
            await asyncio.sleep(0.18)
        else:
            await asyncio.sleep(0.01)
        return [
            {
                "route_code": "15F" if dcode == "100001" else "500T",
                "destination": "KADIKÖY",
                "eta_minutes": 3,
                "eta_raw": "17:03",
                "plate": "34 HO 1001",
                "kapino": "A-1001",
            }
        ]

    with (
        patch(
            "app.routers.home.get_stop_info_by_code",
            side_effect=lambda c: {"stop_name": f"DURAK {c}", "direction": "KADIKÖY"},
        ),
        patch("app.routers.stops.fetch_stop_arrivals_data", side_effect=fake_arrivals),
        patch("app.routers.home.cache_get_stale_ok", new=AsyncMock(return_value=[])),
    ):
        resp = client.post(
            "/v1/home/bundle/stream",
            json={
                "stop_codes": ["200002", "100001"],
                "route_codes": [],
                "include_global_notices": True,
            },
        )

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/x-ndjson")
    assert "no-transform" in resp.headers["cache-control"]
    assert resp.headers["x-accel-buffering"] == "no"
    assert resp.headers["x-iett-stream"] == "ndjson-v1"
    assert resp.headers["x-request-id"]

    frames = _parse_ndjson(resp.text)
    assert frames[0]["type"] == "meta"
    assert frames[-1]["type"] == "done"
    stop_frames = [f for f in frames if f["type"] == "stop"]
    assert [f["code"] for f in stop_frames] == ["100001", "200002"]
    assert frames[-1]["ok"] == 2
    assert frames[-1]["errors"] == 0
    assert frames[-1]["timed_out"] == 0


def test_stream_full_in_cache_slim_on_wire_for_stops(client: TestClient):
    """Stream sends <=4 slim arrivals, while server RAM cache stores all 10 full arrivals for StopPage."""
    raw_items = [
        {
            "hatkodu": f"15{i}",
            "hatadi": "BEYKOZ - KADIKÖY",
            "dakika": str(i + 1),
            "saat": f"17:0{i}",
            "kapino": f"C-10{i}",
            "son_konum": "29.0884,41.0912",
            "son_hiz": "32",
            "son_konum_saati": "17:00:00",
            "usb": "1",
            "wifi": "1",
            "klima": "1",
            "engelli": "1",
        }
        for i in range(10)
    ]
    ntcapi_mock = AsyncMock(return_value=raw_items)
    bus_loc_mock = AsyncMock(return_value={"plate": "34 HO 9999"})

    with (
        patch(
            "app.routers.home.get_stop_info_by_code",
            return_value={"stop_name": "KAVACIK", "direction": "KOZYATAĞI"},
        ),
        patch("app.routers.stops.ntcapi_client.get_stop_arrivals", ntcapi_mock),
        patch("app.routers.stops.ntcapi_client.get_bus_location", bus_loc_mock),
        patch("app.routers.stops.get_session", return_value=MagicMock()),
        patch("app.routers.home.cache_get_stale_ok", new=AsyncMock(return_value=[])),
    ):
        stream_resp = client.post(
            "/v1/home/bundle/stream",
            json={"stop_codes": ["301341"], "include_global_notices": False},
        )
        assert stream_resp.status_code == 200
        frames = _parse_ndjson(stream_resp.text)
        stop_frame = next(f for f in frames if f["type"] == "stop" and f["code"] == "301341")

        # Wire frame is slim (4 arrivals)
        assert len(stop_frame["data"]["arrivals"]) == 4
        assert stop_frame["data"]["total_arrivals"] == 10
        assert stop_frame["data"]["arrivals"][0]["route_code"] == "150"
        assert stop_frame["data"]["arrivals"][0]["destination"] == ""

        # Immediate StopPage tap-through hits RAM cache with ALL 10 full arrivals and 0 extra NTCAPI calls
        detail_resp = client.get("/v1/stops/301341/arrivals")
        assert detail_resp.status_code == 200
        full_arrivals = detail_resp.json()
        assert len(full_arrivals) == 10
        assert full_arrivals[0]["destination"] == "BEYKOZ - KADIKÖY"
        assert full_arrivals[0]["kapino"] == "C-100"
        assert full_arrivals[0]["lat"] == pytest.approx(41.0912)
        assert full_arrivals[0]["amenities"]["usb"] is True
        assert ntcapi_mock.await_count == 1


def test_stream_and_schedule_lite_preserve_full_route_cache(client: TestClient):
    """Both stream route frames and ?lite=1 project upcoming departures without trimming RAM cache."""
    now_tr = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3)))
    today_type = "P" if now_tr.weekday() == 6 else "C" if now_tr.weekday() == 5 else "H"
    full_rows = []
    for raw_dt in ("I", "C", "P"):
        for direction in ("D", "G"):
            for hour in range(6, 24):
                full_rows.append(
                    {
                        "GUZERGAH_HAT_KODU": "15F",
                        "K_ORER_SGUZERGAH": f"15F_{direction}_D0",
                        "K_ORER_SYON": direction,
                        "K_ORER_SGUNTIPI": raw_dt,
                        "K_ORER_SSERVISTIPI": "O",
                        "K_ORER_DTSAATGIDIS": f"2026-12-21 {hour:02d}:30:00",
                    }
                )

    ntcapi_sched_mock = AsyncMock(return_value=full_rows)
    with (
        patch("app.routers.routes.ntcapi_client.get_timetable", ntcapi_sched_mock),
        patch(
            "app.routers.routes.get_route_metadata",
            new=AsyncMock(
                return_value=[
                    {
                        "variant_code": "15F_D_D0",
                        "direction": 0,
                        "direction_name": "KADIKÖY",
                        "depar_no": 1,
                    }
                ]
            ),
        ),
        patch("app.routers.routes.get_session", return_value=MagicMock()),
        patch("app.routers.home.cache_get_stale_ok", new=AsyncMock(return_value=[])),
    ):
        # Populate cache via stream
        stream_resp = client.post(
            "/v1/home/bundle/stream",
            json={"stop_codes": [], "route_codes": ["15F"], "include_global_notices": False},
        )
        assert stream_resp.status_code == 200
        frames = _parse_ndjson(stream_resp.text)
        route_frame = next(f for f in frames if f["type"] == "route" and f["code"] == "15F")
        # stream route frames now carry up to 6 departures per direction (<=12 total)
        assert 1 <= len(route_frame["data"]["schedule"]) <= 12
        assert all(r["day_type"] == today_type for r in route_frame["data"]["schedule"])

        # ?lite=1 endpoint also returns compact slice from warm cache
        lite_resp = client.get("/v1/routes/15F/schedule?lite=1")
        assert lite_resp.status_code == 200
        assert 1 <= len(lite_resp.json()) <= 12

        # Full /schedule endpoint returns ALL 108 rows from warm cache (0 extra upstream calls)
        full_resp = client.get("/v1/routes/15F/schedule")
        assert full_resp.status_code == 200
        assert len(full_resp.json()) == len(full_rows)
        assert ntcapi_sched_mock.await_count == 1


def test_stream_exclude_stop_codes_skips_already_hydrated_nearby(client: TestClient):
    nearby = [
        {
            "stop_code": "301341",
            "stop_name": "KAVACIK",
            "latitude": 41.09,
            "longitude": 29.08,
            "distance_m": 50.0,
        },
        {
            "stop_code": "301342",
            "stop_name": "KAVACIK 2",
            "latitude": 41.09,
            "longitude": 29.08,
            "distance_m": 90.0,
        },
    ]
    arrivals_mock = AsyncMock(return_value=[])
    with (
        patch("app.routers.home.get_stop_info_by_code", return_value={"stop_name": "STOP"}),
        patch("app.routers.stops.fetch_nearby_stops_data", new=AsyncMock(return_value=nearby)),
        patch("app.routers.stops.fetch_stop_arrivals_data", arrivals_mock),
        patch("app.routers.home.cache_get_stale_ok", new=AsyncMock(return_value=[])),
    ):
        resp = client.post(
            "/v1/home/bundle/stream",
            json={
                "stop_codes": [],
                "exclude_stop_codes": ["301341"],
                "lat": 41.09,
                "lon": 29.08,
                "include_nearby_arrivals": True,
                "include_global_notices": False,
            },
        )
    assert resp.status_code == 200
    frames = _parse_ndjson(resp.text)
    stop_codes = [f["code"] for f in frames if f["type"] == "stop"]
    assert stop_codes == ["301342"]
    assert arrivals_mock.await_count == 1


def test_stream_rejects_with_503_when_max_active_streams_saturated(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "bundle_max_active_streams", 2)
    home_router._active_streams = 2

    resp = client.post(
        "/v1/home/bundle/stream",
        json={"stop_codes": ["301341"], "include_global_notices": False},
    )
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "2"
    assert resp.headers["x-iett-stream-busy"] == "1"

    stats = home_router.get_bundle_stream_stats()
    assert stats["busy_rejects_5m"] == 1
    assert stats["active_streams"] == 2


def test_stream_deadline_emits_done_with_timed_out_count(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "bundle_stream_deadline_seconds", 0.15)

    async def slow_arrivals(dcode: str, via=None, force=False, bundle_fast=False):
        if dcode == "999999":
            await asyncio.sleep(5.0)
        return []

    with (
        patch("app.routers.home.get_stop_info_by_code", return_value={"stop_name": "STOP"}),
        patch("app.routers.stops.fetch_stop_arrivals_data", side_effect=slow_arrivals),
        patch("app.routers.home.cache_get_stale_ok", new=AsyncMock(return_value=[])),
    ):
        resp = client.post(
            "/v1/home/bundle/stream",
            json={"stop_codes": ["111111", "999999"], "include_global_notices": False},
        )
    assert resp.status_code == 200
    frames = _parse_ndjson(resp.text)
    assert frames[0]["type"] == "meta"
    assert frames[-1]["type"] == "done"
    assert frames[-1]["ok"] == 1
    assert frames[-1]["timed_out"] == 1
    assert home_router.get_bundle_stream_stats()["active_streams"] == 0


@pytest.mark.asyncio
async def test_stream_disconnect_cancels_queued_tasks_without_upstream_calls(
    monkeypatch: pytest.MonkeyPatch,
):
    """When client disconnects mid-stream, queued unstarted stops must never call upstream."""
    monkeypatch.setattr(settings, "bundle_max_concurrency", 1)
    monkeypatch.setattr(settings, "bundle_stream_deadline_seconds", 5.0)

    called_stops: list[str] = []
    disconnected = False

    async def fake_arrivals(dcode: str, via=None, force=False, bundle_fast=False):
        nonlocal disconnected
        called_stops.append(dcode)
        await asyncio.sleep(0.03)
        disconnected = True
        return []

    class FakeRequest:
        async def is_disconnected(self) -> bool:
            return disconnected

    payload = home_router.HomeBundleRequest(
        stop_codes=["100001", "100002", "100003", "100004", "100005"],
        include_global_notices=False,
    )

    with (
        patch("app.routers.home.get_stop_info_by_code", return_value={"stop_name": "STOP"}),
        patch("app.routers.stops.fetch_stop_arrivals_data", side_effect=fake_arrivals),
    ):
        resp = await home_router.stream_home_bundle.__wrapped__(FakeRequest(), payload)  # type: ignore[arg-type,attr-defined]
        chunks = [chunk async for chunk in resp.body_iterator]

    await home_router.cancel_home_stream_bg_tasks()
    # With concurrency=1 and disconnect triggered after stop 1, remaining queued stops were cancelled
    assert len(called_stops) <= 2
    assert len(chunks) >= 2
    assert home_router.get_bundle_stream_stats()["active_streams"] == 0
    assert home_router.get_bundle_stream_stats()["aborted_5m"] == 1


def test_health_exposes_ntcapi_governor_and_bundle_stream_telemetry(client: TestClient):
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert "ntcapi_governor" in body
    assert "http_429_5m" in body["ntcapi_governor"]
    assert "http_403_5m" in body["ntcapi_governor"]
    assert "queue_timeouts_5m" in body["ntcapi_governor"]
    assert "bundle_stream" in body
    assert body["bundle_stream"]["max_active_streams"] == settings.bundle_max_active_streams
    assert "streams_5m" in body["bundle_stream"]
    assert "aborted_5m" in body["bundle_stream"]
    assert "busy_rejects_5m" in body["bundle_stream"]


def test_project_schedule_lite_handles_late_night_without_hiding_direction():
    late_night = datetime.datetime(
        2026, 12, 21, 23, 55, tzinfo=datetime.timezone(datetime.timedelta(hours=3))
    )
    schedule = [
        {"route_code": "15F", "direction": "D", "day_type": "H", "departure_time": "08:00"},
        {"route_code": "15F", "direction": "D", "day_type": "H", "departure_time": "23:30"},
        {"route_code": "15F", "direction": "G", "day_type": "H", "departure_time": "23:58"},
    ]
    projected = routes_router.project_schedule_lite(schedule, now_tr=late_night, per_direction=4)
    dirs = {r["direction"] for r in projected}
    assert dirs == {"D", "G"}
    # D keeps last departure of day so UI shows "--"; G keeps upcoming 23:58
    d_rows = [r for r in projected if r["direction"] == "D"]
    g_rows = [r for r in projected if r["direction"] == "G"]
    assert d_rows[0]["departure_time"] == "23:30"
    assert g_rows[0]["departure_time"] == "23:58"
    assert cache.cache_is_warm("nonexistent:key") is False


@pytest.mark.asyncio
async def test_stream_releases_active_slot_when_cancelled_before_body_iteration():
    """_TrackedBundleStreamResponse must never leak _active_streams if ASGI cancels pre-iteration."""

    class FakeRequest:
        async def is_disconnected(self) -> bool:
            return True

    payload = home_router.HomeBundleRequest(stop_codes=["301341"], include_global_notices=False)
    resp = await home_router.stream_home_bundle.__wrapped__(FakeRequest(), payload)  # type: ignore[arg-type,attr-defined]
    assert home_router.get_bundle_stream_stats()["active_streams"] == 1
    # Simulate ASGI response teardown without iterating generator
    resp._on_release()
    assert home_router.get_bundle_stream_stats()["active_streams"] == 0
    # Close uniterated async generator cleanly
    await resp.body_iterator.aclose()


def test_stream_meta_nearby_timeout_degrades_gracefully_and_warms_stop_detail(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """Slow nearby lookup must not hang meta past deadline, and warm catalog populates stops:detail."""
    monkeypatch.setattr(settings, "bundle_stream_deadline_seconds", 0.3)

    async def hanging_nearby(*args, **kwargs):
        await asyncio.sleep(5.0)
        return []

    detail_upstream_mock = AsyncMock(return_value=None)

    with (
        patch("app.routers.stops.fetch_nearby_stops_data", side_effect=hanging_nearby),
        patch(
            "app.routers.home.get_stop_info_by_code",
            return_value={
                "stop_name": "KAVACIK",
                "latitude": 41.09,
                "longitude": 29.08,
                "direction": "KOZYATAĞI",
                "district": "Beykoz",
            },
        ),
        patch("app.routers.stops.fetch_stop_arrivals_data", AsyncMock(return_value=[])),
        patch("app.routers.stops.IettClient.get_stop_detail", detail_upstream_mock),
        patch("app.routers.home.cache_get_stale_ok", new=AsyncMock(return_value=[])),
    ):
        resp = client.post(
            "/v1/home/bundle/stream",
            json={
                "stop_codes": ["301341"],
                "lat": 41.09,
                "lon": 29.08,
                "include_global_notices": False,
            },
        )
        assert resp.status_code == 200
        frames = _parse_ndjson(resp.text)
        assert frames[0]["type"] == "meta"
        assert frames[0]["nearby"] == []
        assert frames[-1]["type"] == "done"

        # Follow-up StopPage detail hits warm RAM cache (0 upstream get_stop_detail calls)
        detail_resp = client.get("/v1/stops/301341")
        assert detail_resp.status_code == 200
        assert detail_resp.json()["name"] == "KAVACIK"
        detail_upstream_mock.assert_not_called()


def test_stream_reports_cached_true_for_warm_routes_using_routes_meta_key(client: TestClient):
    """Warm route schedule + routes:meta:{hat} must mark streamed route frame cached=True."""
    import asyncio

    asyncio.run(cache.cache_set("routes:schedule:15F", [], 3600))
    asyncio.run(cache.cache_set("routes:meta:15F", [], 21600))

    with (
        patch("app.routers.routes.get_route_metadata", new=AsyncMock(return_value=[])),
        patch("app.routers.routes.fetch_route_schedule_data", new=AsyncMock(return_value=[])),
        patch("app.routers.home.cache_get_stale_ok", new=AsyncMock(return_value=[])),
    ):
        resp = client.post(
            "/v1/home/bundle/stream",
            json={"stop_codes": [], "route_codes": ["15F"], "include_global_notices": False},
        )
    assert resp.status_code == 200
    frames = _parse_ndjson(resp.text)
    route_frame = next(f for f in frames if f["type"] == "route" and f["code"] == "15F")
    assert route_frame["cached"] is True
    assert frames[-1]["cached"] == 1
