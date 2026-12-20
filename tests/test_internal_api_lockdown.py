"""Tests for v0.5.0.1 internal API lockdown, Better Stack dynamic health IP allowlist, and NTCAPI/scraper proxy fallback."""

from __future__ import annotations

import ipaddress
import json
from typing import Any
from unittest.mock import MagicMock

import aiohttp
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.services import betterstack_ips, iett_scraper, ntcapi_client
from app.services.soap_router import ntcapi_router, scraper_router, soap_router


class TestInternalApiLockdown:
    def test_v1_rejects_missing_header_navigate_cross_site_and_bad_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "require_pwa_client_header", True)
        monkeypatch.setattr(settings, "internal_api_token", "secret-proxy-token")
        client = TestClient(app)

        # Missing both headers -> 403
        assert client.get("/v1/time").status_code == 403

        # Wrong internal token -> 403
        assert (
            client.get(
                "/v1/time",
                headers={"X-IETT-Client": "iett-pwa", "X-IETT-Internal-Token": "wrong"},
            ).status_code
            == 403
        )

        # Valid token, missing PWA header -> 403
        assert (
            client.get(
                "/v1/time", headers={"X-IETT-Internal-Token": "secret-proxy-token"}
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
        # Non-canonical IPv6 form matches canonical parsed IPv6 address
        assert betterstack_ips.is_betterstack_ip("2a01:04f8:c013:3a76:0000:0000:0000:0001") is True
        assert betterstack_ips.is_betterstack_ip("198.51.100.77") is True
        assert betterstack_ips.is_betterstack_ip("203.0.113.9") is False

        # Transient upstream failure must retain previously loaded live IPs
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
            # Better Stack IPv4 & IPv6 allowed WITHOUT X-IETT-Client header
            assert client.get(path, headers={"CF-Connecting-IP": "91.98.38.26"}).status_code == 200
            assert (
                client.get(path, headers={"CF-Connecting-IP": "2a01:4f8:c013:3a76::1"}).status_code
                == 200
            )
            # Internal Docker / Tailscale / localhost IPs allowed
            assert client.get(path, headers={"CF-Connecting-IP": "127.0.0.1"}).status_code == 200
            assert client.get(path, headers={"CF-Connecting-IP": "172.31.0.36"}).status_code == 200
            assert client.get(path, headers={"CF-Connecting-IP": "100.96.2.1"}).status_code == 200
            # Arbitrary public scraper IP rejected EVEN WITH spoofed X-IETT-Client header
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


class TestNtcapiAndScraperProxyFallback:
    @pytest.mark.asyncio
    async def test_ntcapi_falls_back_to_healthy_tr_proxy_on_direct_ban(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            settings,
            "soap_proxy_urls",
            "http://100.96.3.1:41888,http://10.147.20.49:8888",
        )
        monkeypatch.setattr(settings, "soap_proxy_min_interval", 0.0)
        ntcapi_router._direct_healthy = True
        ntcapi_router._last_direct_failure = 0.0
        soap_router._endpoints.clear()
        ntcapi_client._token = None
        ntcapi_client._token_expiry = 0.0

        seen_calls: list[tuple[str, str | None, str | None]] = []

        class _FakeResp:
            def __init__(self, status: int, body: bytes) -> None:
                self.status = status
                self._buf = [body]
                self.headers: dict[str, str] = {}
                self.request_info = MagicMock()
                self.history = ()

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

        def fake_post(
            url: str,
            *,
            json: Any = None,
            data: Any = None,
            headers: Any = None,
            timeout: Any = None,
            proxy: str | None = None,
        ):
            ua = headers.get("User-Agent") if isinstance(headers, dict) else None
            seen_calls.append((url, proxy, ua))
            if proxy is None:
                # Simulate ams01 direct IP ban timeout
                raise TimeoutError("SYN-SENT timeout")
            if proxy == "http://100.96.3.1:41888":
                raise aiohttp.ClientConnectionError("decommissioned proxy")
            if "oauth2/v2/auth" in url:
                return _FakeResp(200, b'{"access_token":"tok-123","expires_in":3600}')
            return _FakeResp(200, b'[{"hatkodu":"500T","dakika":"3"}]')

        fake_session = MagicMock()
        fake_session.post = MagicMock(side_effect=fake_post)

        result = await ntcapi_client.get_stop_arrivals("10001", fake_session)
        assert result == [{"hatkodu": "500T", "dakika": "3"}]
        assert ntcapi_router.is_direct_healthy is False
        # Dead proxy marked degraded; healthy TR proxy succeeded and preserved okhttp User-Agent
        assert soap_router.get_endpoint("http://100.96.3.1:41888").is_healthy is False
        assert soap_router.get_endpoint("http://10.147.20.49:8888").is_healthy is True
        assert any(
            proxy == "http://10.147.20.49:8888" and ua == "okhttp/5.0.0-alpha.11"
            for _, proxy, ua in seen_calls
        )

    @pytest.mark.asyncio
    async def test_iett_scraper_falls_back_to_proxy_on_direct_block(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "soap_proxy_urls", "http://10.147.20.49:8888")
        monkeypatch.setattr(settings, "soap_proxy_min_interval", 0.0)
        scraper_router._direct_healthy = True
        scraper_router._last_direct_failure = 0.0
        soap_router._endpoints.clear()

        class _FakeResp:
            def __init__(self, status: int, body: bytes) -> None:
                self.status = status
                self._buf = [body]
                self.headers: dict[str, str] = {}
                self.request_info = MagicMock()
                self.history = ()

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

        html = (
            b'<input id="totalItems" value="1">'
            b'<a class="mini-news-row" href="/tr/Announcement/777">'
            b'<span class="date">20.12.2026</span>'
            b'<span class="info">Proxy Recovered Notice</span>'
            b"</a>"
        )

        def fake_post(
            url: str,
            *,
            data: Any = None,
            headers: Any = None,
            timeout: Any = None,
            proxy: str | None = None,
        ):
            if proxy is None:
                return _FakeResp(403, b"Forbidden")
            return _FakeResp(200, html)

        fake_session = MagicMock()
        fake_session.post = MagicMock(side_effect=fake_post)

        res = await iett_scraper.fetch_official_announcements(page=0, session=fake_session)
        assert res["total_items"] == 1
        assert res["items"][0]["id"] == "777"
        assert scraper_router.is_direct_healthy is False
