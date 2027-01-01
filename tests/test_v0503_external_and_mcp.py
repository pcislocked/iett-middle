"""Regression tests for v0.5.0.3: external policy, PWA-first ntcapi budget, CGNAT limits, and Streamable HTTP MCP."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app import deps, main
from app.config import Settings, settings
from app.main import app
from app.models.bus import Arrival, BusPosition
from app.models.stop import NearbyStop
from app.routers import mcp as mcp_router
from app.services import cache, external_policy, ntcapi_client


def _make_policy(
    *,
    key_rpm: int = 30,
    key_distinct: int = 5,
    key_routes: frozenset[str] = frozenset(),
    key_enabled: bool = True,
    key_expires: datetime | None = None,
    key_allow_rest: bool = True,
    key_allow_mcp: bool = True,
    key_allow_foreign_mcp: bool = False,
    grace_expires: datetime | None = None,
    grace_routes: frozenset[str] = frozenset({"25A", "25Y"}),
    grace_rpm: int = 10,
    grace_distinct: int = 3,
) -> external_policy.ExternalPolicy:
    import ipaddress
    from email.utils import format_datetime

    exp = grace_expires or (datetime.now(UTC) + timedelta(days=30))
    dep_unix = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())
    return external_policy.ExternalPolicy(
        configured=True,
        loaded_ok=True,
        api_keys=(
            external_policy.ApiKeyRule(
                id="partner-1",
                secret="valid-partner-secret",
                enabled=key_enabled,
                expires_at=key_expires,
                rpm=key_rpm,
                distinct_routes_5m=key_distinct,
                allowed_routes=key_routes,
                allowed_paths=frozenset(),
                allow_rest=key_allow_rest,
                allow_mcp=key_allow_mcp,
                allow_foreign_mcp=key_allow_foreign_mcp,
            ),
        ),
        legacy_grace_rules=(
            external_policy.LegacyGraceRule(
                id="legacy-widget",
                enabled=True,
                expires_at=exp,
                deprecation_unix=dep_unix,
                sunset_http=format_datetime(exp, usegmt=True),
                user_agent_exact="LegacyWidget/1.0",
                user_agent_prefix=None,
                allowed_cidrs=(ipaddress.ip_network("198.51.100.0/24"),),
                allowed_countries=frozenset({"TR"}),
                allowed_routes=grace_routes,
                allowed_paths=frozenset(),
                rpm=grace_rpm,
                distinct_routes_5m=grace_distinct,
            ),
        ),
    )


def _mock_route_buses_upstreams():
    return (
        patch("app.routers.routes.get_session", return_value=MagicMock()),
        patch("app.routers.routes.ntcapi_client.get_route_metadata", AsyncMock(return_value=[])),
        patch("app.routers.routes.IettClient.get_route_metadata", AsyncMock(return_value=[])),
        patch(
            "app.routers.routes.IettClient.get_route_buses",
            AsyncMock(
                return_value=[
                    BusPosition(
                        kapino="C-101",
                        latitude=41.08,
                        longitude=29.01,
                        last_seen="12:00:00",
                        route_code="25A",
                    )
                ]
            ),
        ),
        patch("app.deps.ensure_fleet_fresh", AsyncMock()),
        patch("app.deps.get_buses_by_route", return_value=[]),
    )


class TestProxyTrustAndSpoofedHeaders:
    def test_explicit_trusted_proxy_ips_rejects_untrusted_and_malformed_headers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "trusted_proxy_ips", "172.31.0.36/32")

        # Untrusted peer cannot spoof CF-Connecting-IP or CF-IPCountry
        untrusted = MagicMock()
        untrusted.client = MagicMock(host="172.31.0.99")
        untrusted.headers = {"CF-Connecting-IP": "198.51.100.5", "CF-IPCountry": "TR"}
        assert deps.get_real_ip(untrusted) == "172.31.0.99"
        assert deps.get_client_country(untrusted) == "UNKNOWN"

        # Missing peer is never trusted
        missing_peer = MagicMock()
        missing_peer.client = None
        missing_peer.headers = {"CF-Connecting-IP": "198.51.100.5", "CF-IPCountry": "TR"}
        assert deps.get_real_ip(missing_peer) == "unknown"
        assert deps.get_client_country(missing_peer) == "UNKNOWN"

        # Trusted peer with malformed CF-Connecting-IP falls back to valid XFF or peer
        malformed = MagicMock()
        malformed.client = MagicMock(host="172.31.0.36")
        malformed.headers = {
            "CF-Connecting-IP": "198.51.100.5%eth0",
            "X-Forwarded-For": "not-an-ip, 198.51.100.9",
            "CF-IPCountry": "XX",
        }
        assert deps.get_real_ip(malformed) == "172.31.0.36"
        assert deps.get_client_country(malformed) == "UNKNOWN"

        # Trusted peer with valid headers
        trusted = MagicMock()
        trusted.client = MagicMock(host="172.31.0.36")
        trusted.headers = {"CF-Connecting-IP": "198.51.100.42", "CF-IPCountry": "tr"}
        assert deps.get_real_ip(trusted) == "198.51.100.42"
        assert deps.get_client_country(trusted) == "TR"

        # Tor code T1 and blank are never treated as TR
        tor = MagicMock()
        tor.client = MagicMock(host="172.31.0.36")
        tor.headers = {"CF-IPCountry": "T1"}
        assert deps.get_client_country(tor) == "UNKNOWN"

    def test_pwa_internal_token_requires_trusted_pwa_proxy_peer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "internal_api_token", "pwa-secret-token")
        monkeypatch.setattr(settings, "require_pwa_client_header", True)
        monkeypatch.setattr(settings, "require_same_origin_browser_signal", True)
        monkeypatch.setattr(settings, "trusted_pwa_proxy_ips", "172.31.0.36/32")
        client = TestClient(app)

        # TestClient peer is "testclient", which is NOT in 172.31.0.36/32 -> denied even with valid token
        denied = client.get(
            "/v1/time",
            headers={
                "X-IETT-Internal-Token": "pwa-secret-token",
                "X-IETT-Client": "iett-pwa",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert denied.status_code == 403
        assert denied.headers.get("cache-control") == "no-store"

        # Clearing trusted_pwa_proxy_ips allows testclient when trusted_proxy_ips is also empty
        monkeypatch.setattr(settings, "trusted_pwa_proxy_ips", "")
        ok = client.get(
            "/v1/time",
            headers={
                "X-IETT-Internal-Token": "pwa-secret-token",
                "X-IETT-Client": "iett-pwa",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert ok.status_code == 200


class TestExternalPolicyLoaderAndRestEnforcement:
    def test_example_policy_file_validates_cleanly(self) -> None:
        example_path = Path(__file__).resolve().parent.parent / "external_policy.example.json"
        loaded = external_policy.load_external_policy_file(str(example_path))
        assert loaded.configured is True
        assert loaded.loaded_ok is True
        assert len(loaded.api_keys) == 1
        assert len(loaded.legacy_grace_rules) == 1

    def test_invalid_or_missing_policy_file_fails_closed_for_external_but_keeps_pwa(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bad_file = tmp_path / "bad_policy.json"
        bad_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "legacy_grace_rules": [
                        {
                            "id": "missing-expiry",
                            "user_agent_exact": "Widget/1.0",
                            "rpm": 10,
                            "distinct_routes_5m": 5,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(settings, "external_policy_file", str(bad_file))
        monkeypatch.setattr(settings, "enable_external_api_surface", True)
        monkeypatch.setattr(settings, "require_pwa_client_header", True)
        monkeypatch.setattr(settings, "internal_api_token", "pwa-tok")

        pol = external_policy.init_external_policy()
        assert pol.configured is True
        assert pol.loaded_ok is False

        client = TestClient(app)
        # External request fails closed with generic 403
        ext = client.get("/v1/time", headers={"X-API-Key": "anything"})
        assert ext.status_code == 403
        assert ext.headers.get("cache-control") == "no-store"
        assert "missing-expiry" not in ext.text

        # PWA request still succeeds unaffected
        pwa = client.get(
            "/v1/time",
            headers={
                "X-IETT-Internal-Token": "pwa-tok",
                "X-IETT-Client": "iett-pwa",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert pwa.status_code == 200

    def test_policy_rejects_duplicate_secrets_naive_expiry_and_wildcard_cidr(
        self, tmp_path: Path
    ) -> None:
        dup = tmp_path / "dup.json"
        dup.write_text(
            json.dumps(
                {
                    "version": 1,
                    "api_keys": [
                        {"id": "k1", "secret": "same", "rpm": 10, "distinct_routes_5m": 5},
                        {"id": "k2", "secret": "same", "rpm": 10, "distinct_routes_5m": 5},
                    ],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Invalid external policy"):
            external_policy.load_external_policy_file(str(dup))

        naive = tmp_path / "naive.json"
        naive.write_text(
            json.dumps(
                {
                    "version": 1,
                    "legacy_grace_rules": [
                        {
                            "id": "g1",
                            "expires_at": "2027-01-01T00:00:00",
                            "user_agent_exact": "Widget/1.0",
                            "rpm": 10,
                            "distinct_routes_5m": 5,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Invalid external policy"):
            external_policy.load_external_policy_file(str(naive))

        wildcard = tmp_path / "wild.json"
        wildcard.write_text(
            json.dumps(
                {
                    "version": 1,
                    "legacy_grace_rules": [
                        {
                            "id": "g2",
                            "expires_at": "2027-01-01T00:00:00Z",
                            "allowed_cidrs": ["0.0.0.0/0"],
                            "rpm": 10,
                            "distinct_routes_5m": 5,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Invalid external policy"):
            external_policy.load_external_policy_file(str(wildcard))

    def test_invalid_api_key_never_falls_back_to_legacy_grace_and_rate_limits_failures(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "enable_external_api_surface", True)
        monkeypatch.setattr(settings, "allow_legacy_known_consumers", True)
        monkeypatch.setattr(settings, "require_pwa_client_header", True)
        monkeypatch.setattr(settings, "internal_api_token", "pwa-tok")
        monkeypatch.setattr(settings, "external_auth_fail_limit_per_min", 2)
        external_policy.set_external_policy_for_tests(_make_policy())

        client = TestClient(app)
        grace_headers = {
            "User-Agent": "LegacyWidget/1.0",
            "CF-Connecting-IP": "198.51.100.25",
            "CF-IPCountry": "TR",
        }
        p1, p2, p3, p4, p5, p6 = _mock_route_buses_upstreams()
        with p1, p2, p3, p4, p5, p6:
            # Valid grace request succeeds with RFC 9745/8594 deprecation headers
            ok = client.get("/v1/routes/25A/buses", headers=grace_headers)
            assert ok.status_code == 200
            assert ok.headers["deprecation"].startswith("@")
            assert "GMT" in ok.headers["sunset"]
            assert 'rel="deprecation"' in ok.headers["link"]
            assert "X-API-Key" in ok.headers["x-iett-notice"]

            # Supplying an invalid X-API-Key alongside valid grace signals MUST NOT fall back to grace
            bad1 = client.get(
                "/v1/routes/25A/buses",
                headers={**grace_headers, "X-API-Key": "wrong-key"},
            )
            bad2 = client.get(
                "/v1/routes/25A/buses",
                headers={**grace_headers, "X-API-Key": "wrong-key"},
            )
            bad3 = client.get(
                "/v1/routes/25A/buses",
                headers={**grace_headers, "X-API-Key": "wrong-key"},
            )
            assert bad1.status_code == 403
            assert bad2.status_code == 403
            assert bad3.status_code == 429
            assert bad3.headers.get("retry-after") == "60"

            # Phase 2 toggle disables legacy grace immediately
            monkeypatch.setattr(settings, "allow_legacy_known_consumers", False)
            closed = client.get("/v1/routes/25A/buses", headers=grace_headers)
            assert closed.status_code == 403

    def test_expired_legacy_grace_is_rejected_and_restricted_paths_blocked_for_api_keys(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "enable_external_api_surface", True)
        monkeypatch.setattr(settings, "allow_legacy_known_consumers", True)
        monkeypatch.setattr(settings, "require_pwa_client_header", True)
        monkeypatch.setattr(settings, "internal_api_token", "pwa-tok")
        external_policy.set_external_policy_for_tests(
            _make_policy(
                key_routes=frozenset({"25A", "500T"}),
                grace_expires=datetime.now(UTC) - timedelta(seconds=5),
            )
        )
        client = TestClient(app)

        # Expired grace rule rejected even when allow_legacy_known_consumers=True
        expired = client.get(
            "/v1/routes/25A/buses",
            headers={
                "User-Agent": "LegacyWidget/1.0",
                "CF-Connecting-IP": "198.51.100.25",
                "CF-IPCountry": "TR",
            },
        )
        assert expired.status_code == 403

        key_hdr = {"X-API-Key": "valid-partner-secret", "CF-Connecting-IP": "198.51.100.30"}
        # Restricted endpoints & force=true blocked even with valid API key
        assert client.get("/v1/fleet", headers=key_hdr).status_code == 403
        assert client.post("/v1/fleet/refresh", headers=key_hdr).status_code == 403
        assert client.get("/v1/arac/suggest?q=C-101", headers=key_hdr).status_code == 403
        assert client.get("/v1/traffic/segments", headers=key_hdr).status_code == 403
        assert client.get("/v1/stops/301341/arrivals/raw", headers=key_hdr).status_code == 403
        assert (
            client.get("/v1/stops/301341/arrivals?force=true", headers=key_hdr).status_code == 403
        )

        # Disallowed route (including URL-encoded lowercase) rejected
        assert client.get("/v1/routes/14m/buses", headers=key_hdr).status_code == 403
        assert client.get("/v1/routes/%31%34m/buses", headers=key_hdr).status_code == 403

        # Allowed route (case-insensitive / URL-encoded) succeeds
        p1, p2, p3, p4, p5, p6 = _mock_route_buses_upstreams()
        with p1, p2, p3, p4, p5, p6:
            assert client.get("/v1/routes/25a/buses", headers=key_hdr).status_code == 200

    def test_shared_principal_quota_across_multi_ip_rotation_and_rest_plus_mcp(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "enable_external_api_surface", True)
        monkeypatch.setattr(settings, "enable_mcp", True)
        monkeypatch.setattr(settings, "require_pwa_client_header", True)
        monkeypatch.setattr(settings, "internal_api_token", "pwa-tok")
        external_policy.set_external_policy_for_tests(
            _make_policy(key_rpm=3, key_distinct=2, key_allow_mcp=True)
        )
        client = TestClient(app)

        # Rotate across 4 distinct IPs with the same X-API-Key across REST + MCP:
        # 2 REST calls + 1 MCP tool call = 3 (limit); 4th call from a brand-new IP MUST 429!
        assert (
            client.get(
                "/v1/time",
                headers={"X-API-Key": "valid-partner-secret", "CF-Connecting-IP": "198.51.100.1"},
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/v1/time",
                headers={"X-API-Key": "valid-partner-secret", "CF-Connecting-IP": "198.51.100.2"},
            ).status_code
            == 200
        )
        with patch(
            "app.routers.traffic.fetch_traffic_index_data", AsyncMock(return_value={"index": 42})
        ):
            mcp_ok = client.post(
                "/mcp",
                headers={
                    "X-API-Key": "valid-partner-secret",
                    "CF-Connecting-IP": "198.51.100.3",
                    "CF-IPCountry": "TR",
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_traffic_index", "arguments": {}},
                },
            )
            assert mcp_ok.status_code == 200
            assert mcp_ok.json()["result"]["isError"] is False

            # 4th call on REST from a 4th IP -> 429 (shared principal bucket)
            rest_429 = client.get(
                "/v1/time",
                headers={"X-API-Key": "valid-partner-secret", "CF-Connecting-IP": "198.51.100.4"},
            )
            assert rest_429.status_code == 429

            # 5th call on MCP from a 5th IP -> 429 (shared principal bucket)
            mcp_429 = client.post(
                "/mcp",
                headers={
                    "X-API-Key": "valid-partner-secret",
                    "CF-Connecting-IP": "198.51.100.5",
                    "CF-IPCountry": "TR",
                    "Content-Type": "application/json",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "get_traffic_index", "arguments": {}},
                },
            )
            assert mcp_429.status_code == 429
            assert mcp_429.headers.get("retry-after") == "60"


class TestPwaFirstGovernorAndSingleflight:
    @pytest.mark.asyncio
    async def test_external_dispatch_budget_protects_pwa_and_cancellation_burns_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert Settings.model_fields["external_ntcapi_max_per_window"].default == 30
        assert Settings.model_fields["external_ntcapi_max_concurrency"].default == 2
        assert Settings.model_fields["mcp_public_distinct_routes_tr"].default == 15
        assert Settings.model_fields["mcp_public_distinct_routes_foreign"].default == 15
        monkeypatch.setattr(settings, "ntcapi_max_per_window", 5)
        monkeypatch.setattr(settings, "external_ntcapi_max_per_window", 2)
        monkeypatch.setattr(settings, "ntcapi_min_interval", 0.0)
        monkeypatch.setattr(settings, "ntcapi_window_seconds", 60.0)

        tok = ntcapi_client.request_surface.set("external")
        try:
            async with ntcapi_client._acquire_ntcapi_slot():
                pass
            async with ntcapi_client._acquire_ntcapi_slot():
                pass
            with pytest.raises(ntcapi_client.ExternalNtcApiBudgetError):
                async with ntcapi_client._acquire_ntcapi_slot():
                    pass
        finally:
            ntcapi_client.request_surface.reset(tok)

        # PWA surface still has remaining global budget (3 of 5 left)
        async with ntcapi_client._acquire_ntcapi_slot():
            pass
        status = ntcapi_client.get_governor_status()
        assert status["external_in_window_requests"] == 2
        assert status["in_window_requests"] == 3
        assert status["external_recent_throttles"] == 1
        assert status["recent_throttles"] == 0

        # Cancellation during pacing sleep burns zero external or global budget
        ntcapi_client.reset_rate_governor()
        monkeypatch.setattr(settings, "ntcapi_min_interval", 0.5)
        monkeypatch.setattr(settings, "ntcapi_max_queue_wait", 2.0)
        ntcapi_client._gov_last_call = time.monotonic()

        async def _ext_wait() -> None:
            t = ntcapi_client.request_surface.set("external")
            try:
                async with ntcapi_client._acquire_ntcapi_slot():
                    pass
            finally:
                ntcapi_client.request_surface.reset(t)

        task = asyncio.create_task(_ext_wait())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ntcapi_client.get_governor_status()["external_in_window_requests"] == 0
        assert ntcapi_client.get_governor_status()["in_window_requests"] == 0

    @pytest.mark.asyncio
    async def test_mixed_surface_singleflight_pwa_follower_recovers_from_external_budget_error(
        self,
    ) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        seen_surfaces: list[str] = []

        async def fetcher() -> str:
            surface = ntcapi_client.request_surface.get()
            seen_surfaces.append(surface)
            if surface == "external":
                started.set()
                await release.wait()
                raise ntcapi_client.ExternalNtcApiBudgetError("external budget exhausted")
            return "pwa-fresh-data"

        async def run_external() -> str:
            tok = ntcapi_client.request_surface.set("external")
            try:
                return await cache.cache_get_or_fetch("mixed:k1", 30, fetcher)
            finally:
                ntcapi_client.request_surface.reset(tok)

        async def run_pwa() -> str:
            await started.wait()
            tok = ntcapi_client.request_surface.set("pwa")
            try:
                return await cache.cache_get_or_fetch("mixed:k1", 30, fetcher)
            finally:
                ntcapi_client.request_surface.reset(tok)

        ext_task = asyncio.create_task(run_external())
        pwa_task = asyncio.create_task(run_pwa())
        await started.wait()
        await asyncio.sleep(0.02)
        release.set()

        with pytest.raises(ntcapi_client.ExternalNtcApiBudgetError):
            await ext_task
        assert await pwa_task == "pwa-fresh-data"
        assert seen_surfaces == ["external", "pwa"]

    @pytest.mark.asyncio
    async def test_swr_stale_refresh_preserves_external_surface_attribution(self) -> None:
        now = time.monotonic()
        cache._store["swr:ext"] = ("stale-val", now - 1.0, now + 60.0, time.time())
        bg_done = asyncio.Event()
        captured: list[str] = []

        async def fetcher() -> str:
            captured.append(ntcapi_client.request_surface.get())
            bg_done.set()
            raise ntcapi_client.ExternalNtcApiBudgetError("external cap hit")

        tok = ntcapi_client.request_surface.set("external")
        try:
            res = await cache.cache_get_or_fetch("swr:ext", 10, fetcher, stale_ttl=60)
        finally:
            ntcapi_client.request_surface.reset(tok)

        assert res == "stale-val"
        await asyncio.wait_for(bg_done.wait(), timeout=2.0)
        assert captured == ["external"]
        await cache.cancel_background_tasks()


class TestCgnatBurstAndLogSuppression:
    def test_cgnat_shared_ip_burst_passes_under_relaxed_limits(self) -> None:
        client = TestClient(app)
        deps.record_stops_batch(
            [
                {
                    "stop_code": "301341",
                    "stop_name": "4.LEVENT METRO",
                    "latitude": 41.0842,
                    "longitude": 29.0073,
                    "district": "Şişli",
                }
            ],
            persist=False,
        )
        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch("app.routers.stops.IettClient.get_stop_detail", AsyncMock(return_value=None)),
        ):
            # 250 requests from shared CGNAT IP would have 429'd at 240/min in v0.5.0.2; now 600/min
            statuses = [
                client.get(
                    "/v1/stops/301341",
                    headers={"CF-Connecting-IP": "198.51.100.77"},
                ).status_code
                for _ in range(250)
            ]
        assert all(s == 200 for s in statuses)

    def test_throttled_429_logging_and_uvicorn_status_filter(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(settings, "rate_limit_log_interval_seconds", 60.0)
        monkeypatch.setattr(main, "_rate_limit_warn_last", None)
        monkeypatch.setattr(main, "_rate_limit_warn_suppressed", 0)

        with caplog.at_level(logging.WARNING, logger="app.main"):
            for _ in range(10):
                main._log_throttled_rate_limit(
                    "GET", "/v1/routes/500T/buses", "198.51.100.1", "60/m"
                )
        assert len(caplog.records) == 1

        flt = main._SuppressHighVolumeStatusFilter()
        monkeypatch.setattr(settings, "environment", "production")
        rec_403 = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            "",
            0,
            '%s - "%s %s HTTP/%s" %d',
            ("1.2.3.4", "GET", "/v1/x", "1.1", 403),
            None,
        )
        rec_429 = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            "",
            0,
            '%s - "%s %s HTTP/%s" %d',
            ("1.2.3.4", "GET", "/v1/x", "1.1", 429),
            None,
        )
        rec_200 = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            "",
            0,
            '%s - "%s %s HTTP/%s" %d',
            ("1.2.3.4", "GET", "/v1/stops/nearby?lat=41.0842&lon=29.0073", "1.1", 200),
            None,
        )
        assert flt.filter(rec_403) is False
        assert flt.filter(rec_429) is False
        assert flt.filter(rec_200) is True
        assert isinstance(rec_200.args, tuple) and rec_200.args[2] == "/v1/stops/nearby"


class TestStreamableHttpMcpAndDiscovery:
    def test_discovery_endpoints_work_even_under_strict_pwa_lockdown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "require_pwa_client_header", True)
        monkeypatch.setattr(settings, "internal_api_token", "pwa-tok")
        monkeypatch.setattr(settings, "enable_docs", False)
        monkeypatch.setattr(settings, "enable_mcp", True)
        client = TestClient(app)

        llms = client.get("/llms.txt")
        assert llms.status_code == 200
        assert "2025-11-25" in llms.text
        assert "2025-06-18" in llms.text
        assert "admin@pcislocked.net" in llms.text
        assert "max-age=3600" in llms.headers.get("cache-control", "")

        pol = client.get("/v1/policy")
        assert pol.status_code == 200
        assert pol.json()["mcp"]["protocol_version"] == "2025-11-25"
        assert "2025-06-18" in pol.json()["mcp"]["supported_protocol_versions"]

        root = client.get("/")
        assert root.status_code == 200
        assert root.json()["docs"] == "/llms.txt"
        assert root.json()["mcp"] == "/mcp"

        icon_png = client.get("/icon.png")
        assert icon_png.status_code == 200
        assert icon_png.headers["content-type"] == "image/png"
        assert icon_png.content.startswith(b"\x89PNG\r\n\x1a\n")

        favicon = client.head("/favicon.ico")
        assert favicon.status_code == 200
        assert favicon.headers["content-type"] == "image/png"
        assert favicon.content == b""

        icon_svg = client.get("/icon.svg")
        assert icon_svg.status_code == 200
        assert "image/svg+xml" in icon_svg.headers["content-type"]
        assert b"<svg" in icon_svg.content

    def test_mcp_protocol_envelopes_origin_validation_and_methods(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "enable_mcp", False)
        client = TestClient(app)
        assert (
            client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code
            == 404
        )

        monkeypatch.setattr(settings, "enable_mcp", True)
        monkeypatch.setattr(settings, "mcp_allowed_origins", "https://allowed.example")

        # GET and DELETE -> 405
        assert client.get("/mcp").status_code == 405
        assert client.delete("/mcp").status_code == 405
        assert "POST" in client.get("/mcp").headers.get("allow", "")

        # Origin validation & scoped CORS
        assert (
            client.post(
                "/mcp",
                headers={"Origin": "https://evil.example", "Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            ).status_code
            == 403
        )
        # Real browser CORS preflight (with Access-Control-Request-Method/Headers) must bypass global REST CORS
        assert (
            client.options(
                "/mcp",
                headers={
                    "Origin": "https://evil.example",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "content-type, mcp-protocol-version, x-api-key",
                },
            ).status_code
            == 403
        )
        opt_ok = client.options(
            "/mcp",
            headers={
                "Origin": "https://allowed.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type, mcp-protocol-version, x-api-key",
            },
        )
        assert opt_ok.status_code == 204
        assert opt_ok.headers["access-control-allow-origin"] == "https://allowed.example"
        assert "MCP-Protocol-Version" in opt_ok.headers["access-control-allow-headers"]
        assert "X-API-Key" in opt_ok.headers["access-control-allow-headers"]

        # REST CORS remains closed even when MCP allowed origins are set
        rest_preflight = client.options(
            "/v1/time",
            headers={
                "Origin": "https://allowed.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert "access-control-allow-origin" not in {k.lower() for k in rest_preflight.headers}

        # Empty Origin and bad Origin on GET/DELETE rejected with 403
        assert (
            client.post(
                "/mcp",
                headers={"Origin": "", "Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            ).status_code
            == 403
        )
        assert client.get("/mcp", headers={"Origin": "https://evil.example"}).status_code == 403

        # Header checks: protocol version, content-type, accept, body size
        hdrs = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "text/event-stream;q=0.9, application/json",
            "CF-Connecting-IP": "198.51.100.88",
            "CF-IPCountry": "TR",
            "User-Agent": "Gemini-CLI/1.0",
        }
        assert (
            client.post(
                "/mcp",
                headers={**hdrs, "MCP-Protocol-Version": "2024-11-05"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            ).status_code
            == 400
        )
        assert (
            client.post("/mcp", headers={"Content-Type": "text/plain"}, content="hello").status_code
            == 415
        )
        assert (
            client.post(
                "/mcp",
                headers={"Content-Type": "application/json", "Accept": "text/html"},
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            ).status_code
            == 406
        )
        # Accept rejecting JSON via q=0 must return 406
        assert (
            client.post(
                "/mcp",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json;q=0, text/event-stream",
                },
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            ).status_code
            == 406
        )
        # Explicit null id rejected per MCP 2025-06-18
        null_id = client.post(
            "/mcp",
            headers=hdrs,
            json={"jsonrpc": "2.0", "id": None, "method": "ping"},
        )
        assert null_id.status_code == 400
        assert null_id.json()["error"]["code"] == -32600
        monkeypatch.setattr(settings, "mcp_max_body_bytes", 1024)
        assert (
            client.post("/mcp", headers=hdrs, content=("{" + " " * 1100 + "}")).status_code == 413
        )
        monkeypatch.setattr(settings, "mcp_max_body_bytes", 16384)

        # Parse error, batch rejection, unknown method
        parse_err = client.post("/mcp", headers=hdrs, content="{bad-json")
        assert parse_err.status_code == 400
        assert parse_err.json()["error"]["code"] == -32700

        batch_err = client.post(
            "/mcp",
            headers=hdrs,
            json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
        )
        assert batch_err.status_code == 400
        assert batch_err.json()["error"]["code"] == -32600

        unknown = client.post(
            "/mcp",
            headers=hdrs,
            json={"jsonrpc": "2.0", "id": "req-u", "method": "resources/list"},
        )
        assert unknown.status_code == 200
        assert unknown.json()["id"] == "req-u"
        assert unknown.json()["error"]["code"] == -32601

        # Zero ID & empty string ID preserved verbatim
        zero_ping = client.post(
            "/mcp", headers=hdrs, json={"jsonrpc": "2.0", "id": 0, "method": "ping"}
        )
        assert zero_ping.status_code == 200
        assert zero_ping.json()["id"] == 0

        empty_ping = client.post(
            "/mcp", headers=hdrs, json={"jsonrpc": "2.0", "id": "", "method": "ping"}
        )
        assert empty_ping.status_code == 200
        assert empty_ping.json()["id"] == ""

        # Notification -> empty HTTP 202
        notif = client.post(
            "/mcp",
            headers=hdrs,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert notif.status_code == 202
        assert notif.content == b""

        # Initialize & protocol version negotiation (2025-06-18, 2025-11-25 Gemini, future fallback)
        init = client.post(
            "/mcp",
            headers={**hdrs, "MCP-Protocol-Version": "2025-06-18"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "google-gemini-test", "version": "1.0"},
                },
            },
        )
        assert init.status_code == 200
        assert init.json()["result"]["protocolVersion"] == "2025-06-18"
        assert init.headers.get("mcp-protocol-version") == "2025-06-18"
        assert mcp_router.get_mcp_stats()["init_clients"]["google-gemini-test"] == 1

        # Exact Google Gemini wire headers (2025-11-25 + charset=utf-8 + User-Agent: Google)
        gemini_hdrs = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
            "CF-Connecting-IP": "66.249.83.110",
            "CF-IPCountry": "US",
            "User-Agent": "Google",
        }
        init_gemini = client.post(
            "/mcp",
            headers=gemini_hdrs,
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "Gemini", "version": "1.0"},
                },
            },
        )
        assert init_gemini.status_code == 200
        assert init_gemini.json()["result"]["protocolVersion"] == "2025-11-25"
        assert init_gemini.headers.get("mcp-protocol-version") == "2025-11-25"
        server_info = init_gemini.json()["result"]["serverInfo"]
        assert server_info["title"] == "iett-pwa (pcislocked)"
        assert server_info["websiteUrl"] == "https://iett.pcislocked.net"
        assert server_info["icons"][0]["src"] == "https://iettapi.pcislocked.net/icon.png"
        assert server_info["icons"][0]["mimeType"] == "image/png"
        assert server_info["icons"][1]["src"] == "https://iettapi.pcislocked.net/icon.svg"

        # Future client revision on initialize negotiates cleanly to latest supported revision
        init_future = client.post(
            "/mcp",
            headers={**hdrs, "MCP-Protocol-Version": "2026-07-28"},
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2026-07-28",
                    "capabilities": {},
                    "clientInfo": {"name": "future-client", "version": "1.0"},
                },
            },
        )
        assert init_future.status_code == 200
        assert init_future.json()["result"]["protocolVersion"] == "2025-11-25"
        assert init_future.headers.get("mcp-protocol-version") == "2025-11-25"

        listed = client.post(
            "/mcp",
            headers=gemini_hdrs,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert listed.status_code == 200
        assert listed.headers.get("mcp-protocol-version") == "2025-11-25"
        tools = listed.json()["result"]["tools"]
        assert all(
            t.get("title") and t.get("annotations", {}).get("readOnlyHint") is True for t in tools
        )
        tool_names = [t["name"] for t in tools]
        assert tool_names == [
            "search_stops",
            "get_nearby_stops",
            "get_stop_arrivals",
            "search_routes",
            "get_route_buses",
            "get_route_schedule",
            "get_announcements",
            "get_traffic_index",
            "get_nearby_departures",
            "get_stop_overview",
            "get_route_overview",
        ]

    def test_mcp_tools_m1_m2_limits_and_privacy_safe_logging(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(settings, "enable_mcp", True)
        monkeypatch.setattr(settings, "mcp_public_rpm_foreign", 2)
        monkeypatch.setattr(settings, "mcp_public_global_foreign_rpm", 3)
        monkeypatch.setattr(settings, "mcp_public_distinct_routes_tr", 2)
        monkeypatch.setattr(settings, "mcp_log_sample_rate", 1.0)
        client = TestClient(app)

        tr_hdrs = {
            "Content-Type": "application/json",
            "CF-Connecting-IP": "198.51.100.90",
            "CF-IPCountry": "TR",
            "User-Agent": "Gemini-CLI/1.0",
        }
        us_hdrs_1 = {
            "Content-Type": "application/json",
            "CF-Connecting-IP": "203.0.113.10",
            "CF-IPCountry": "US",
            "User-Agent": "Anthropic-Claude/1.0",
        }
        us_hdrs_2 = {
            "Content-Type": "application/json",
            "CF-Connecting-IP": "203.0.113.11",
            "CF-IPCountry": "US",
            "User-Agent": "OpenAI-ChatGPT/1.0",
        }

        deps.update_stop_index(
            [
                NearbyStop(
                    stop_code="301341",
                    stop_name="4.LEVENT METRO",
                    latitude=41.0842,
                    longitude=29.0073,
                    district="Şişli",
                    direction="MASLAK",
                    distance_m=0.0,
                )
            ]
        )

        with (
            caplog.at_level(logging.INFO, logger="iett.mcp"),
            patch(
                "app.routers.stops.fetch_stop_arrivals_data",
                AsyncMock(
                    return_value=[
                        Arrival(
                            route_code="500T", destination="TUZLA", eta_minutes=4, eta_raw="4 dk"
                        )
                    ]
                ),
            ),
            patch(
                "app.routers.routes.search_routes_data",
                AsyncMock(return_value=[{"hat_kodu": "500T", "name": "TUZLA - 4.LEVENT"}]),
            ),
            patch(
                "app.routers.routes.fetch_route_buses_data",
                AsyncMock(return_value=[]),
            ),
            patch(
                "app.routers.routes.fetch_route_schedule_data",
                AsyncMock(
                    return_value=[
                        {
                            "route_code": "500T",
                            "route_name": "TUZLA",
                            "route_variant": "500T_G_D0",
                            "direction": "G",
                            "day_type": "H",
                            "service_type": "ÖHO",
                            "departure_time": "06:00",
                        }
                    ]
                ),
            ),
            patch(
                "app.routers.routes.fetch_route_announcements_data",
                AsyncMock(return_value=[{"route_code": "500T", "message": "Test alert"}]),
            ),
            patch(
                "app.routers.traffic.fetch_traffic_index_data",
                AsyncMock(return_value={"index": 58}),
            ),
        ):
            # Local search & nearby tools + privacy check (coordinates/queries/raw IP NEVER logged)
            r_search = client.post(
                "/mcp",
                headers=tr_hdrs,
                json={
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "search_stops",
                        "arguments": {"query": "SECRET_QUERY_LEVENT"},
                    },
                },
            )
            assert r_search.status_code == 200
            assert r_search.json()["result"]["isError"] is False

            r_nearby = client.post(
                "/mcp",
                headers=tr_hdrs,
                json={
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "get_nearby_stops",
                        "arguments": {"lat": 41.0842, "lon": 29.0073, "radius_m": 500},
                    },
                },
            )
            assert r_nearby.status_code == 200
            assert json.loads(r_nearby.json()["result"]["content"][0]["text"])["count"] == 1

            # Verify structured MCP logs omit raw IP, coordinates, and free-text query
            joined_logs = "\n".join(r.message for r in caplog.records)
            assert "198.51.100.90" not in joined_logs
            assert "SECRET_QUERY_LEVENT" not in joined_logs
            assert "41.0842" not in joined_logs
            assert '"ua_family":"gemini"' in joined_logs

            # Arrivals, route search, schedule, announcements, traffic
            for idx, (tool_name, args) in enumerate(
                [
                    ("get_stop_arrivals", {"stop_code": "301341"}),
                    ("search_routes", {"query": "500T"}),
                    ("get_route_schedule", {"route_code": "500T", "day_type": "H"}),
                    ("get_announcements", {"route_code": "500T"}),
                    ("get_traffic_index", {}),
                ],
                start=20,
            ):
                resp = client.post(
                    "/mcp",
                    headers=tr_hdrs,
                    json={
                        "jsonrpc": "2.0",
                        "id": idx,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": args},
                    },
                )
                assert resp.status_code == 200
                assert resp.json()["result"]["isError"] is False

            # Distinct-route cap in MCP returns HTTP 200 + result.isError=True
            for rc in ("500T", "14M"):
                ok_bus = client.post(
                    "/mcp",
                    headers=tr_hdrs,
                    json={
                        "jsonrpc": "2.0",
                        "id": rc,
                        "method": "tools/call",
                        "params": {"name": "get_route_buses", "arguments": {"route_code": rc}},
                    },
                )
                assert ok_bus.status_code == 200
                assert ok_bus.json()["result"]["isError"] is False

            cap_bus = client.post(
                "/mcp",
                headers=tr_hdrs,
                json={
                    "jsonrpc": "2.0",
                    "id": "cap",
                    "method": "tools/call",
                    "params": {"name": "get_route_buses", "arguments": {"route_code": "E-10"}},
                },
            )
            assert cap_bus.status_code == 200
            assert cap_bus.json()["result"]["isError"] is True

            # M1 foreign per-IP (2/min) + global foreign pool (3/min)
            for i in range(2):
                assert (
                    client.post(
                        "/mcp",
                        headers=us_hdrs_1,
                        json={
                            "jsonrpc": "2.0",
                            "id": f"us1-{i}",
                            "method": "tools/call",
                            "params": {"name": "get_traffic_index", "arguments": {}},
                        },
                    ).status_code
                    == 200
                )
            # 3rd from US IP 1 -> 429 per-IP
            assert (
                client.post(
                    "/mcp",
                    headers=us_hdrs_1,
                    json={
                        "jsonrpc": "2.0",
                        "id": "us1-3",
                        "method": "tools/call",
                        "params": {"name": "get_traffic_index", "arguments": {}},
                    },
                ).status_code
                == 429
            )
            # 1st from US IP 2 uses 3rd global foreign slot -> 200; 2nd from US IP 2 -> 429 global pool
            assert (
                client.post(
                    "/mcp",
                    headers=us_hdrs_2,
                    json={
                        "jsonrpc": "2.0",
                        "id": "us2-1",
                        "method": "tools/call",
                        "params": {"name": "get_traffic_index", "arguments": {}},
                    },
                ).status_code
                == 200
            )
            assert (
                client.post(
                    "/mcp",
                    headers=us_hdrs_2,
                    json={
                        "jsonrpc": "2.0",
                        "id": "us2-2",
                        "method": "tools/call",
                        "params": {"name": "get_traffic_index", "arguments": {}},
                    },
                ).status_code
                == 429
            )

            # M2 emergency switch blocks anonymous non-TR, allows TR, allows keyed allow_foreign_mcp=True
            monkeypatch.setattr(settings, "mcp_require_api_key_for_foreign", True)
            assert (
                client.post(
                    "/mcp",
                    headers=us_hdrs_2,
                    json={"jsonrpc": "2.0", "id": "m2-anon", "method": "ping"},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/mcp",
                    headers=tr_hdrs,
                    json={"jsonrpc": "2.0", "id": "m2-tr", "method": "ping"},
                ).status_code
                == 200
            )
            external_policy.set_external_policy_for_tests(
                _make_policy(key_allow_mcp=True, key_allow_foreign_mcp=False)
            )
            assert (
                client.post(
                    "/mcp",
                    headers={**us_hdrs_2, "X-API-Key": "valid-partner-secret"},
                    json={"jsonrpc": "2.0", "id": "m2-key-denied", "method": "ping"},
                ).status_code
                == 403
            )
            external_policy.set_external_policy_for_tests(
                _make_policy(key_allow_mcp=True, key_allow_foreign_mcp=True)
            )
            assert (
                client.post(
                    "/mcp",
                    headers={**us_hdrs_2, "X-API-Key": "valid-partner-secret"},
                    json={"jsonrpc": "2.0", "id": "m2-key-ok", "method": "ping"},
                ).status_code
                == 200
            )

            # Invalid X-API-Key on /mcp NEVER falls back to anonymous TR MCP
            assert (
                client.post(
                    "/mcp",
                    headers={**tr_hdrs, "X-API-Key": "invalid-secret"},
                    json={"jsonrpc": "2.0", "id": "bad-key", "method": "ping"},
                ).status_code
                == 403
            )

        # ExternalNtcApiBudgetError inside admitted tool returns HTTP 200 + result.isError=True
        with patch(
            "app.routers.routes.fetch_route_buses_data",
            AsyncMock(side_effect=ntcapi_client.ExternalNtcApiBudgetError("external cap")),
        ):
            budget_resp = client.post(
                "/mcp",
                headers={**tr_hdrs, "CF-Connecting-IP": "198.51.100.91"},
                json={
                    "jsonrpc": "2.0",
                    "id": "budget",
                    "method": "tools/call",
                    "params": {"name": "get_route_buses", "arguments": {"route_code": "500T"}},
                },
            )
            assert budget_resp.status_code == 200
            assert budget_resp.json()["result"]["isError"] is True
            assert "budget" in budget_resp.json()["result"]["content"][0]["text"].lower()


class TestAstraReviewRegressionFixes:
    @pytest.mark.asyncio
    async def test_all_ntcapi_http_dispatches_share_governor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.services.mobiett_client import MobiettClient

        monkeypatch.setattr(settings, "ntcapi_max_per_window", 10)
        monkeypatch.setattr(settings, "external_ntcapi_max_per_window", 2)
        monkeypatch.setattr(settings, "ntcapi_min_interval", 0.0)
        ntcapi_client._token = "tok-shared"
        ntcapi_client._token_expiry = time.monotonic() + 3600

        class _OkResp:
            status = 200
            headers: dict[str, str] = {}

            def __init__(self, body: bytes) -> None:
                self._buf = [body]

            @property
            def content(self):
                return self

            async def read(self, _n: int = -1) -> bytes:
                return self._buf.pop(0) if self._buf else b""

            def get_encoding(self) -> str:
                return "utf-8"

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

        session = MagicMock()
        session.post = MagicMock(side_effect=lambda *a, **kw: _OkResp(b"{}"))
        mobiett = MobiettClient(session)

        tok = ntcapi_client.request_surface.set("external")
        try:
            # 1 dispatch via ntcapi_client + 1 dispatch via MobiettClient = 2 (external cap)
            await ntcapi_client.get_stop_arrivals("301341", session)
            await mobiett.get_stop_announcements("301341")
            # 3rd dispatch via MobiettClient MUST fail fast with ExternalNtcApiBudgetError
            with pytest.raises(ntcapi_client.ExternalNtcApiBudgetError):
                await mobiett.get_stop_announcements("301342")
        finally:
            ntcapi_client.request_surface.reset(tok)

        assert session.post.call_count == 2
        assert ntcapi_client.get_governor_status()["external_in_window_requests"] == 2

    @pytest.mark.asyncio
    async def test_real_route_fetch_external_leader_pwa_recovery(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.routers import routes as routes_router

        monkeypatch.setattr(settings, "ntcapi_max_per_window", 10)
        monkeypatch.setattr(settings, "external_ntcapi_max_per_window", 1)
        monkeypatch.setattr(settings, "ntcapi_min_interval", 0.0)
        ntcapi_client._token = "tok-live"
        ntcapi_client._token_expiry = time.monotonic() + 3600

        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_meta(hat_kodu: str, session):
            if ntcapi_client.request_surface.get() == "external":
                started.set()
                await release.wait()
                raise ntcapi_client.ExternalNtcApiBudgetError("external exhausted")
            return [
                {
                    "direction_name": "TUZLA",
                    "full_name": "1 TUZLA Gidiş",
                    "variant_code": "500T_G_D0",
                    "direction": 0,
                    "depar_no": 1,
                    "hat_id": 500,
                }
            ]

        pwa_bus = BusPosition(
            kapino="C-500",
            latitude=41.08,
            longitude=29.01,
            last_seen="12:00:00",
            route_code="500T",
        )
        soap_mock = AsyncMock(
            side_effect=AssertionError("SOAP fallback must not run on external budget")
        )

        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.ntcapi_client.get_route_metadata", side_effect=fake_meta),
            patch(
                "app.routers.routes.ntcapi_client.get_route_buses_ybs",
                AsyncMock(return_value=[pwa_bus]),
            ),
            patch("app.routers.routes.IettClient.get_route_buses", soap_mock),
        ):

            async def run_ext():
                t = ntcapi_client.request_surface.set("external")
                try:
                    return await routes_router.fetch_route_buses_data("500T")
                finally:
                    ntcapi_client.request_surface.reset(t)

            async def run_pwa():
                await started.wait()
                t = ntcapi_client.request_surface.set("pwa")
                try:
                    return await routes_router.fetch_route_buses_data("500T")
                finally:
                    ntcapi_client.request_surface.reset(t)

            ext_task = asyncio.create_task(run_ext())
            pwa_task = asyncio.create_task(run_pwa())
            await started.wait()
            await asyncio.sleep(0.02)
            release.set()

            with pytest.raises(ntcapi_client.ExternalNtcApiBudgetError):
                await ext_task
            pwa_res = await pwa_task
            assert len(pwa_res) == 1
            assert pwa_res[0].kapino == "C-500"
            soap_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_external_budget_does_not_trigger_watchdog(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        from app.services.watchdog import RingBufferLogHandler, WatchdogMonitor

        monkeypatch.setattr(settings, "ntcapi_max_per_window", 50)
        monkeypatch.setattr(settings, "external_ntcapi_max_per_window", 1)
        monkeypatch.setattr(settings, "ntcapi_min_interval", 0.0)
        monkeypatch.setattr(settings, "watchdog_error_spike_threshold", 2)
        monkeypatch.setattr(settings, "watchdog_ntcapi_throttle_threshold", 2)
        monkeypatch.setattr(settings, "watchdog_startup_grace_seconds", 9999)
        ntcapi_client._token = "tok-live"
        ntcapi_client._token_expiry = time.monotonic() + 3600

        handler = RingBufferLogHandler()
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)
        try:
            fake_session = MagicMock()
            fake_session.post = MagicMock(
                side_effect=lambda *a, **kw: AsyncMock(
                    __aenter__=AsyncMock(
                        return_value=MagicMock(
                            status=200,
                            headers={},
                            content=MagicMock(read=AsyncMock(side_effect=[b"[]", b""])),
                            get_encoding=lambda: "utf-8",
                        )
                    ),
                    __aexit__=AsyncMock(return_value=None),
                )
            )
            tok = ntcapi_client.request_surface.set("external")
            try:
                for _ in range(5):
                    with pytest.raises(ntcapi_client.ExternalNtcApiBudgetError):
                        await ntcapi_client.get_route_metadata("500T", fake_session)
            finally:
                ntcapi_client.request_surface.reset(tok)

            monitor = WatchdogMonitor(handler)
            fake_app = SimpleNamespace(state=SimpleNamespace(start_time=time.time(), bg_tasks={}))
            incidents, _ = monitor.collect_incidents(fake_app)
            assert "errors:spike" not in incidents
            assert "ntcapi:rate_limit" not in incidents
            assert "ntcapi:cooldown" not in incidents
        finally:
            root_logger.removeHandler(handler)

    def test_policy_requires_multiple_independent_grace_signals(self, tmp_path: Path) -> None:
        # UA-only without network/country constraint rejected
        ua_only = tmp_path / "ua_only.json"
        ua_only.write_text(
            json.dumps(
                {
                    "version": 1,
                    "legacy_grace_rules": [
                        {
                            "id": "ua-only",
                            "expires_at": "2027-01-01T00:00:00Z",
                            "user_agent_exact": "Widget/1.0",
                            "rpm": 10,
                            "distinct_routes_5m": 5,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Invalid external policy"):
            external_policy.load_external_policy_file(str(ua_only))

        # CIDR-only without UA or route/path scope rejected
        cidr_only = tmp_path / "cidr_only.json"
        cidr_only.write_text(
            json.dumps(
                {
                    "version": 1,
                    "legacy_grace_rules": [
                        {
                            "id": "cidr-only",
                            "expires_at": "2027-01-01T00:00:00Z",
                            "allowed_cidrs": ["198.51.100.0/24"],
                            "rpm": 10,
                            "distinct_routes_5m": 5,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Invalid external policy"):
            external_policy.load_external_policy_file(str(cidr_only))

        # CIDR + allowed_routes (for UA-less narrow consumer) accepted
        cidr_and_routes = tmp_path / "cidr_routes.json"
        cidr_and_routes.write_text(
            json.dumps(
                {
                    "version": 1,
                    "legacy_grace_rules": [
                        {
                            "id": "scoped-worker",
                            "expires_at": "2027-01-01T00:00:00Z",
                            "allowed_cidrs": ["198.51.100.0/24"],
                            "allowed_routes": ["25A", "25Y"],
                            "rpm": 6,
                            "distinct_routes_5m": 2,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        pol = external_policy.load_external_policy_file(str(cidr_and_routes))
        assert pol.loaded_ok is True

    def test_mcp_search_stops_uniform_schema_and_external_batch_route_cardinality(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "enable_mcp", True)
        monkeypatch.setattr(settings, "enable_external_api_surface", True)
        monkeypatch.setattr(settings, "require_pwa_client_header", True)
        monkeypatch.setattr(settings, "internal_api_token", "pwa-tok")
        external_policy.set_external_policy_for_tests(
            _make_policy(key_rpm=30, key_distinct=2, key_allow_rest=True, key_allow_mcp=True)
        )
        client = TestClient(app)

        # Upstream fallback for search_stops must normalize dcode/name -> stop_code/stop_name
        with (
            patch("app.deps.has_stop_search_index", return_value=False),
            patch("app.services.stop_cache.search_stops", return_value=[]),
            patch(
                "app.routers.stops.search_stops_data",
                AsyncMock(
                    return_value=[
                        {
                            "dcode": "301341",
                            "name": "4.LEVENT METRO",
                            "district": "Şişli",
                            "direction": "MASLAK",
                            "latitude": 41.0842,
                            "longitude": 29.0073,
                        }
                    ]
                ),
            ),
        ):
            r = client.post(
                "/mcp",
                headers={"Content-Type": "application/json", "CF-IPCountry": "TR"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "search_stops", "arguments": {"query": "levent"}},
                },
            )
            assert r.status_code == 200
            body = json.loads(r.json()["result"]["content"][0]["text"])
            assert body["stops"][0]["stop_code"] == "301341"
            assert body["stops"][0]["stop_name"] == "4.LEVENT METRO"
            assert "dcode" not in body["stops"][0]

        # External REST batch announcements enforces atomic distinct-route cardinality (limit=2)
        key_hdr = {"X-API-Key": "valid-partner-secret", "CF-Connecting-IP": "198.51.100.33"}
        with patch("app.routers.routes.fetch_filtered_announcements", AsyncMock(return_value=[])):
            # 3 routes at once > distinct_routes_5m=2 -> 429 atomically (must not admit partial 2)
            assert (
                client.get(
                    "/v1/routes/announcements/batch?routes=500T,14M,E-10", headers=key_hdr
                ).status_code
                == 429
            )
            # Subsequent 2-route batch succeeds because rejected batch was atomic
            assert (
                client.get(
                    "/v1/routes/announcements/batch?routes=500T,14M", headers=key_hdr
                ).status_code
                == 200
            )
            # 3rd distinct route via schedule now hits 429
            assert client.get("/v1/routes/E-10/schedule", headers=key_hdr).status_code == 429

        # HEAD on discovery endpoints works cleanly
        assert client.head("/llms.txt").status_code == 200
        assert client.head("/v1/policy").status_code == 200
        assert client.head("/").status_code == 200
