"""Tests for BUG-01a: stop arrivals cache TTL, ?force=true cooldown, and follower headers."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

import app.routers.stops as stops_router
import app.services.cache as cache_mod
from app.config import settings
from app.main import app
from app.services.cache import SkipCache, cache_force_refresh, cache_get_or_fetch, cache_hit_time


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


def test_arrivals_cache_config_defaults():
    assert settings.cache_ttl_arrivals == 30
    assert settings.arrivals_force_refresh_cooldown == 10


@pytest.mark.asyncio
async def test_arrivals_uses_30s_ttl_without_jitter():
    with (
        patch(
            "app.routers.stops.ntcapi_client.get_stop_arrivals",
            new=AsyncMock(return_value=[_raw_item(5)]),
        ),
        patch(
            "app.routers.stops.cache_get_or_fetch",
            wraps=cache_get_or_fetch,
        ) as spy_cache,
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/v1/stops/218882/arrivals")
            assert resp.status_code == 200
            spy_cache.assert_awaited_once()
            assert spy_cache.await_args is not None
            args, kwargs = spy_cache.await_args
            assert args[1] == 30
            assert kwargs.get("jitter") is False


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

            r2 = await client.get("/v1/stops/218882/arrivals")
            assert r2.status_code == 200
            assert r2.headers.get("X-IETT-Updated-At") == ts1
            assert call_count == 1


@pytest.mark.asyncio
async def test_force_true_bypasses_cache_and_respects_cooldown():
    call_count = 0
    wall_clock = [1_700_000_000.0]

    async def fake_arrivals(dcode: str, session):
        nonlocal call_count
        call_count += 1
        return [_raw_item(5 + call_count)]

    with (
        patch("app.routers.stops.ntcapi_client.get_stop_arrivals", side_effect=fake_arrivals),
        patch("app.services.cache.time.time", side_effect=lambda: wall_clock[0]),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r1 = await client.get("/v1/stops/218882/arrivals")
            assert r1.status_code == 200
            ts1 = r1.headers.get("X-IETT-Updated-At")
            assert call_count == 1

            wall_clock[0] += 5.0
            r2 = await client.get("/v1/stops/218882/arrivals?force=true")
            assert r2.status_code == 200
            ts2 = r2.headers.get("X-IETT-Updated-At")
            assert call_count == 2
            assert ts2 is not None and ts2 != ts1

            # Immediate second force=true inside cooldown serves cache without hitting upstream
            wall_clock[0] += 2.0
            r3 = await client.get("/v1/stops/218882/arrivals?force=true")
            assert r3.status_code == 200
            assert r3.headers.get("X-IETT-Updated-At") == ts2
            assert call_count == 2

            # After cooldown expires, force=true fetches fresh again
            stops_router._arrivals_force_last["218882"] = time.monotonic() - 100
            wall_clock[0] += 15.0
            r4 = await client.get("/v1/stops/218882/arrivals?force=true")
            assert r4.status_code == 200
            assert call_count == 3
            assert r4.headers.get("X-IETT-Updated-At") != ts2


@pytest.mark.asyncio
async def test_force_refresh_cooldown_is_per_stop_not_bypassed_by_via():
    call_count = 0

    async def fake_arrivals(dcode: str, session):
        nonlocal call_count
        call_count += 1
        return [_raw_item(4)]

    with (
        patch("app.routers.stops.ntcapi_client.get_stop_arrivals", side_effect=fake_arrivals),
        patch("app.routers.stops.get_routes_at_stop", new=AsyncMock(return_value=["14M"])),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Prime both unfiltered and via-filtered cache entries
            assert (await client.get("/v1/stops/218882/arrivals")).status_code == 200
            assert (await client.get("/v1/stops/218882/arrivals?via=100001")).status_code == 200
            assert call_count == 2

            # Force-refresh stop 218882
            assert (await client.get("/v1/stops/218882/arrivals?force=true")).status_code == 200
            assert call_count == 3

            # Rotating ?via=100001 on the same stop MUST NOT bypass cooldown
            assert (
                await client.get("/v1/stops/218882/arrivals?via=100001&force=true")
            ).status_code == 200
            assert call_count == 3

            # Different stop 999999 is unaffected by 218882's cooldown
            assert (await client.get("/v1/stops/999999/arrivals?force=true")).status_code == 200
            assert call_count == 4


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
async def test_force_refresh_cold_cache_upstream_failure_returns_502():
    from app.services.iett_client import IettApiError
    from app.services.ntcapi_client import NtcApiError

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
            r = await client.get("/v1/stops/218882/arrivals?force=true")
            assert r.status_code == 502


@pytest.mark.asyncio
async def test_coalesced_follower_request_receives_updated_at_header():
    entered = asyncio.Event()
    gate = asyncio.Event()

    async def slow_arrivals(dcode: str, session):
        entered.set()
        await gate.wait()
        return [_raw_item(4)]

    with patch("app.routers.stops.ntcapi_client.get_stop_arrivals", side_effect=slow_arrivals):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            t1 = asyncio.create_task(client.get("/v1/stops/218882/arrivals"))
            await entered.wait()
            t2 = asyncio.create_task(client.get("/v1/stops/218882/arrivals"))
            await asyncio.sleep(0.01)
            gate.set()
            r1, r2 = await asyncio.gather(t1, t2)
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert r1.headers.get("X-IETT-Updated-At") is not None
            assert r2.headers.get("X-IETT-Updated-At") == r1.headers.get("X-IETT-Updated-At")


@pytest.mark.asyncio
async def test_follower_preserves_stale_timestamp_when_entry_swept_during_fallback():
    key = "stops:arrivals:218882"
    old_ts = 1_700_000_000.0
    cache_mod._store[key] = ([{"ok": True}], time.monotonic() - 10, time.monotonic() - 5, old_ts)

    entered = asyncio.Event()
    gate = asyncio.Event()

    async def failing_fetcher():
        entered.set()
        await gate.wait()
        # Simulate sweep_forever removing expired entry mid-flight
        cache_mod._store.pop(key, None)
        raise RuntimeError("upstream down")

    async def run_caller() -> tuple[object, float | None]:
        container: dict = {}
        tok = cache_hit_time.set(container)
        try:
            val = await cache_force_refresh(key, 30, failing_fetcher)
            return val, container.get("hit_time")
        finally:
            cache_hit_time.reset(tok)

    t1 = asyncio.create_task(run_caller())
    await entered.wait()
    t2 = asyncio.create_task(run_caller())
    await asyncio.sleep(0.01)
    gate.set()
    (v1, ts1), (v2, ts2) = await asyncio.gather(t1, t2)
    assert v1 == [{"ok": True}]
    assert v2 == [{"ok": True}]
    assert ts1 == old_ts
    assert ts2 == old_ts


@pytest.mark.asyncio
async def test_follower_skip_cache_sets_no_timestamp():
    key = "stops:arrivals:218882"
    entered = asyncio.Event()
    gate = asyncio.Event()

    async def skip_fetcher():
        entered.set()
        await gate.wait()
        raise SkipCache(["ephemeral"])

    async def run_caller() -> tuple[object, float | None]:
        container: dict = {}
        tok = cache_hit_time.set(container)
        try:
            val = await cache_force_refresh(key, 30, skip_fetcher)
            return val, container.get("hit_time")
        finally:
            cache_hit_time.reset(tok)

    t1 = asyncio.create_task(run_caller())
    await entered.wait()
    t2 = asyncio.create_task(run_caller())
    await asyncio.sleep(0.01)
    gate.set()
    (v1, ts1), (v2, ts2) = await asyncio.gather(t1, t2)
    assert v1 == ["ephemeral"] and v2 == ["ephemeral"]
    assert ts1 is None and ts2 is None


@pytest.mark.asyncio
async def test_force_cooldown_eviction_preserves_recent_active_entries():
    now_mono = time.monotonic()
    # Fill map to capacity with fresh entries; newest must survive partial oldest eviction
    with patch.object(stops_router, "_MAX_FORCE_TRACKED", 10):
        for i in range(10):
            stops_router._arrivals_force_last[f"{100000 + i}"] = now_mono
        with patch(
            "app.routers.stops.ntcapi_client.get_stop_arrivals",
            new=AsyncMock(return_value=[_raw_item(5)]),
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                r = await client.get("/v1/stops/218882/arrivals?force=true")
                assert r.status_code == 200
        # Recent entries (like 100009) must remain tracked; only oldest slice evicted
        assert "100009" in stops_router._arrivals_force_last
        assert "218882" in stops_router._arrivals_force_last
        assert len(stops_router._arrivals_force_last) <= 10
