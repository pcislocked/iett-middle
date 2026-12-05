"""Tests for BUG-01a: stop arrivals cache TTL, ?force=true cooldown, and follower headers."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

import app.routers.stops as stops_router
import app.services.cache as cache_mod
from app.main import app


@pytest.fixture(autouse=True)
def _clean_cache_and_cooldown():
    cache_mod._store.clear()
    cache_mod._inflight.clear()
    cache_mod._hits.clear()
    cache_mod._misses.clear()
    stops_router._reset_arrivals_force_cooldown()
    with patch("app.routers.stops.get_session", return_value=MagicMock()):
        yield
    cache_mod._store.clear()
    cache_mod._inflight.clear()
    stops_router._reset_arrivals_force_cooldown()


def _raw_item(eta: int = 5) -> dict:
    return {
        "hatkodu": "14M",
        "hatadi": "KAVACIK - KADIKÖY",
        "dakika": str(eta),
        "saat": f"{eta} dk",
        "kapino": "C-1737",
        "plaka": "34 HO 3695",
        "enlem": "41.01",
        "boylam": "29.05",
        "son_konum_zamani": "12:00:00",
    }


@pytest.mark.asyncio
async def test_normal_refresh_serves_cached_without_upstream_refetch():
    call_count = 0

    async def fake_arrivals(dcode: str, session):
        nonlocal call_count
        call_count += 1
        return [_raw_item(5)]

    with patch("app.routers.stops.ntcapi_client.get_stop_arrivals", side_effect=fake_arrivals):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r1 = await client.get("/v1/stops/218882/arrivals")
            assert r1.status_code == 200
            ts1 = r1.headers.get("X-IETT-Updated-At")
            assert ts1 is not None

            await asyncio.sleep(0.05)

            # Normal refresh (no force param) must hit cache and preserve X-IETT-Updated-At
            r2 = await client.get("/v1/stops/218882/arrivals")
            assert r2.status_code == 200
            assert r2.headers.get("X-IETT-Updated-At") == ts1
            assert call_count == 1


@pytest.mark.asyncio
async def test_force_true_bypasses_cache_and_respects_cooldown():
    call_count = 0

    async def fake_arrivals(dcode: str, session):
        nonlocal call_count
        call_count += 1
        return [_raw_item(5 + call_count)]

    with patch("app.routers.stops.ntcapi_client.get_stop_arrivals", side_effect=fake_arrivals):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r1 = await client.get("/v1/stops/218882/arrivals")
            assert r1.status_code == 200
            ts1 = r1.headers.get("X-IETT-Updated-At")
            assert call_count == 1

            await asyncio.sleep(0.05)

            # First force=true bypasses fresh cache and updates X-IETT-Updated-At
            r2 = await client.get("/v1/stops/218882/arrivals?force=true")
            assert r2.status_code == 200
            ts2 = r2.headers.get("X-IETT-Updated-At")
            assert call_count == 2
            assert ts2 is not None and ts2 != ts1

            # Immediate second force=true inside cooldown serves cache without hitting upstream
            r3 = await client.get("/v1/stops/218882/arrivals?force=true")
            assert r3.status_code == 200
            assert r3.headers.get("X-IETT-Updated-At") == ts2
            assert call_count == 2

            # After cooldown expires, force=true fetches fresh again
            stops_router._arrivals_force_last["stops:arrivals:218882"] = (
                time.monotonic() - 100
            )
            await asyncio.sleep(0.05)
            r4 = await client.get("/v1/stops/218882/arrivals?force=true")
            assert r4.status_code == 200
            assert call_count == 3
            assert r4.headers.get("X-IETT-Updated-At") != ts2


@pytest.mark.asyncio
async def test_force_refresh_falls_back_to_cached_value_on_upstream_error():
    from app.services.iett_client import IettApiError
    from app.services.ntcapi_client import NtcApiError

    with patch(
        "app.routers.stops.ntcapi_client.get_stop_arrivals",
        new=AsyncMock(return_value=[_raw_item(7)]),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r1 = await client.get("/v1/stops/218882/arrivals")
            assert r1.status_code == 200
            ts1 = r1.headers.get("X-IETT-Updated-At")

    with (
        patch(
            "app.routers.stops.ntcapi_client.get_stop_arrivals",
            new=AsyncMock(side_effect=NtcApiError("down")),
        ),
        patch(
            "app.routers.stops.IettClient.get_stop_arrivals",
            new=AsyncMock(side_effect=IettApiError("down")),
        ),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r2 = await client.get("/v1/stops/218882/arrivals?force=true")
            assert r2.status_code == 200
            assert r2.headers.get("X-IETT-Updated-At") == ts1
            assert len(r2.json()) == 1


@pytest.mark.asyncio
async def test_coalesced_follower_request_receives_updated_at_header():
    gate = asyncio.Event()

    async def slow_arrivals(dcode: str, session):
        await gate.wait()
        return [_raw_item(4)]

    with patch("app.routers.stops.ntcapi_client.get_stop_arrivals", side_effect=slow_arrivals):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            t1 = asyncio.create_task(client.get("/v1/stops/218882/arrivals"))
            await asyncio.sleep(0.02)
            t2 = asyncio.create_task(client.get("/v1/stops/218882/arrivals"))
            await asyncio.sleep(0.02)
            gate.set()
            r1, r2 = await asyncio.gather(t1, t2)
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert r1.headers.get("X-IETT-Updated-At") is not None
            assert r2.headers.get("X-IETT-Updated-At") == r1.headers.get("X-IETT-Updated-At")
