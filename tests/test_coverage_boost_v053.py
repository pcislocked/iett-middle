"""Focused, network-free coverage for the v0.5.3 MCP and edge services."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aioresponses import aioresponses
from starlette.requests import Request

from app import deps
from app.config import settings
from app.routers import mcp as mcp_router
from app.services import arac_client, betterstack_ips, external_policy, iett_scraper, ntcapi_client
from app.services.mobiett_client import MobiettApiError, MobiettClient
from app.services.normalizers import positions
from app.services.ntcapi_client import ExternalNtcApiBudgetError, NtcApiError
from app.services.telegram_reporter import TelegramReporter, build_log_bundle_zip, redact_secrets

MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-11-25",
}


def _payload(result: dict) -> dict:
    return json.loads(result["content"][0]["text"])


async def _tool(
    name: str,
    args: dict | None = None,
    *,
    principal: external_policy.ExternalPrincipal | None = None,
) -> dict:
    return await mcp_router._execute_tool(
        name,
        args or {},
        principal=principal,
        client_ip="198.51.100.10",
        country="TR",
    )


def test_mcp_helpers_cover_normalization_and_validation_edges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert mcp_router._classify_ua_family("") == "unknown"
    assert mcp_router._classify_ua_family("Gemini/1") == "gemini"
    assert mcp_router._classify_ua_family("Claude") == "claude"
    assert mcp_router._classify_ua_family("ChatGPT") == "chatgpt"
    assert mcp_router._classify_ua_family("Cursor") == "cursor"
    assert mcp_router._classify_ua_family("GitHub Copilot vscode") == "vscode"
    assert mcp_router._classify_ua_family("modelcontextprotocol") == "mcp_sdk"
    assert mcp_router._classify_ua_family("python-httpx") == "python_http"
    assert mcp_router._classify_ua_family("node/undici") == "node_http"
    assert mcp_router._classify_ua_family("curl/8") == "curl"
    assert mcp_router._classify_ua_family("Mozilla/5.0") == "browser"
    assert mcp_router._classify_ua_family("something else") == "unknown"
    assert mcp_router._sanitize_client_name("  a/b\\c\n") == "a/bc"
    assert mcp_router._sanitize_client_name(4) == "unknown"
    assert mcp_router._sanitize_client_name("   ") == "unknown"

    assert mcp_router._accepts_json("") is True
    assert mcp_router._accepts_json("text/plain, application/json;q=0.1") is True
    assert mcp_router._accepts_json("application/json;q=0") is False
    assert mcp_router._accepts_json("application/json;q=bad") is False
    assert mcp_router._accepts_json("text/plain") is False

    def _mcp_req(origin: str | None = None) -> Request:
        headers = [(b"origin", origin.encode("utf-8"))] if origin is not None else []
        return Request({"type": "http", "method": "POST", "path": "/mcp", "headers": headers})

    assert mcp_router._validate_origin(_mcp_req()) == (None, None)
    monkeypatch.setattr(settings, "mcp_allowed_origins", "https://example.test")
    req = _mcp_req("https://example.test/")
    assert mcp_router._validate_origin(req) == ("https://example.test", None)
    denied = mcp_router._validate_origin(_mcp_req("https://evil.test"))
    assert denied[1] is not None and denied[1].status_code == 403

    assert mcp_router._parse_int_arg({}, "limit", default=2, minimum=1, maximum=3) == 2
    with pytest.raises(mcp_router._McpInputError):
        mcp_router._parse_int_arg({"limit": True}, "limit", default=2, minimum=1, maximum=3)
    with pytest.raises(mcp_router._McpInputError):
        mcp_router._parse_float_arg(
            {"lat": float("inf")}, "lat", default=None, minimum=-90, maximum=90
        )
    assert mcp_router._parse_route_code(" 14m ") == "14M"
    with pytest.raises(mcp_router._McpInputError):
        mcp_router._parse_route_code("x" * 21)
    with pytest.raises(mcp_router._McpInputError):
        mcp_router._parse_stop_code("123")
    assert mcp_router._dump_item(SimpleNamespace(model_dump=lambda: {"x": 1})) == {"x": 1}
    assert mcp_router._dump_item("value") == {"value": "value"}
    with pytest.raises(mcp_router._McpInputError):
        mcp_router._reject_unexpected_args({"extra": 1}, frozenset())
    assert mcp_router._enrich_arrival({"kapino": " A1 ", "route_code": "14M"})["live_url"].endswith(
        "/A1"
    )
    assert mcp_router._enrich_bus({"kapino": ""}) == {"kapino": ""}
    assert (
        mcp_router._normalize_mcp_stop({"dcode": "301341", "distance_m": 160.25})["walk_minutes"]
        == 2
    )
    assert "distance_m" not in mcp_router._normalize_mcp_stop({"distance_m": float("nan")})
    assert mcp_router._mcp_cors_headers(None)["Cache-Control"] == "no-store"
    assert mcp_router._mcp_cors_headers("https://x")["Vary"] == "Origin"
    assert mcp_router._tool_error_result("x")["isError"] is True
    huge = mcp_router._serialize_bounded_tool_payload({"values": ["x" * 10000] * 100})
    assert json.loads(huge)["truncated"] is True


@pytest.mark.asyncio
async def test_mcp_basic_tools_and_upstream_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps, "has_stop_search_index", lambda: True)
    monkeypatch.setattr(
        deps, "search_stops_in_memory", lambda q, limit: [{"dcode": "301341", "name": q}]
    )
    result = await _tool("search_stops", {"query": "kad"})
    assert _payload(result)["stops"][0]["stop_code"] == "301341"

    monkeypatch.setattr(deps, "has_stop_search_index", lambda: False)
    with patch.object(
        mcp_router.stop_cache, "search_stops", return_value=[{"stop_code": "401031"}]
    ):
        assert _payload(await _tool("search_stops", {"query": "kad"}))["count"] == 1
    with (
        patch.object(mcp_router.stop_cache, "search_stops", return_value=[]),
        patch.object(
            mcp_router.stops_router,
            "search_stops_data",
            new=AsyncMock(return_value=[{"dcode": "501001"}]),
        ),
    ):
        assert (
            _payload(await _tool("search_stops", {"query": "kad", "limit": 1}))["stops"][0][
                "stop_code"
            ]
            == "501001"
        )
    assert (await _tool("search_stops", {"query": ""}))["isError"] is True

    with patch.object(
        mcp_router.stops_router,
        "fetch_nearby_stops_data",
        new=AsyncMock(return_value=[{"stop_code": "301341", "distance_m": 80}]),
    ) as nearby:
        body = _payload(
            await _tool("get_nearby_stops", {"lat": 41, "lon": 29, "radius_m": 100, "limit": 1})
        )
        assert body["stops"][0]["walk_minutes"] == 1
        nearby.assert_awaited_once()
    with patch.object(
        mcp_router.stops_router,
        "fetch_stop_arrivals_data",
        new=AsyncMock(return_value=[{"kapino": "A1", "route_code": "14M"}]),
    ):
        body = _payload(
            await _tool("get_stop_arrivals", {"stop_code": "301341", "via_stop_code": "401031"})
        )
        assert body["arrivals"][0]["route_live_url"].endswith("/14M")

    with patch.object(
        mcp_router.routes_router,
        "search_routes_data",
        new=AsyncMock(return_value=[{"hat_kodu": "34G"}]),
    ):
        assert _payload(await _tool("search_routes", {"query": "34"}))["routes"][0]["metrobus_url"]
    with patch.object(
        mcp_router.traffic_router,
        "fetch_traffic_index_data",
        new=AsyncMock(return_value={"index": 42}),
    ):
        assert _payload(await _tool("get_traffic_index")) == {"index": 42}


@pytest.mark.asyncio
async def test_mcp_route_tools_filters_admission_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(deps, "check_routes_cardinality", lambda *args, **kwargs: True)
    with patch.object(
        mcp_router.routes_router,
        "fetch_route_buses_data",
        new=AsyncMock(return_value=[{"kapino": "A1"}]),
    ):
        assert _payload(await _tool("get_route_buses", {"route_code": "14m"}))["buses"][0][
            "live_url"
        ].endswith("/A1")
    rows = [
        {"day_type": "H", "direction": "G", "departure_time": "08:00"},
        {"day_type": "C", "direction": "D", "departure_time": "09:00"},
    ]
    with patch.object(
        mcp_router.routes_router, "fetch_route_schedule_data", new=AsyncMock(return_value=rows)
    ):
        assert (
            _payload(
                await _tool(
                    "get_route_schedule", {"route_code": "14M", "day_type": "h", "direction": "g"}
                )
            )["total_matching"]
            == 1
        )
    assert (await _tool("get_route_schedule", {"route_code": "14M", "day_type": 1}))[
        "isError"
    ] is True
    assert (await _tool("get_route_schedule", {"route_code": "14M", "direction": "x" * 11}))[
        "isError"
    ] is True

    principal = external_policy.ExternalPrincipal(
        principal_id="p",
        auth_mode="api_key",
        rule_id="p",
        rpm=10,
        distinct_routes_5m=2,
        allowed_routes=frozenset({"25A"}),
        allowed_paths=frozenset(),
        allow_rest=True,
        allow_mcp=True,
        allow_foreign_mcp=False,
    )
    denied = await _tool("get_route_buses", {"route_code": "14M"}, principal=principal)
    assert denied["isError"] is True
    monkeypatch.setattr(deps, "check_routes_cardinality", lambda *args, **kwargs: False)
    assert (await _tool("get_route_buses", {"route_code": "25A"}))["isError"] is True
    monkeypatch.setattr(deps, "check_routes_cardinality", lambda *args, **kwargs: True)

    with patch.object(
        mcp_router.routes_router,
        "fetch_route_announcements_data",
        new=AsyncMock(return_value=[{"title": "route"}]),
    ):
        assert _payload(await _tool("get_announcements", {"route_code": "25A"}))["scope"] == "route"
    with patch.object(
        mcp_router.stops_router,
        "fetch_stop_announcements_data",
        new=AsyncMock(return_value=[{"title": "stop"}]),
    ):
        assert (
            _payload(await _tool("get_announcements", {"stop_code": "301341"}))["scope"] == "stop"
        )
    with patch.object(
        mcp_router, "cache_get_stale_ok", new=AsyncMock(return_value=[{"title": "global"}])
    ):
        assert _payload(await _tool("get_announcements"))["scope"] == "global"
    assert (await _tool("get_announcements", {"route_code": "14M", "stop_code": "301341"}))[
        "isError"
    ] is True
    assert (await _tool("unknown", {}))["isError"] is True


@pytest.mark.asyncio
async def test_mcp_composite_tools_cover_degraded_and_query_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(deps, "check_routes_cardinality", lambda *args, **kwargs: True)
    with (
        patch.object(
            mcp_router.stops_router,
            "fetch_nearby_stops_data",
            new=AsyncMock(return_value=[{"stop_code": "301341"}]),
        ),
        patch.object(
            mcp_router.stops_router,
            "fetch_stop_arrivals_data",
            new=AsyncMock(side_effect=RuntimeError("arrivals down")),
        ),
        patch.object(
            mcp_router.stops_router,
            "fetch_stop_announcements_data",
            new=AsyncMock(side_effect=RuntimeError("announcements down")),
        ),
    ):
        body = _payload(
            await _tool(
                "get_nearby_departures", {"lat": 41, "lon": 29, "include_announcements": True}
            )
        )
        assert body["stops"][0]["arrivals_error"] == "RuntimeError"
        assert body["stops"][0]["announcements"] == []

    with patch.object(
        mcp_router.stops_router,
        "fetch_nearby_stops_data",
        new=AsyncMock(return_value=[{"stop_code": "301341"}]),
    ):
        with patch.object(
            mcp_router.stops_router,
            "fetch_stop_arrivals_data",
            new=AsyncMock(side_effect=ExternalNtcApiBudgetError("cap")),
        ):
            with pytest.raises(ExternalNtcApiBudgetError):
                await _tool("get_nearby_departures", {"lat": 41, "lon": 29})

    monkeypatch.setattr(deps, "has_stop_search_index", lambda: True)
    monkeypatch.setattr(deps, "search_stops_in_memory", lambda q, limit: [{"stop_code": "301341"}])
    monkeypatch.setattr(
        deps, "get_stop_info_by_code", lambda code: {"stop_code": code, "stop_name": "Known"}
    )
    with (
        patch.object(
            mcp_router.stops_router, "fetch_stop_arrivals_data", new=AsyncMock(return_value=[])
        ),
        patch.object(
            mcp_router.stops_router, "fetch_stop_announcements_data", new=AsyncMock(return_value=[])
        ),
    ):
        body = _payload(await _tool("get_stop_overview", {"query": "kad"}))
        assert body["count"] == 1
    assert (await _tool("get_stop_overview", {}))["isError"] is True
    assert (await _tool("get_stop_overview", {"stop_codes": []}))["isError"] is True

    monkeypatch.setattr(deps, "get_stop_info_by_code", lambda code: None)
    with (
        patch.object(
            mcp_router.stops_router,
            "fetch_stop_detail_data",
            new=AsyncMock(side_effect=RuntimeError("detail")),
        ),
        patch.object(
            mcp_router.stops_router,
            "fetch_stop_arrivals_data",
            new=AsyncMock(side_effect=RuntimeError("arrivals")),
        ),
        patch.object(
            mcp_router.stops_router,
            "fetch_stop_announcements_data",
            new=AsyncMock(side_effect=RuntimeError("anns")),
        ),
    ):
        body = _payload(
            await _tool(
                "get_stop_overview", {"stop_codes": ["301341"], "include_announcements": True}
            )
        )
        assert body["stops"][0]["arrivals_error"] == "RuntimeError"
        assert body["stops"][0]["announcements"] == []

    with (
        patch.object(
            mcp_router.routes_router, "get_route_metadata", new=AsyncMock(return_value=[])
        ),
        patch.object(
            mcp_router.routes_router,
            "fetch_route_buses_data",
            new=AsyncMock(side_effect=RuntimeError("buses")),
        ),
        patch.object(
            mcp_router.routes_router,
            "fetch_route_schedule_data",
            new=AsyncMock(side_effect=RuntimeError("schedule")),
        ),
        patch.object(
            mcp_router.routes_router,
            "fetch_route_announcements_data",
            new=AsyncMock(side_effect=RuntimeError("anns")),
        ),
    ):
        body = _payload(await _tool("get_route_overview", {"route_code": "14M"}))
        assert body["buses_error"] == "RuntimeError"
        assert body["schedule_error"] == "RuntimeError"
    with (
        patch.object(
            mcp_router.routes_router,
            "get_route_metadata",
            new=AsyncMock(return_value=[{"full_name": "Test"}]),
        ),
        patch.object(
            mcp_router.routes_router, "fetch_route_buses_data", new=AsyncMock(return_value=[])
        ),
        patch.object(
            mcp_router.routes_router, "fetch_route_schedule_data", new=AsyncMock(return_value=[])
        ),
        patch.object(
            mcp_router.routes_router,
            "fetch_route_announcements_data",
            new=AsyncMock(return_value=[]),
        ),
    ):
        body = _payload(
            await _tool("get_route_overview", {"route_code": "14M", "next_departures": 1})
        )
        assert body["route_name"] == "Test"


def test_mcp_transport_validation_and_methods(client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "enable_mcp", True)
    monkeypatch.setattr(settings, "mcp_allowed_origins", "https://allowed.test")
    with patch("app.routers.mcp.external_policy.resolve_external_auth", return_value=(None, None)):
        assert client.post("/mcp", content=b"{}").status_code == 415
        assert (
            client.post(
                "/mcp", headers={**MCP_HEADERS, "Accept": "text/plain"}, json={}
            ).status_code
            == 406
        )
        bad = client.post("/mcp", headers=MCP_HEADERS, content=b"{")
        assert bad.status_code == 400 and bad.json()["error"]["code"] == -32700
        batch = client.post("/mcp", headers=MCP_HEADERS, json=[])
        assert batch.json()["error"]["code"] == -32600
        invalid = client.post(
            "/mcp", headers=MCP_HEADERS, json={"jsonrpc": "1.0", "method": "ping", "id": 1}
        )
        assert invalid.json()["error"]["code"] == -32600
        params = client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={"jsonrpc": "2.0", "method": "ping", "id": 1, "params": []},
        )
        assert params.json()["error"]["code"] == -32602
        assert (
            client.post(
                "/mcp", headers=MCP_HEADERS, json={"jsonrpc": "2.0", "method": "ping", "id": 1}
            ).json()["result"]
            == {}
        )
        assert (
            client.post(
                "/mcp", headers=MCP_HEADERS, json={"jsonrpc": "2.0", "method": "nope", "id": 1}
            ).json()["error"]["code"]
            == -32601
        )
        assert client.get("/mcp").status_code == 405
        assert client.options("/mcp").status_code == 403
        assert client.options("/mcp", headers={"Origin": "https://allowed.test"}).status_code == 204


@pytest.mark.asyncio
async def test_mobiett_client_and_ntcapi_edge_fallbacks() -> None:
    MobiettClient._hat_id_cache.clear()
    client = MobiettClient(MagicMock())
    with patch.object(
        ntcapi_client, "_ensure_token", new=AsyncMock(side_effect=NtcApiError("bad"))
    ):
        with pytest.raises(MobiettApiError):
            await client._ensure_token()
    with patch.object(
        ntcapi_client, "_call_service", new=AsyncMock(side_effect=NtcApiError("bad"))
    ):
        with pytest.raises(MobiettApiError):
            await client._post_service("x")
    with patch.object(client, "_post_service", new=AsyncMock(return_value=[{"HAT_ID": "7"}])):
        assert await client.get_hat_id(" 14m ") == 7
    MobiettClient._hat_id_cache.clear()
    with patch.object(
        client, "_post_service", new=AsyncMock(return_value={"1234": {"duyuru": "bad"}})
    ):
        assert await client.get_stop_announcements("1234") == []
    with patch.object(
        client, "_post_service", new=AsyncMock(return_value={"1234": {"duyuru": [{"x": 1}]}})
    ):
        assert await client.get_stop_announcements("1234") == [{"x": 1}]
    with patch.object(client, "get_hat_id", new=AsyncMock(return_value=None)):
        assert await client.get_live_fleet("14M") == []
    with (
        patch.object(client, "get_hat_id", new=AsyncMock(return_value=7)),
        patch.object(client, "_post_service", new=AsyncMock(return_value={})),
    ):
        assert await client.get_live_fleet("14M") == []
    with patch.object(client, "_post_service", new=AsyncMock(return_value={})):
        assert await client.get_stop_detail("301341") is None


@pytest.mark.asyncio
async def test_ntcapi_bus_location_and_route_stops_are_isolated_and_normalized() -> None:
    session = MagicMock()
    calls: list[dict] = []

    async def fake_call(_session: object, _alias: str, payload: dict) -> list[dict]:
        calls.append(payload)
        if "KAPINUMARASI" in next(iter(payload), ""):
            if payload[next(iter(payload))] == "M-1":
                return []
            return [{"K_ARAC_KAPINUMARASI": "M1", "K_ARAC_PLAKA": "34AA1"}]
        return [
            {
                "GUZERGAH_GUZERGAH_KODU": "14M_G_D0",
                "DURAK_DURAK_KODU": "301341",
                "DURAK_ID": 4,
                "GUZERGAH_SEGMENT_SIRA": 2,
                "DURAK_ADI": "Test",
                "DURAK_GEOLOC": {"x": 29.0, "y": 41.0},
                "ILCELER_ILCEADI": "Kadıköy",
            },
            {
                "GUZERGAH_GUZERGAH_KODU": "14M_G_D0",
                "DURAK_DURAK_KODU": "301341",
                "DURAK_ID": 4,
                "GUZERGAH_SEGMENT_SIRA": 2,
            },
        ]

    with patch.object(ntcapi_client, "_call_service", new=fake_call):
        location = await ntcapi_client.get_bus_location("M-1", session)
        stops = await ntcapi_client.get_route_stops("14M", "G", session)
    assert location is not None and location["kapino"] == "M-1"
    assert len(stops) == 1 and stops[0]["direction_letter"] == "G"
    assert calls[0]["AKYOLBILYENI.K_ARAC.KAPINUMARASI"] == "M-1"


def test_positions_invalid_values_and_telegram_redaction() -> None:
    fleet = positions.from_iett_soap_fleet(
        {"KapiNo": "A1", "Enlem": "bad", "Boylam": None, "Hiz": "x"}
    )
    assert fleet["kapino"] == "A-1" and fleet["lat"] is None and fleet["speed_kmh"] is None
    route = positions.from_iett_soap_route_fleet({"kapino": None, "enlem": "bad", "boylam": "bad"})
    assert route["kapino"] == "" and route["nearest_stop_code"] is None
    assert (
        redact_secrets("token=abcde Bearer abcdefgh", ["abcde"])
        == "token=[REDACTED]] Bearer [REDACTED]fgh"
    )
    bundle = build_log_bundle_zip(["secret=abcde"], {"token": "abcde"}, ["abcde"])
    assert bundle[:2] == b"PK"


def test_arac_and_scraper_helper_edges() -> None:
    assert arac_client._clip("abcdef", 3) == "abc...<truncated>"
    assert arac_client._to_int("bad") is None
    assert arac_client._direction_letter_from_route_code("14M_G_D0") == "G"
    assert arac_client._direction_letter_from_route_code("14M") is None
    assert arac_client._extract_error_message("<html>bad</html>") is None
    assert arac_client._extract_error_message({"detail": "failed"}) == "failed"
    assert arac_client.solve_captcha_image("not-base64") is None
    position = arac_client.AracClient.normalize_bus_position(
        {"vehicleDoorCode": "M100", "fullCapacity": "bad"}
    )
    assert position.kapino == "M-100" and position.full_capacity is None
    assert len(arac_client.AracClient.normalize_missions([{"lineCode": "14M"}, "bad"])) == 1

    html = """
    <table class='line-table'><th class='routedetailstartend'>Kadıköy Kalkış</th>
      <tbody><tr><td>06:10 (-1)</td><td>08:00</td><td></td></tr></tbody>
    </table>
    """
    notes = iett_scraper._parse_footnotes_html(html)
    assert notes["KADIKÖY KALKIŞ"]["H"]["06:10"] == "-1"
    assert (
        iett_scraper.match_footnote(
            notes, [{"direction": 0, "direction_name": "Kadıköy - Üsküdar"}], "G", "H", "06:10"
        )
        == "-1"
    )
    assert iett_scraper.match_footnote(notes, [], "G", "H", "06:10") is None
    announcement = iett_scraper._parse_official_announcements_html(
        '<input id="totalItems" value="bad"><a class="mini-news-row" href="relative"><span class="info">Title</span></a>',
        2,
    )
    assert announcement["items"][0]["url"].endswith("/relative")


def test_betterstack_allowlist_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    assert betterstack_ips._parse_ip("[::1]:443") == betterstack_ips.ipaddress.ip_address("::1")
    assert betterstack_ips._parse_ip("192.0.2.1:443") == betterstack_ips.ipaddress.ip_address(
        "192.0.2.1"
    )
    assert betterstack_ips.parse_ips_by_cluster({"one": ["192.0.2.1", "bad"], "two": "bad"})
    betterstack_ips.reset_allowlist_for_tests(frozenset())
    assert betterstack_ips.is_betterstack_ip("bad") is False
    monkeypatch.setattr(settings, "health_restrict_ips", True)
    monkeypatch.setattr(settings, "health_allow_private_ips", True)
    assert betterstack_ips.is_health_client_allowed("127.0.0.1") is True
    assert betterstack_ips.is_health_client_allowed("8.8.8.8") is False
    betterstack_ips.reset_allowlist_for_tests()


@pytest.mark.asyncio
async def test_betterstack_refresh_uses_mocked_http_and_keeps_seed_on_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import aiohttp

    url = "https://betterstack.test/ips.json"
    monkeypatch.setattr(settings, "betterstack_ips_url", url)
    async with aiohttp.ClientSession() as session:
        with aioresponses() as mocked:
            mocked.get(url, status=503)
            assert await betterstack_ips.refresh_betterstack_ips(session) is False
        with aioresponses() as mocked:
            mocked.get(url, payload={"eu": ["203.0.113.7"]})
            assert await betterstack_ips.refresh_betterstack_ips(session) is True
    assert betterstack_ips.is_betterstack_ip("203.0.113.7") is True
    betterstack_ips.reset_allowlist_for_tests()


@pytest.mark.asyncio
async def test_telegram_reporter_disabled_http_failure_and_document_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reporter = TelegramReporter()
    monkeypatch.setattr(settings, "enable_telegram_reporter", False)
    assert await reporter.send_alert(title="x", body="y") is False
    monkeypatch.setattr(settings, "enable_telegram_reporter", True)
    monkeypatch.setattr(settings, "telegram_bot_token", "123456:ABCDEFGHIJKLMNOPQRSTUVWX")
    monkeypatch.setattr(settings, "telegram_chat_id", "12345")
    bad_resp = MagicMock(status=500)
    bad_resp.__aenter__ = AsyncMock(return_value=bad_resp)
    bad_resp.__aexit__ = AsyncMock(return_value=None)
    session = MagicMock()
    session.post.return_value = bad_resp
    assert await reporter.send_alert(title="x", body="y", session=session) is False

    ok_resp = MagicMock(status=200)
    ok_resp.__aenter__ = AsyncMock(return_value=ok_resp)
    ok_resp.__aexit__ = AsyncMock(return_value=None)
    fail_doc = MagicMock(side_effect=[ok_resp, RuntimeError("upload")])
    session.post = fail_doc
    monkeypatch.setattr(settings, "watchdog_attach_logs_on_critical", True)
    assert (
        await reporter.send_alert(
            title="x", body="y", severity="critical", session=session, log_lines=["a"]
        )
        is True
    )
