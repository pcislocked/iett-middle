"""Tests for v0.5.0.1 / v0.5.0.2 internal API lockdown, Better Stack allowlist, direct-only NTCAPI governor, and rate-limit hardening."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import time
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from fastapi.testclient import TestClient

from app import deps
from app.config import settings
from app.main import app
from app.models.stop import NearbyStop
from app.services import betterstack_ips, cache, iett_scraper, ntcapi_client
from app.services.iett_client import IettApiError
from app.services.soap_router import SoapRouteManager


class TestInternalApiLockdown:
    def test_v1_rejects_missing_header_navigate_cross_site_omitted_sec_fetch_and_bad_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "require_pwa_client_header", True)
        monkeypatch.setattr(settings, "require_same_origin_browser_signal", True)
        monkeypatch.setattr(settings, "internal_api_token", "secret-proxy-token")
        client = TestClient(app)

        # Missing both headers -> 403
        assert client.get("/v1/time").status_code == 403

        # Wrong internal token -> 403
        assert (
            client.get(
                "/v1/time",
                headers={
                    "X-IETT-Client": "iett-pwa",
                    "X-IETT-Internal-Token": "wrong",
                    "Sec-Fetch-Site": "same-origin",
                },
            ).status_code
            == 403
        )

        # Valid token, missing PWA header -> 403
        assert (
            client.get(
                "/v1/time",
                headers={
                    "X-IETT-Internal-Token": "secret-proxy-token",
                    "Sec-Fetch-Site": "same-origin",
                },
            ).status_code
            == 403
        )

        # Headerless script spoofing X-IETT-Client without Sec-Fetch-Site or same-origin Referer -> 403
        assert (
            client.get(
                "/v1/time",
                headers={
                    "X-IETT-Client": "iett-pwa",
                    "X-IETT-Internal-Token": "secret-proxy-token",
                },
            ).status_code
            == 403
        )

        # External Referer without Sec-Fetch-Site -> 403
        assert (
            client.get(
                "/v1/time",
                headers={
                    "X-IETT-Client": "iett-pwa",
                    "X-IETT-Internal-Token": "secret-proxy-token",
                    "Referer": "https://sezertrk.github.io/",
                },
            ).status_code
            == 403
        )

        # Direct browser navigation -> 403
        assert (
            client.get(
                "/v1/time",
                headers={
                    "X-IETT-Client": "iett-pwa",
                    "X-IETT-Internal-Token": "secret-proxy-token",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Site": "same-origin",
                },
            ).status_code
            == 403
        )

        # Cross-site browser fetch -> 403
        assert (
            client.get(
                "/v1/time",
                headers={
                    "X-IETT-Client": "iett-pwa",
                    "X-IETT-Internal-Token": "secret-proxy-token",
                    "Sec-Fetch-Site": "cross-site",
                },
            ).status_code
            == 403
        )

        # Valid same-origin PWA client request -> 200
        ok = client.get(
            "/v1/time",
            headers={
                "X-IETT-Client": "iett-pwa",
                "X-IETT-Internal-Token": "secret-proxy-token",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "cors",
            },
        )
        assert ok.status_code == 200
        assert ok.json()["status"] == "ok"

        # Older Safari fallback (no Sec-Fetch-Site, valid same-origin Referer) -> 200
        ok_safari = client.get(
            "/v1/time",
            headers={
                "X-IETT-Client": "iett-pwa",
                "X-IETT-Internal-Token": "secret-proxy-token",
                "Referer": "https://iett.pcislocked.net/stops/10001",
            },
        )
        assert ok_safari.status_code == 200
        assert ok_safari.json()["status"] == "ok"

    def test_cors_does_not_allow_external_scraper_origins_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "require_pwa_client_header", True)
        client = TestClient(app)

        resp = client.options(
            "/v1/time",
            headers={
                "Origin": "https://sezertrk.github.io",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert "access-control-allow-origin" not in {k.lower() for k in resp.headers}

    def test_docs_hidden_in_production_unless_enabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "environment", "production")
        monkeypatch.setattr(settings, "enable_docs", False)
        client = TestClient(app)

        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 404


class TestBetterStackHealthAllowlist:
    @pytest.mark.asyncio
    async def test_refresh_betterstack_ips_parses_clusters_and_retains_on_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        betterstack_ips.reset_allowlist_for_tests(frozenset())

        class _FakeResp:
            def __init__(self, status: int, body: bytes) -> None:
                self.status = status
                self._buf = [body]
                self.headers: dict[str, str] = {}

            @property
            def content(self) -> Any:
                return self

            async def read(self, _n: int = -1) -> bytes:
                return self._buf.pop(0) if self._buf else b""

            def get_encoding(self) -> str:
                return "utf-8"

            async def __aenter__(self) -> _FakeResp:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

        payload = json.dumps(
            {
                "eu": ["91.98.38.26", "2a01:4f8:c013:3a76::1"],
                "us": ["178.156.217.188", "not-an-ip"],
                "new_region": ["198.51.100.77"],
            }
        ).encode("utf-8")

        fake_session = MagicMock()
        fake_session.get = MagicMock(return_value=_FakeResp(200, payload))

        ok = await betterstack_ips.refresh_betterstack_ips(fake_session)
        assert ok is True
        assert betterstack_ips.is_betterstack_ip("91.98.38.26") is True
        assert betterstack_ips.is_betterstack_ip("2a01:04f8:c013:3a76:0000:0000:0000:0001") is True
        assert betterstack_ips.is_betterstack_ip("198.51.100.77") is True
        assert betterstack_ips.is_betterstack_ip("203.0.113.9") is False

        fake_session.get = MagicMock(return_value=_FakeResp(503, b"service unavailable"))
        ok_fail = await betterstack_ips.refresh_betterstack_ips(fake_session)
        assert ok_fail is False
        assert betterstack_ips.is_betterstack_ip("198.51.100.77") is True

        betterstack_ips.reset_allowlist_for_tests()

    def test_health_endpoints_allow_betterstack_and_internal_ips_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "health_restrict_ips", True)
        monkeypatch.setattr(settings, "health_allow_private_ips", True)
        monkeypatch.setattr(settings, "require_pwa_client_header", True)
        betterstack_ips.reset_allowlist_for_tests(
            frozenset(
                {
                    ipaddress.ip_address("91.98.38.26"),
                    ipaddress.ip_address("2a01:4f8:c013:3a76::1"),
                }
            )
        )
        client = TestClient(app)

        for path in ("/health", "/healthz", "/v1/health"):
            assert client.get(path, headers={"CF-Connecting-IP": "91.98.38.26"}).status_code == 200
            assert (
                client.get(path, headers={"CF-Connecting-IP": "2a01:4f8:c013:3a76::1"}).status_code
                == 200
            )
            assert client.get(path, headers={"CF-Connecting-IP": "127.0.0.1"}).status_code == 200
            assert client.get(path, headers={"CF-Connecting-IP": "172.31.0.36"}).status_code == 200
            assert client.get(path, headers={"CF-Connecting-IP": "100.96.2.1"}).status_code == 200
            assert (
                client.get(
                    path,
                    headers={
                        "CF-Connecting-IP": "2a05:d014:8ef:5902:137:f3db:7f5b:c290",
                        "X-IETT-Client": "iett-pwa",
                    },
                ).status_code
                == 403
            )

        betterstack_ips.reset_allowlist_for_tests()


class _FakeAsyncResp:
    def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._buf = [body]
        self._body = body
        self.headers: dict[str, str] = headers or {}
        self.request_info = MagicMock()
        self.history = ()

    @property
    def content(self) -> Any:
        return self

    async def read(self, _n: int = -1) -> bytes:
        return self._buf.pop(0) if self._buf else b""

    async def json(self, content_type: Any = None) -> Any:
        return json.loads(self._body.decode("utf-8"))

    def get_encoding(self) -> str:
        return "utf-8"

    async def __aenter__(self) -> _FakeAsyncResp:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


class TestNtcapiDirectOnlyAndGovernor:
    @pytest.mark.asyncio
    async def test_ntcapi_never_uses_soap_proxy_urls_and_sends_transparent_contact_ua(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "soap_proxy_urls", "http://10.147.20.49:8888")
        monkeypatch.setattr(settings, "ntcapi_user_agent", None)
        monkeypatch.setattr(settings, "contact_email", "admin@pcislocked.net")
        ntcapi_client._token = None
        ntcapi_client._token_expiry = 0.0

        seen: list[tuple[str, dict[str, str], Any]] = []

        def fake_post(
            url: str, *, json: Any = None, headers: Any = None, timeout: Any = None, **kw
        ):
            seen.append((url, dict(headers or {}), kw.get("proxy")))
            if "oauth2/v2/auth" in url:
                return _FakeAsyncResp(200, b'{"access_token":"tok-direct","expires_in":3600}')
            return _FakeAsyncResp(200, b'[{"hatkodu":"500T","dakika":"3"}]')

        fake_session = MagicMock()
        fake_session.post = MagicMock(side_effect=fake_post)

        result = await ntcapi_client.get_stop_arrivals("10001", fake_session)
        assert result == [{"hatkodu": "500T", "dakika": "3"}]
        assert len(seen) == 2
        for _, hdrs, proxy in seen:
            assert proxy is None
            assert hdrs["User-Agent"].startswith(f"iett-middle/{settings.app_version}")
            assert "PROXY_NOTICE.md" in hdrs["User-Agent"]
            assert "admin@pcislocked.net" in hdrs["User-Agent"]
            assert hdrs["From"] == "admin@pcislocked.net"

        # Custom NTCAPI_USER_AGENT override works
        monkeypatch.setattr(settings, "ntcapi_user_agent", "custom-ua/1.0")
        assert settings.ntcapi_effective_user_agent() == "custom-ua/1.0"

    @pytest.mark.asyncio
    async def test_iett_scraper_never_uses_soap_proxy_urls(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "soap_proxy_urls", "http://10.147.20.49:8888")
        seen_proxies: list[Any] = []
        seen_uas: list[str] = []

        def fake_post(
            url: str, *, headers: Any = None, data: Any = None, timeout: Any = None, **kw
        ):
            seen_proxies.append(kw.get("proxy"))
            seen_uas.append((headers or {}).get("User-Agent", ""))
            return _FakeAsyncResp(503, b"unavailable")

        fake_session = MagicMock()
        fake_session.post = MagicMock(side_effect=fake_post)

        notes = await iett_scraper._fetch_official_footnotes("500T", fake_session)
        assert notes == {}
        assert seen_proxies == [None]
        assert seen_uas[0].startswith(f"iett-middle/{settings.app_version}")

    @pytest.mark.asyncio
    async def test_ntcapi_sliding_window_budget_fails_fast(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "ntcapi_max_per_window", 2)
        monkeypatch.setattr(settings, "ntcapi_window_seconds", 60.0)
        monkeypatch.setattr(settings, "ntcapi_min_interval", 0.0)
        ntcapi_client._token = "tok-cached"
        ntcapi_client._token_expiry = time.monotonic() + 3600

        fake_session = MagicMock()
        fake_session.post = MagicMock(side_effect=lambda *a, **kw: _FakeAsyncResp(200, b"[]"))

        assert await ntcapi_client.get_stop_arrivals("10001", fake_session) == []
        assert await ntcapi_client.get_stop_arrivals("10002", fake_session) == []
        with pytest.raises(ntcapi_client.NtcApiError, match="budget exhausted"):
            await ntcapi_client.get_stop_arrivals("10003", fake_session)
        assert fake_session.post.call_count == 2

    @pytest.mark.asyncio
    async def test_ntcapi_circuit_breaker_on_403_429_and_consecutive_timeouts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "ntcapi_ban_cooldown_seconds", 90.0)
        monkeypatch.setattr(settings, "ntcapi_consecutive_timeout_threshold", 3)
        monkeypatch.setattr(settings, "ntcapi_min_interval", 0.0)
        ntcapi_client._token = "tok-cached"
        ntcapi_client._token_expiry = time.monotonic() + 3600

        # 1. HTTP 429 trips immediate cooldown
        fake_session = MagicMock()
        fake_session.post = MagicMock(
            return_value=_FakeAsyncResp(429, b"rate limited", headers={"Retry-After": "120"})
        )
        with pytest.raises(ntcapi_client.NtcApiError, match="blocked 429"):
            await ntcapi_client.get_stop_arrivals("10001", fake_session)
        with pytest.raises(ntcapi_client.NtcApiError, match="cooldown"):
            await ntcapi_client.get_stop_arrivals("10002", fake_session)
        assert fake_session.post.call_count == 1

        # 2. Consecutive connect/timeout failures (TCP blackhole) trip cooldown after threshold
        ntcapi_client.reset_rate_governor()
        timeout_session = MagicMock()
        timeout_session.post = MagicMock(side_effect=TimeoutError("SYN-SENT drop"))
        for _ in range(3):
            with pytest.raises(ntcapi_client.NtcApiError, match="request failed"):
                await ntcapi_client.get_stop_arrivals("10001", timeout_session)
        # 4th call fails fast in cooldown without touching session.post
        with pytest.raises(ntcapi_client.NtcApiError, match="cooldown"):
            await ntcapi_client.get_stop_arrivals("10001", timeout_session)
        assert timeout_session.post.call_count == 3

    @pytest.mark.asyncio
    async def test_ntcapi_queue_wait_cap_fails_fast_without_reserving(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "ntcapi_min_interval", 2.0)
        monkeypatch.setattr(settings, "ntcapi_max_queue_wait", 1.0)
        monkeypatch.setattr(settings, "ntcapi_max_per_window", 50)
        ntcapi_client._gov_last_call = time.monotonic() + 5.0

        with pytest.raises(ntcapi_client.NtcApiError, match="queue congested"):
            async with ntcapi_client._acquire_ntcapi_slot():
                pass
        assert len(ntcapi_client._gov_history) == 0


class TestRateLimitHardeningAndBounds:
    def test_slowapi_endpoint_key_style_blocks_multi_route_bypass(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert deps.limiter._key_style == "endpoint"
        monkeypatch.setattr(settings, "route_buses_distinct_limit", 100)
        client = TestClient(app)

        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                AsyncMock(return_value=[]),
            ),
            patch(
                "app.routers.routes.IettClient.get_route_metadata",
                AsyncMock(return_value=[]),
            ),
            patch(
                "app.routers.routes.IettClient.get_route_buses",
                AsyncMock(return_value=[]),
            ),
            patch("app.deps.ensure_fleet_fresh", AsyncMock()),
            patch("app.deps.get_buses_by_route", return_value=[]),
        ):
            statuses = [
                client.get(
                    f"/v1/routes/R{i}/buses",
                    headers={"CF-Connecting-IP": "198.51.100.10"},
                ).status_code
                for i in range(22)
            ]
        # /v1/routes/{hat_kodu}/buses is 20/minute across ALL route codes combined
        assert statuses[:20] == [200] * 20
        assert 429 in statuses[20:]

    def test_distinct_route_cardinality_cap_blocks_enumeration_but_allows_same_route(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "route_buses_distinct_limit", 3)
        monkeypatch.setattr(settings, "route_buses_distinct_window_seconds", 300.0)
        client = TestClient(app)

        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                AsyncMock(return_value=[]),
            ),
            patch(
                "app.routers.routes.IettClient.get_route_metadata",
                AsyncMock(return_value=[]),
            ),
            patch(
                "app.routers.routes.IettClient.get_route_buses",
                AsyncMock(return_value=[]),
            ),
            patch("app.deps.ensure_fleet_fresh", AsyncMock()),
            patch("app.deps.get_buses_by_route", return_value=[]),
        ):
            # 3 distinct routes allowed
            for rc in ("500T", "14M", "34AS"):
                resp = client.get(
                    f"/v1/routes/{rc}/buses",
                    headers={"CF-Connecting-IP": "198.51.100.20"},
                )
                assert resp.status_code == 200
            # Re-polling an already-seen route is still allowed
            assert (
                client.get(
                    "/v1/routes/500T/buses",
                    headers={"CF-Connecting-IP": "198.51.100.20"},
                ).status_code
                == 200
            )
            # 4th distinct route from same IP -> 429 with Retry-After
            blocked = client.get(
                "/v1/routes/E10/buses",
                headers={"CF-Connecting-IP": "198.51.100.20"},
            )
            assert blocked.status_code == 429
            assert blocked.headers.get("retry-after") == "60"

    @pytest.mark.asyncio
    async def test_soap_router_caps_queue_wait_and_proxy_attempts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        router = SoapRouteManager()
        router._direct_healthy = False
        router._last_direct_failure = time.monotonic()

        # 1. Queue wait cap rejects without reserving slot
        monkeypatch.setattr(settings, "soap_proxy_urls", "http://10.147.20.49:8888")
        monkeypatch.setattr(settings, "soap_proxy_min_interval", 2.0)
        monkeypatch.setattr(settings, "soap_proxy_max_queue_wait", 1.0)
        ep = router.get_endpoint("http://10.147.20.49:8888")
        ep.last_call = time.monotonic() + 10.0

        with pytest.raises(IettApiError, match="congested"):
            await router._select_available_proxy(["http://10.147.20.49:8888"], set())
        assert len(ep.history) == 0

        # 2. Max attempts cap stops after 2 proxies even when 5 proxies are configured
        router2 = SoapRouteManager()
        router2._direct_healthy = False
        router2._last_direct_failure = time.monotonic()
        proxies = ",".join(f"http://10.147.20.{10 + i}:8888" for i in range(5))
        monkeypatch.setattr(settings, "soap_proxy_urls", proxies)
        monkeypatch.setattr(settings, "soap_proxy_min_interval", 0.0)
        monkeypatch.setattr(settings, "soap_proxy_max_attempts", 2)

        session = MagicMock(spec=aiohttp.ClientSession)
        session.post = MagicMock(
            side_effect=aiohttp.ClientConnectorError(
                connection_key=MagicMock(), os_error=OSError("refused")
            )
        )
        with pytest.raises(IettApiError):
            await router2.post(
                session, "https://api.ibb.gov.tr/test", b"", {}, aiohttp.ClientTimeout()
            )
        assert session.post.call_count == 2

    @pytest.mark.asyncio
    async def test_cache_bounds_background_swr_tasks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cache, "MAX_BG_REFRESH_TASKS", 2)
        gate = asyncio.Event()
        calls = 0

        async def slow_fetch() -> str:
            nonlocal calls
            calls += 1
            await gate.wait()
            return "fresh"

        # Seed 3 stale entries
        now = time.monotonic()
        for i in range(3):
            cache._store[f"swr:k{i}"] = (f"stale-{i}", now - 1.0, now + 60.0, time.time())

        # First two spawn background tasks; 3rd serves stale without spawning a 3rd task
        assert await cache.cache_get_or_fetch("swr:k0", 10, slow_fetch, stale_ttl=60) == "stale-0"
        assert await cache.cache_get_or_fetch("swr:k1", 10, slow_fetch, stale_ttl=60) == "stale-1"
        assert await cache.cache_get_or_fetch("swr:k2", 10, slow_fetch, stale_ttl=60) == "stale-2"
        assert len(cache._bg_tasks) == 2

        # Cancel BEFORE yielding so newly created tasks that never entered try/finally still clean _inflight
        await cache.cancel_background_tasks()
        assert cache._bg_tasks == set()
        assert cache._inflight == {}
        gate.set()

    @pytest.mark.asyncio
    async def test_ntcapi_cancel_does_not_burn_quota_and_body_timeout_trips_breaker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Cancellation during spacing sleep must NOT burn _gov_history quota
        monkeypatch.setattr(settings, "ntcapi_min_interval", 0.5)
        monkeypatch.setattr(settings, "ntcapi_max_queue_wait", 2.0)
        monkeypatch.setattr(settings, "ntcapi_max_per_window", 5)
        ntcapi_client._gov_last_call = time.monotonic()

        async def _wait_for_slot() -> None:
            async with ntcapi_client._acquire_ntcapi_slot():
                pass

        task = asyncio.create_task(_wait_for_slot())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(ntcapi_client._gov_history) == 0

        # 2. Repeated body-read timeouts on HTTP 200 must trip the circuit breaker
        ntcapi_client.reset_rate_governor()
        monkeypatch.setattr(settings, "ntcapi_min_interval", 0.0)
        monkeypatch.setattr(settings, "ntcapi_consecutive_timeout_threshold", 2)
        monkeypatch.setattr(settings, "ntcapi_ban_cooldown_seconds", 60.0)
        ntcapi_client._token = "tok-live"
        ntcapi_client._token_expiry = time.monotonic() + 3600

        class _TimeoutBodyResp:
            status = 200
            headers: dict[str, str] = {}

            async def text(self) -> str:
                raise TimeoutError("body read timeout")

            async def __aenter__(self) -> _TimeoutBodyResp:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

        session = MagicMock()
        session.post = MagicMock(return_value=_TimeoutBodyResp())
        for _ in range(2):
            with pytest.raises(ntcapi_client.NtcApiError, match="request failed"):
                await ntcapi_client.get_stop_arrivals("10001", session)
        assert ntcapi_client.get_governor_status()["cooldown_active"] is True
        with pytest.raises(ntcapi_client.NtcApiError, match="cooldown"):
            await ntcapi_client.get_stop_arrivals("10001", session)
        assert session.post.call_count == 2

        # 3. CAS token invalidation ignores stale rejected token once refreshed
        ntcapi_client._token = "tok-v2"
        ntcapi_client._token_expiry = time.monotonic() + 3600
        await ntcapi_client._invalidate_token("tok-v1")
        assert ntcapi_client._token == "tok-v2"
        await ntcapi_client._invalidate_token("tok-v2")
        assert ntcapi_client._token is None

    def test_cold_start_nearby_grid_cache_recomputes_distances_for_shifted_caller(self) -> None:
        client = TestClient(app)
        # Two pre-processed stops near (41.0840, 29.0070): STOP A is at caller 2, STOP B is ~265m away (>200m)
        raw_stops = [
            {
                "stop_code": "301341",
                "stop_name": "STOP A",
                "lat": 41.0844,
                "lon": 29.0074,
                "direction": None,
            },
            {
                "stop_code": "301342",
                "stop_name": "STOP B",
                "lat": 41.0825,
                "lon": 29.0055,
                "direction": None,
            },
        ]
        ntcapi_mock = AsyncMock(return_value=raw_stops)
        with (
            patch("app.routers.stops.ntcapi_client.get_nearby_stops", ntcapi_mock),
            patch("app.routers.stops.get_session", return_value=MagicMock()),
        ):
            # Caller 1 populates grid cell (41.084, 29.007)
            r1 = client.get("/v1/stops/nearby?lat=41.0841&lon=29.0071&radius=200")
            assert r1.status_code == 200
            # Caller 2 in same grid cell at (41.0844, 29.0074) reuses cache (1 upstream call total)
            # and receives exact recomputed distance (~0m for STOP A, STOP B excluded > 200m)
            r2 = client.get("/v1/stops/nearby?lat=41.0844&lon=29.0074&radius=200")
            assert r2.status_code == 200
            body2 = r2.json()
            assert ntcapi_mock.call_count == 1
            assert [s["stop_code"] for s in body2] == ["301341"]
            assert body2[0]["distance_m"] < 5.0

    @pytest.mark.asyncio
    async def test_watchdog_alerts_on_ntcapi_throttling_and_cooldown_then_recovers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        from app.services.watchdog import RingBufferLogHandler, WatchdogMonitor

        monkeypatch.setattr(settings, "watchdog_ntcapi_throttle_threshold", 3)
        monkeypatch.setattr(settings, "watchdog_ntcapi_throttle_window_seconds", 300)
        monkeypatch.setattr(settings, "watchdog_startup_grace_seconds", 9999)
        monkeypatch.setattr(settings, "watchdog_alert_cooldown_seconds", 300)

        fake_reporter = MagicMock()
        fake_reporter.is_enabled.return_value = True
        fake_reporter.send_alert = AsyncMock(return_value=True)
        monitor = WatchdogMonitor(RingBufferLogHandler(), reporter=fake_reporter)
        fake_app = SimpleNamespace(state=SimpleNamespace(start_time=time.time(), bg_tasks={}))

        # Simulate 3 outbound rate-limit rejections + active upstream cooldown
        now_m = time.monotonic()
        for _ in range(3):
            ntcapi_client._record_throttle_event(now_m)
        ntcapi_client._record_upstream_block(429, "120")

        incidents = await monitor.check_once(fake_app, now_mono=now_m)
        assert "ntcapi:rate_limit" in incidents
        assert "ntcapi:cooldown" in incidents
        assert incidents["ntcapi:rate_limit"][0] == "warning"
        assert incidents["ntcapi:cooldown"][0] == "critical"
        assert fake_reporter.send_alert.call_count == 2

        # Clear governor state -> watchdog must emit recovery alerts
        ntcapi_client.reset_rate_governor()
        incidents_after = await monitor.check_once(fake_app, now_mono=now_m + 5.0)
        assert incidents_after == {}
        severities = [
            call.kwargs.get("severity") for call in fake_reporter.send_alert.call_args_list
        ]
        assert severities.count("recovered") == 2

    def test_nearby_uses_warm_local_index_without_calling_ntcapi(self) -> None:
        client = TestClient(app)
        ntcapi_mock = AsyncMock(side_effect=AssertionError("ntcapi must not be called when warm"))
        warm_stop = NearbyStop(
            stop_code="301341",
            stop_name="4.LEVENT METRO",
            latitude=41.0842,
            longitude=29.0073,
            district="Şişli",
            direction=None,
            distance_m=42.0,
        )
        with (
            patch("app.routers.stops.ntcapi_client.get_nearby_stops", ntcapi_mock),
            patch("app.deps.get_stop_index_updated_at", return_value=datetime.now(timezone.utc)),
            patch("app.deps.get_nearby_stops", return_value=[warm_stop]),
        ):
            resp = client.get("/v1/stops/nearby?lat=41.0842&lon=29.0073")
        assert resp.status_code == 200
        assert resp.json()[0]["stop_code"] == "301341"
        ntcapi_mock.assert_not_called()

    def test_arrivals_caps_ntcapi_plate_enrichment_fanout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "arrivals_plate_enrichment_max", 2)
        client = TestClient(app)
        raw_arrivals = [
            {
                "hatkodu": "500T",
                "hatadi": "TUZLA - CEVİZLİBAĞ",
                "dakika": str(i + 1),
                "saat": "12:00",
                "kapino": f"C-10{i}",
            }
            for i in range(6)
        ]
        bus_loc_mock = AsyncMock(return_value={"plate": "34 HO 1000"})
        with (
            patch(
                "app.routers.stops.ntcapi_client.get_stop_arrivals",
                AsyncMock(return_value=raw_arrivals),
            ),
            patch("app.routers.stops.ntcapi_client.get_bus_location", bus_loc_mock),
            patch("app.routers.stops.get_session", return_value=MagicMock()),
        ):
            resp = client.get("/v1/stops/301341/arrivals")
        assert resp.status_code == 200
        assert bus_loc_mock.call_count == 2

    def test_get_real_ip_ignores_spoofed_cf_header_from_untrusted_peer(self) -> None:
        untrusted_req = MagicMock()
        untrusted_req.client = MagicMock(host="203.0.113.55")
        untrusted_req.headers = {"CF-Connecting-IP": "1.2.3.4", "X-Forwarded-For": "5.6.7.8"}
        assert deps.get_real_ip(untrusted_req) == "203.0.113.55"

        trusted_req = MagicMock()
        trusted_req.client = MagicMock(host="172.31.0.36")
        trusted_req.headers = {"CF-Connecting-IP": "198.51.100.42"}
        assert deps.get_real_ip(trusted_req) == "198.51.100.42"
