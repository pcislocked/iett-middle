"""Regression tests for v0.5.2.3 performance optimizations (MID-1..MID-5)."""

from __future__ import annotations

import asyncio
import math
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from slowapi import Limiter
from starlette.middleware.base import BaseHTTPMiddleware

from app import deps
from app.config import Settings, settings
from app.main import _SafeSlowAPIASGIMiddleware, app
from app.models.bus import BusPosition
from app.models.stop import NearbyStop
from app.services import cache, ntcapi_client


def _brute_force_nearby(
    stops: list[dict[str, Any]], lat: float, lon: float, radius_m: float
) -> list[dict[str, Any]]:
    phi1 = math.radians(lat)
    cos_phi1 = math.cos(phi1)
    out: list[dict[str, Any]] = []
    for s in stops:
        phi2 = math.radians(s["latitude"])
        dphi = phi2 - phi1
        dlam = math.radians(s["longitude"] - lon)
        a = math.sin(dphi / 2) ** 2 + cos_phi1 * math.cos(phi2) * math.sin(dlam / 2) ** 2
        d = 6_371_000.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1 - min(1.0, a))))
        if d <= radius_m:
            out.append({**s, "distance_m": round(d, 1)})
    out.sort(key=lambda x: x["distance_m"])
    return out


class TestMid1PureAsgiMiddleware:
    def test_app_has_zero_base_http_middleware(self) -> None:
        for mw in app.user_middleware:
            assert not (isinstance(mw.cls, type) and issubclass(mw.cls, BaseHTTPMiddleware)), (
                f"Found BaseHTTPMiddleware in stack: {mw.cls!r}"
            )

    def test_safe_slowapi_asgi_middleware_streams_multi_chunk_default_limit_route(self) -> None:
        sub_app = FastAPI()
        sub_limiter = Limiter(
            key_func=lambda request: "127.0.0.1",  # noqa: ARG005
            default_limits=["100/minute"],
            headers_enabled=True,
        )
        sub_app.state.limiter = sub_limiter
        sub_app.add_middleware(_SafeSlowAPIASGIMiddleware)  # pyright: ignore[reportArgumentType]

        @sub_app.get("/multi-chunk")
        async def _multi_chunk() -> StreamingResponse:
            async def _gen():
                yield b"chunk-1\n"
                yield b"chunk-2\n"
                yield b"chunk-3\n"

            return StreamingResponse(_gen(), media_type="text/plain")

        with TestClient(sub_app) as client:
            resp = client.get("/multi-chunk")
        assert resp.status_code == 200
        assert resp.text == "chunk-1\nchunk-2\nchunk-3\n"
        assert "x-ratelimit-limit" in {k.lower() for k in resp.headers}

    def test_security_headers_and_stream_response_intact(self, client: TestClient) -> None:
        with (
            patch("app.routers.home.get_stop_info_by_code", return_value={"stop_name": "TEST"}),
            patch("app.routers.stops.fetch_stop_arrivals_data", new=AsyncMock(return_value=[])),
            patch("app.routers.home.cache_get_stale_ok", new=AsyncMock(return_value=[])),
        ):
            resp = client.post(
                "/v1/home/bundle/stream",
                json={"stop_codes": ["301341"], "include_global_notices": False},
            )
        assert resp.status_code == 200
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("x-iett-stream") == "ndjson-v1"
        assert '"type":"meta"' in resp.text
        assert '"type":"done"' in resp.text


class TestMid2SpatialGridNearby:
    def test_spatial_grid_matches_brute_force_haversine_exactly(self) -> None:
        deps.clear_stop_store()
        try:
            # Build a dense 400-stop synthetic grid across Istanbul including cell boundaries
            synthetic: list[NearbyStop] = []
            idx = 0
            for i in range(20):
                for j in range(20):
                    idx += 1
                    synthetic.append(
                        NearbyStop(
                            stop_code=f"{100000 + idx}",
                            stop_name=f"STOP_{idx}",
                            latitude=40.95 + i * 0.0097,
                            longitude=28.90 + j * 0.0103,
                            district="KADIKOY",
                            direction="MERKEZ",
                            distance_m=0.0,
                        )
                    )
            deps.update_stop_index(synthetic)

            # Also add one stop incrementally via record_stops_batch (persist=False)
            deps.record_stops_batch(
                [
                    {
                        "stop_code": "999001",
                        "stop_name": "INCREMENTAL_BOUNDARY",
                        "latitude": 41.040001,
                        "longitude": 29.000001,
                        "district": "BESIKTAS",
                    }
                ],
                persist=False,
            )

            queries = [
                (41.00, 29.00),
                (41.04, 29.00),
                (40.95, 28.90),
                (41.12, 29.08),
                (41.055, 29.015),
            ]
            for lat, lon in queries:
                for radius in (0.0, 50.0, 500.0, 1200.0, 5000.0, 30000.0):
                    actual = deps.get_nearby_stops(lat, lon, radius)
                    expected = _brute_force_nearby(deps._stop_index, lat, lon, radius)
                    assert [(s["stop_code"], s["distance_m"]) for s in actual] == [
                        (s["stop_code"], s["distance_m"]) for s in expected
                    ]

            assert deps.get_nearby_stops(41.0, 29.0, -10.0) == []
            assert deps.get_nearby_stops(float("nan"), 29.0, 500.0) == []
            assert deps.get_nearby_stops(41.0, 29.0, float("nan")) == []
            all_inf = deps.get_nearby_stops(41.0, 29.0, float("inf"))
            assert len(all_inf) == len(deps._stop_index)
            all_extreme = deps.get_nearby_stops(41.0, 29.0, 1e308)
            assert len(all_extreme) == len(deps._stop_index)

            # Deferred coordinate backfill on a previously coordinate-less stop enters _stop_grid
            deps.record_stops_batch(
                [{"stop_code": "999002", "stop_name": "DEFERRED_COORDS"}],
                persist=False,
            )
            deps.record_stops_batch(
                [
                    {
                        "stop_code": "999002",
                        "stop_name": "DEFERRED_COORDS",
                        "latitude": 41.0401,
                        "longitude": 29.0001,
                    }
                ],
                persist=False,
            )
            backfilled = deps.get_nearby_stops(41.0401, 29.0001, 50.0)
            assert any(s["stop_code"] == "999002" for s in backfilled)
        finally:
            deps.clear_stop_store()


class TestMid3NtcapiGcraBurst:
    @pytest.mark.asyncio
    async def test_pwa_burst_dispatches_without_serial_wait_then_paces(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ntcapi_client.reset_rate_governor()
        monkeypatch.setattr(settings, "ntcapi_min_interval", 0.08)
        monkeypatch.setattr(settings, "ntcapi_burst_size", 6)
        monkeypatch.setattr(settings, "ntcapi_max_per_window", 50)
        monkeypatch.setattr(settings, "ntcapi_max_queue_wait", 2.0)

        t0 = time.monotonic()

        async def _enter_once() -> float:
            async with ntcapi_client._acquire_ntcapi_slot():
                return time.monotonic() - t0

        # First 6 calls should burst immediately (well below 6 * 80ms = 480ms serial time)
        burst_times = await asyncio.gather(*(_enter_once() for _ in range(6)))
        assert max(burst_times) < 0.10

        # 7th call must pace by ~80 ms
        seventh = await _enter_once()
        assert seventh >= 0.065
        assert ntcapi_client.get_governor_status()["burst_size"] == 6

    @pytest.mark.asyncio
    async def test_interleaved_external_call_preserves_pwa_burst_credits_and_paces(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ntcapi_client.reset_rate_governor()
        monkeypatch.setattr(settings, "ntcapi_min_interval", 0.08)
        monkeypatch.setattr(settings, "ntcapi_burst_size", 6)
        monkeypatch.setattr(settings, "ntcapi_max_per_window", 50)
        assert Settings.model_fields["external_ntcapi_max_per_window"].default == 30
        monkeypatch.setattr(settings, "external_ntcapi_max_per_window", 30)
        monkeypatch.setattr(settings, "ntcapi_max_queue_wait", 2.0)

        # 2 PWA burst calls leave 4 PWA credits remaining
        async with ntcapi_client._acquire_ntcapi_slot():
            pass
        async with ntcapi_client._acquire_ntcapi_slot():
            pass

        # Interleaved external call must pace >= ~80 ms after the live PWA burst
        t_ext0 = time.monotonic()
        tok = ntcapi_client.request_surface.set("external")
        try:
            async with ntcapi_client._acquire_ntcapi_slot():
                ext_wait = time.monotonic() - t_ext0
        finally:
            ntcapi_client.request_surface.reset(tok)
        assert ext_wait >= 0.065

        # Remaining PWA credits must NOT have been wiped out by the external call
        t_pwa0 = time.monotonic()

        async def _pwa_once() -> float:
            async with ntcapi_client._acquire_ntcapi_slot():
                return time.monotonic() - t_pwa0

        pwa_times = await asyncio.gather(*(_pwa_once() for _ in range(3)))
        assert max(pwa_times) < 0.060

    @pytest.mark.asyncio
    async def test_external_surface_gets_zero_burst(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ntcapi_client.reset_rate_governor()
        monkeypatch.setattr(settings, "ntcapi_min_interval", 0.08)
        monkeypatch.setattr(settings, "ntcapi_burst_size", 8)
        assert Settings.model_fields["external_ntcapi_max_per_window"].default == 30
        monkeypatch.setattr(settings, "external_ntcapi_max_per_window", 30)
        monkeypatch.setattr(settings, "ntcapi_max_queue_wait", 2.0)

        tok = ntcapi_client.request_surface.set("external")
        try:
            t0 = time.monotonic()
            async with ntcapi_client._acquire_ntcapi_slot():
                pass
            async with ntcapi_client._acquire_ntcapi_slot():
                elapsed = time.monotonic() - t0
            assert elapsed >= 0.065
        finally:
            ntcapi_client.request_surface.reset(tok)


class TestMid4UpdateFleetAsync:
    @pytest.mark.asyncio
    async def test_update_fleet_async_preserves_indexes_and_trails(self) -> None:
        clean_ref = deps._clean_fleet
        plate_ref = deps._plate_fleet
        buses = [
            BusPosition(
                kapino=f"A-{i:03d}",
                plate=f"34 HO {1000 + i}",
                latitude=41.0 + i * 0.0001,
                longitude=29.0 + i * 0.0001,
                route_code="500T",
                last_seen="2026-12-21 12:00:00",
            )
            for i in range(120)
        ]

        with patch("app.services.vehicle_cache.upsert_vehicles_batch", MagicMock()):
            await deps.update_fleet_async(buses, is_full_snapshot=True)
            assert len(deps._fleet) == 120
            assert deps._clean_fleet is clean_ref
            assert deps._plate_fleet is plate_ref
            assert "A000" in deps._clean_fleet
            assert "34HO1000" in deps._plate_fleet

            # Move bus A-000 and re-run to verify trail creation
            moved = [
                BusPosition(
                    kapino="A-000",
                    plate="34 HO 1000",
                    latitude=41.05,
                    longitude=29.05,
                    route_code="500T",
                    last_seen="2026-12-21 12:00:30",
                ),
                *buses[1:],
            ]
            await deps.update_fleet_async(moved, is_full_snapshot=True)
            assert len(deps._trail["A-000"]) >= 1

    @pytest.mark.asyncio
    async def test_stale_partial_fleet_update_with_different_plate_keeps_plate_index(self) -> None:
        fresh = BusPosition(
            kapino="B-777",
            plate="34 HO 1000",
            latitude=41.05,
            longitude=29.05,
            route_code="500T",
            last_seen="2026-12-21 12:05:00",
            has_usb=None,
        )
        stale_partial = BusPosition(
            kapino="B-777",
            plate="34 OLD 99",
            latitude=41.01,
            longitude=29.01,
            route_code="500T",
            last_seen="2026-12-21 12:00:00",
            has_usb=True,
        )
        upsert_mock = MagicMock()
        with patch("app.services.vehicle_cache.upsert_vehicles_batch", upsert_mock):
            deps.update_fleet([fresh], is_full_snapshot=True)
            upsert_mock.reset_mock()
            deps.update_fleet([stale_partial], is_full_snapshot=False)
            assert deps._fleet["B-777"]["plate"] == "34 HO 1000"
            assert deps._fleet["B-777"]["has_usb"] is True
            assert "34HO1000" in deps._plate_fleet
            assert "34OLD99" not in deps._plate_fleet
            upsert_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_fleet_async_respects_monkeypatched_update_fleet(self) -> None:
        bus = BusPosition(kapino="C-001", latitude=41.0, longitude=29.0, last_seen="now")
        with patch("app.deps.update_fleet") as mock_sync:
            await deps.update_fleet_async([bus], is_full_snapshot=True)
        mock_sync.assert_called_once_with([bus])


class TestMid5CacheEvictionPriority:
    @pytest.mark.asyncio
    async def test_eviction_prefers_ephemeral_keys_over_catalogue_keys(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await cache.cache_clear()
        monkeypatch.setattr(cache, "MAX_CACHE_SIZE", 10)

        # Insert 5 long-TTL catalogue keys first, then 5 short-lived arrivals keys
        for i in range(5):
            await cache.cache_set(f"stops:detail:{i}", {"name": f"D{i}"}, ttl=86400)
        for i in range(5):
            await cache.cache_set(f"stops:arrivals:{i}", [{"r": i}], ttl=30)

        # Trigger eviction with one more insert
        await cache.cache_set("routes:meta:500T", [{"v": 1}], ttl=21600)

        # All 5 long-TTL stops:detail keys must survive while an ephemeral arrivals key was evicted
        for i in range(5):
            assert await cache.cache_get(f"stops:detail:{i}") is not None
        assert await cache.cache_get("routes:meta:500T") is not None
        remaining_arrivals = [k for k in cache._store if k.startswith("stops:arrivals:")]
        assert len(remaining_arrivals) == 4
