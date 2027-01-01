"""Unit tests for v0.5.3 Wave 1 telemetry, degraded envelopes, cache_info, force-refresh, and MCP."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
import yaml
from aioresponses import aioresponses
from fastapi.testclient import TestClient

import app.services.ntcapi_client as ntc_mod
from app import deps
from app.config import settings
from app.models.stop import StopDetail
from app.routers import stops as stops_router
from app.services import external_policy, ntcapi_client
from app.services.iett_client import IettApiError
from app.services.normalizers import arrivals as arr_norm

_TOKEN_URL = "https://ntcapi.iett.istanbul/oauth2/v2/auth"
_SERVICE_URL = "https://ntcapi.iett.istanbul/service"
_MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-11-25",
}


@pytest.fixture()
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    connector = aiohttp.TCPConnector(
        resolver=aiohttp.ThreadedResolver() if sys.platform == "win32" else None
    )
    s = aiohttp.ClientSession(connector=connector)
    yield s
    await s.close()


class TestArrivalTelemetryAndHarvest:
    def test_from_ntcapi_ybs_maps_v053_fields(self) -> None:
        item = {
            "hatkodu": "15TY",
            "hattip": "TOKATKÖY",
            "dakika": "4",
            "saat": "13:12",
            "kapino": "C1080",
            "son_konum": "29.0884,41.0912",
            "son_hiz": "30",
            "son_konum_saati": "13:08:57",
            "guzergah": " 15TY_D_D2886 ",
            "tahmintipi": 1,
            "stopOrder": "14",
            "usb": 1,
            "wifi": 0,
            "klima": 1,
            "engelli": 1,
            "bisiklet": 1,
        }
        res = arr_norm.from_ntcapi_ybs(item)
        assert res["route_variant"] == "15TY_D_D2886"
        assert res["prediction_type"] == "live"
        assert res["stop_order"] == 14
        assert res["amenities"]["bicycle"] is True

        sched = arr_norm.from_ntcapi_ybs(
            {**item, "tahmintipi": "0", "bisiklet": "0", "guzergah": ""}
        )
        assert sched["prediction_type"] == "scheduled"
        assert sched["amenities"]["bicycle"] is False
        assert sched["route_variant"] is None

        unknown = arr_norm.from_ntcapi_ybs(
            {**item, "tahmintipi": 9, "stopOrder": "bad", "bisiklet": None}
        )
        assert unknown["prediction_type"] is None
        assert unknown["stop_order"] is None
        assert unknown["amenities"]["bicycle"] is None

    @pytest.mark.asyncio
    async def test_harvest_propagates_bicycle_rack_to_fleet(self) -> None:
        raw_items = [
            {
                "hatkodu": "15TY",
                "hattip": "TOKATKÖY",
                "dakika": "5",
                "saat": "13:15",
                "kapino": "C-1081",
                "son_konum": "29.0884,41.0912",
                "son_hiz": "22",
                "son_konum_saati": "2026-12-25 13:10:00",
                "bisiklet": "1",
                "guzergah": "15TY_D_D2886",
                "tahmintipi": "1",
                "stopOrder": 9,
            }
        ]
        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch(
                "app.routers.stops.ntcapi_client.get_stop_arrivals",
                new=AsyncMock(return_value=raw_items),
            ),
        ):
            arrs = await stops_router.fetch_stop_arrivals_data("260211", bundle_fast=True)

        assert len(arrs) == 1
        assert arrs[0].route_variant == "15TY_D_D2886"
        assert arrs[0].prediction_type == "live"
        assert arrs[0].stop_order == 9
        assert arrs[0].amenities is not None
        assert arrs[0].amenities["bicycle"] is True

        bus, _ = deps.find_bus_in_fleet("C-1081")
        assert bus is not None
        assert bus["has_bicycle_rack"] is True


class TestNtcapiPointPassingAndHyphenToggle:
    @pytest.mark.asyncio
    async def test_point_passing_computes_local_age_in_same_clock_domain(
        self, session: aiohttp.ClientSession
    ) -> None:
        ntc_mod._token = "tok"
        ntc_mod._token_expiry = 9_999_999_999.0
        payload = [
            {
                "K_ARAC_KAPINUMARASI": "M4742",
                "ENLEM": 41.091,
                "BOYLAM": 29.088,
                "SISTEMSAATI": "2026-12-25T13:27:00.000+0000",
                "H_GOREV_D_G_GECISZAMANI": "2026-12-25T09:30:00.000+0000",
                "K_GUZERGAH_GUZERGAHKODU": "15KB_G_D0",
                "H_GOREV_DURAK_GECIS_SIRANO": 7,
            },
            {
                "K_ARAC_KAPINUMARASI": "A-100",
                "ENLEM": 41.092,
                "BOYLAM": 29.089,
                "SISTEMSAATI": "2026-12-25T13:27:00Z",
                "H_GOREV_D_G_GECISZAMANI": "2026-12-25T13:27:10Z",  # slight future clock skew -> clamp 0
                "K_GUZERGAH_GUZERGAHKODU": "15KB_D_D0",
                "H_GOREV_DURAK_GECIS_SIRANO": 2,
            },
        ]
        with aioresponses() as m:
            m.post(_SERVICE_URL, payload=payload)
            buses = await ntcapi_client.get_route_buses_ybs(497, "15KB", session)

        assert len(buses) == 2
        assert buses[0].kapino == "M-4742"
        assert buses[0].last_stop_passed_at == "2026-12-25 09:30:00"
        assert buses[0].last_stop_passed_age_s == (3 * 3600 + 57 * 60)
        assert buses[1].last_stop_passed_at == "2026-12-25 13:27:10"
        assert buses[1].last_stop_passed_age_s == 0

    @pytest.mark.asyncio
    async def test_get_bus_location_toggles_hyphen_both_directions(
        self, session: aiohttp.ClientSession
    ) -> None:
        captured: list[str] = []

        async def fake_call(
            sess: aiohttp.ClientSession, alias: str, data: dict[str, Any]
        ) -> list[dict[str, Any]]:
            q = data["AKYOLBILYENI.K_ARAC.KAPINUMARASI"]
            captured.append(q)
            if q == "M4742":
                return [
                    {
                        "K_ARAC_KAPINUMARASI": "M4742",
                        "K_ARAC_PLAKA": "34TP4323",
                        "H_OTOBUSKONUM_ENLEM": "41.09",
                        "H_OTOBUSKONUM_BOYLAM": "29.08",
                        "H_OTOBUSKONUM_HIZ": "0",
                        "H_OTOBUSKONUM_KAYITZAMANI": "2026-12-25T13:00:00",
                    }
                ]
            if q == "C-233":
                return [
                    {
                        "K_ARAC_KAPINUMARASI": "C-233",
                        "K_ARAC_PLAKA": "34HO0233",
                        "H_OTOBUSKONUM_ENLEM": "41.09",
                        "H_OTOBUSKONUM_BOYLAM": "29.08",
                        "H_OTOBUSKONUM_HIZ": "12",
                        "H_OTOBUSKONUM_KAYITZAMANI": "2026-12-25T13:00:00",
                    }
                ]
            return []

        with patch("app.services.ntcapi_client._call_service", side_effect=fake_call):
            res1 = await ntcapi_client.get_bus_location("M-4742", session)
            res2 = await ntcapi_client.get_bus_location("C233", session)

        assert captured == ["M-4742", "M4742", "C233", "C-233"]
        assert res1 is not None
        assert res1["kapino"] == "M-4742"
        assert res1["plate"] == "34 TP 4323"
        assert res2 is not None
        assert res2["kapino"] == "C-233"
        assert res2["plate"] == "34 HO 0233"


class TestStopAnnouncementsEnvelope:
    def test_bare_and_envelope_modes(self, client: TestClient) -> None:
        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch("app.routers.stops.get_routes_at_stop", new=AsyncMock(return_value=["500T"])),
            patch(
                "app.routers.routes.fetch_filtered_announcements",
                new=AsyncMock(side_effect=RuntimeError("global down")),
            ),
            patch(
                "app.services.mobiett_client.MobiettClient.get_stop_announcements",
                new=AsyncMock(return_value=[]),
            ),
        ):
            # Legacy bare call returns list + degraded header
            r_bare = client.get("/v1/stops/260211/announcements")
            assert r_bare.status_code == 200
            assert r_bare.json() == []
            assert r_bare.headers.get("X-IETT-Announcements-Degraded") == "true"

            # Envelope call returns structured JSON body
            r_env = client.get("/v1/stops/260211/announcements?envelope=true")
            assert r_env.status_code == 200
            body = r_env.json()
            assert body == {"items": [], "degraded": True, "failed_sources": ["global"]}

        # Stop source degraded while global succeeds
        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch("app.routers.stops.get_routes_at_stop", new=AsyncMock(return_value=["500T"])),
            patch(
                "app.routers.routes.fetch_filtered_announcements",
                new=AsyncMock(
                    return_value=[
                        {
                            "route_code": "500T",
                            "route_name": "TUZLA",
                            "type": "Günlük",
                            "updated_at": "09:00",
                            "message": "Çalışma var",
                        }
                    ]
                ),
            ),
            patch(
                "app.services.mobiett_client.MobiettClient.get_stop_announcements",
                new=AsyncMock(side_effect=RuntimeError("stop down")),
            ),
        ):
            r_env2 = client.get("/v1/stops/260211/announcements?envelope=true")
            assert r_env2.status_code == 200
            body2 = r_env2.json()
            assert body2["degraded"] is True
            assert body2["failed_sources"] == ["stop"]
            assert len(body2["items"]) == 1

        # Healthy envelope
        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch("app.routers.stops.get_routes_at_stop", new=AsyncMock(return_value=["500T"])),
            patch(
                "app.routers.routes.fetch_filtered_announcements", new=AsyncMock(return_value=[])
            ),
            patch(
                "app.services.mobiett_client.MobiettClient.get_stop_announcements",
                new=AsyncMock(return_value=[]),
            ),
        ):
            r_ok = client.get("/v1/stops/260211/announcements?envelope=true")
            assert r_ok.status_code == 200
            assert r_ok.json() == {"items": [], "degraded": False, "failed_sources": []}


class TestCacheInfoAndStrictForceRefresh:
    def test_route_info_cache_info_and_force_refresh_limits(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Ensure PWA-only invariant on external_policy._REST_PATH
        assert external_policy._REST_PATH.fullmatch("/v1/routes/500T/cache/refresh") is None
        assert external_policy._REST_PATH.fullmatch("/v1/stops/260211/cache/refresh") is None

        mock_iett = MagicMock()
        mock_iett.scrape_route_info = AsyncMock(
            return_value={
                "hat_kodu": "500T",
                "trip_duration_min": 120,
                "hat_tipi": "NORMAL",
                "tarife": "2 BİLETLİ",
            }
        )
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=mock_iett),
        ):
            r1 = client.get("/v1/routes/500T/info")
            assert r1.status_code == 200
            assert r1.json()["cache_info"]["source"] == "live"
            assert r1.json()["cache_info"]["refresh_cooldown_remaining_s"] == 0

            r2 = client.get("/v1/routes/500T/info")
            assert r2.status_code == 200
            assert r2.json()["cache_info"]["source"] == "memory"

        # Fast-fail 503 when ntcapi governor cooldown is active
        with patch(
            "app.routers.routes.ntcapi_client.get_governor_status",
            return_value={"cooldown_active": True},
        ):
            r_503 = client.post("/v1/routes/500T/cache/refresh")
            assert r_503.status_code == 503

        # Upstream failure returns 502 and does NOT consume entity cooldown
        deps.limiter.reset()
        failing_iett = MagicMock()
        failing_iett.scrape_route_info = AsyncMock(side_effect=IettApiError("down"))
        failing_iett.get_route_info_soap = AsyncMock(side_effect=IettApiError("down"))
        failing_iett.get_route_metadata = AsyncMock(side_effect=IettApiError("down"))
        failing_iett.get_route_stops_soap = AsyncMock(side_effect=IettApiError("down"))
        failing_iett.get_route_stops = AsyncMock(side_effect=IettApiError("down"))
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=failing_iett),
            patch(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                new=AsyncMock(side_effect=ntcapi_client.NtcApiError("down")),
            ),
            patch(
                "app.routers.routes.ntcapi_client.get_route_stops",
                new=AsyncMock(side_effect=ntcapi_client.NtcApiError("down")),
            ),
        ):
            r_502 = client.post("/v1/routes/500T/cache/refresh")
            assert r_502.status_code == 502

        # Now succeed -> refreshes & starts 5m (300s) entity cooldown
        deps.limiter.reset()
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=mock_iett),
            patch(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                new=AsyncMock(
                    return_value=[
                        {
                            "variant_code": "500T_G_D0",
                            "direction": 0,
                            "direction_name": "TUZLA - LEVENT",
                            "full_name": "0 TUZLA - LEVENT Gidiş",
                            "depar_no": 0,
                            "hat_id": 500,
                        }
                    ]
                ),
            ),
            patch(
                "app.routers.routes.ntcapi_client.get_route_stops",
                new=AsyncMock(
                    return_value=[
                        {
                            "route_code": "500T_G_D0",
                            "stop_code": "301341",
                            "stop_name": "4.LEVENT METRO",
                            "sequence": 1,
                            "lat": 41.084,
                            "lon": 29.007,
                            "district": "Şişli",
                            "direction_letter": "G",
                        }
                    ]
                ),
            ),
        ):
            r_ok = client.post("/v1/routes/500T/cache/refresh")
            assert r_ok.status_code == 200
            body = r_ok.json()
            assert body["status"] == "refreshed"
            assert body["cache_info"]["source"] == "live"
            assert 290 <= body["cache_info"]["refresh_cooldown_remaining_s"] <= 300

        # GET /info now reflects active refresh_cooldown_remaining_s > 0
        r_info_after = client.get("/v1/routes/500T/info")
        assert r_info_after.status_code == 200
        assert r_info_after.json()["cache_info"]["refresh_cooldown_remaining_s"] > 0

        # Second force-refresh for same route (even from different IP) -> 429 with retry_after_seconds
        deps.limiter.reset()
        r_cd = client.post(
            "/v1/routes/500T/cache/refresh", headers={"X-Forwarded-For": "198.51.100.77"}
        )
        assert r_cd.status_code == 429
        assert r_cd.json()["retry_after_seconds"] > 0
        assert int(r_cd.headers["Retry-After"]) == r_cd.json()["retry_after_seconds"]

    def test_stop_force_refresh_and_shared_ip_hourly_limit(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "cache_force_refresh_ip_hourly_max", 2)

        mock_stop_iett = MagicMock()
        mock_stop_iett.scrape_stop_info = AsyncMock(
            return_value={
                "dcode": "260211",
                "ilce": "Beykoz",
                "fiziki_durum": "KAPALI",
                "akilli_durak": True,
            }
        )
        mock_stop_iett.get_stop_detail = AsyncMock(
            return_value=StopDetail(
                dcode="260211",
                name="KAVACIK SAPAĞI",
                latitude=41.089,
                longitude=29.088,
                district="Beykoz",
            )
        )
        mock_stop_iett.get_routes_at_stop = AsyncMock(return_value=["15F"])

        mock_route_iett = MagicMock()
        mock_route_iett.scrape_route_info = AsyncMock(
            return_value={
                "hat_kodu": "15F",
                "trip_duration_min": 60,
                "hat_tipi": "NORMAL",
                "tarife": "STANDART",
            }
        )

        # 1st refresh: stop 260211 (IP 203.0.113.9)
        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch("app.routers.stops.IettClient", return_value=mock_stop_iett),
        ):
            r1 = client.post(
                "/v1/stops/260211/cache/refresh", headers={"X-Forwarded-For": "203.0.113.9"}
            )
            assert r1.status_code == 200
            assert r1.json()["status"] == "refreshed"

        # 2nd refresh: route 15F (same IP -> shares hourly quota!)
        deps.limiter.reset()
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=mock_route_iett),
            patch(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                new=AsyncMock(
                    return_value=[
                        {
                            "variant_code": "15F_G_D0",
                            "direction": 0,
                            "direction_name": "BEYKOZ - KADIKÖY",
                            "full_name": "0 BEYKOZ - KADIKÖY Gidiş",
                            "depar_no": 0,
                            "hat_id": 15,
                        }
                    ]
                ),
            ),
            patch(
                "app.routers.routes.ntcapi_client.get_route_stops",
                new=AsyncMock(
                    return_value=[
                        {
                            "route_code": "15F_G_D0",
                            "stop_code": "260211",
                            "stop_name": "KAVACIK SAPAĞI",
                            "sequence": 1,
                            "lat": 41.089,
                            "lon": 29.088,
                            "district": "Beykoz",
                            "direction_letter": "G",
                        }
                    ]
                ),
            ),
        ):
            r2 = client.post(
                "/v1/routes/15F/cache/refresh", headers={"X-Forwarded-For": "203.0.113.9"}
            )
            assert r2.status_code == 200

        # 3rd refresh: different stop 260212 from same IP -> blocked by shared hourly max (2)
        deps.limiter.reset()
        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch("app.routers.stops.IettClient", return_value=mock_stop_iett),
        ):
            r3 = client.post(
                "/v1/stops/260212/cache/refresh", headers={"X-Forwarded-For": "203.0.113.9"}
            )
            assert r3.status_code == 429
            assert r3.json()["retry_after_seconds"] > 0
            assert "Retry-After" in r3.headers

    def test_v0531_relaxed_rate_limit_defaults_and_3_per_min_burst(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.config import Settings
        from app.services import refresh_guard

        # Verify v0.5.3.1 defaults while PWA outbound ntcapi governor & MCP distinct caps stay untouched
        # Clear any ambient environment overrides so assertions never depend on host env state.
        for env_key in list(os.environ):
            if env_key.lower() in Settings.model_fields:
                monkeypatch.delenv(env_key, raising=False)

        expected_defaults: dict[str, object] = {
            "cache_force_refresh_cooldown_seconds": 300,
            "cache_force_refresh_ip_hourly_max": 20,
            "route_buses_distinct_limit": 60,
            "route_buses_distinct_window_seconds": 300.0,
            "external_ntcapi_max_per_window": 30,
            "external_ntcapi_max_concurrency": 2,
            "ntcapi_max_concurrency": 12,
            "ntcapi_min_interval": 0.08,
            "ntcapi_burst_size": 8,
            "ntcapi_max_per_window": 180,
            "mcp_public_distinct_routes_tr": 15,
            "mcp_public_distinct_routes_foreign": 15,
        }
        defaults: Settings = cast(Any, Settings)(_env_file=None)
        for field_name, expected in expected_defaults.items():
            assert Settings.model_fields[field_name].default == expected
            assert getattr(defaults, field_name) == expected

        # Verify 20/hour default per-IP cap in refresh_guard
        monkeypatch.setattr(settings, "cache_force_refresh_cooldown_seconds", 300)
        monkeypatch.setattr(settings, "cache_force_refresh_ip_hourly_max", 20)
        refresh_guard.reset_force_refresh_state()
        for i in range(20):
            allowed, retry_after, _msg, tok = refresh_guard.reserve_force_refresh(
                f"route:R{i}", "198.51.100.55", now_mono=1000.0 + i
            )
            assert allowed is True
            assert retry_after == 0
            refresh_guard.commit_force_refresh_reservation(
                f"route:R{i}", "198.51.100.55", tok, now_mono=1000.0 + i
            )
        allowed_21, retry_21, _msg_21, tok_21 = refresh_guard.reserve_force_refresh(
            "route:R20", "198.51.100.55", now_mono=1025.0
        )
        assert allowed_21 is False
        assert retry_21 > 0
        assert tok_21 is None
        assert refresh_guard.get_entity_cooldown_remaining("route:R0", now_mono=1000.0) == 300
        assert refresh_guard.get_entity_cooldown_remaining("route:R0", now_mono=1300.1) == 0
        refresh_guard.reset_force_refresh_state()

        # Verify 3/minute SlowAPI burst on POST /v1/routes/{hat_kodu}/cache/refresh
        deps.limiter.reset()
        with (
            patch(
                "app.routers.routes.invalidate_and_refresh_route",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "app.routers.routes.ntcapi_client.get_governor_status",
                return_value={"cooldown_active": False},
            ),
        ):
            route_statuses = [
                client.post(
                    f"/v1/routes/1{i}M/cache/refresh",
                    headers={"X-Forwarded-For": "198.51.100.61"},
                ).status_code
                for i in range(4)
            ]
        assert route_statuses == [200, 200, 200, 429]

        # Verify 3/minute SlowAPI burst on POST /v1/stops/{dcode}/cache/refresh
        deps.limiter.reset()
        with (
            patch(
                "app.routers.stops.invalidate_and_refresh_stop",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "app.routers.stops.ntcapi_client.get_governor_status",
                return_value={"cooldown_active": False},
            ),
        ):
            stop_statuses = [
                client.post(
                    f"/v1/stops/26021{i}/cache/refresh",
                    headers={"X-Forwarded-For": "198.51.100.62"},
                ).status_code
                for i in range(4)
            ]
        assert stop_statuses == [200, 200, 200, 429]

    def test_route_and_stop_refresh_share_per_ip_minute_budget(self, client: TestClient) -> None:
        deps.limiter.reset()
        with (
            patch(
                "app.routers.routes.invalidate_and_refresh_route",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "app.routers.stops.invalidate_and_refresh_stop",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "app.routers.routes.ntcapi_client.get_governor_status",
                return_value={"cooldown_active": False},
            ),
            patch(
                "app.routers.stops.ntcapi_client.get_governor_status",
                return_value={"cooldown_active": False},
            ),
        ):
            ip_a = {"X-Forwarded-For": "198.51.100.71"}
            r1 = client.post("/v1/routes/11M/cache/refresh", headers=ip_a)
            r2 = client.post("/v1/stops/260211/cache/refresh", headers=ip_a)
            r3 = client.post("/v1/routes/12M/cache/refresh", headers=ip_a)
            r4 = client.post("/v1/stops/260212/cache/refresh", headers=ip_a)

            assert [r1.status_code, r2.status_code, r3.status_code, r4.status_code] == [
                200,
                200,
                200,
                429,
            ]
            assert int(r4.headers["Retry-After"]) >= 1

            # Reverse mixed order from a second IP: stop, route, stop -> 4th route gets 429
            ip_b = {"X-Forwarded-For": "198.51.100.72"}
            s1 = client.post("/v1/stops/260213/cache/refresh", headers=ip_b)
            s2 = client.post("/v1/routes/13M/cache/refresh", headers=ip_b)
            s3 = client.post("/v1/stops/260214/cache/refresh", headers=ip_b)
            s4 = client.post("/v1/routes/14M/cache/refresh", headers=ip_b)

            assert [s1.status_code, s2.status_code, s3.status_code, s4.status_code] == [
                200,
                200,
                200,
                429,
            ]
            assert int(s4.headers["Retry-After"]) >= 1

    def test_complete_env_example_loads_with_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.config import Settings

        for env_key in list(os.environ):
            if env_key.lower() in Settings.model_fields:
                monkeypatch.delenv(env_key, raising=False)

        env_example = Path(__file__).resolve().parents[1] / ".env.example"
        raw_text = env_example.read_text(encoding="utf-8")
        assert "ARAC_BASE=" not in raw_text

        loaded: Settings = cast(Any, Settings)(_env_file=env_example)
        assert loaded.cache_force_refresh_cooldown_seconds == 300
        assert loaded.cache_force_refresh_ip_hourly_max == 20
        assert loaded.route_buses_distinct_limit == 60
        assert loaded.external_ntcapi_max_concurrency == 2
        assert loaded.external_ntcapi_max_per_window == 30
        assert loaded.ntcapi_max_concurrency == 12
        assert loaded.ntcapi_min_interval == 0.08
        assert loaded.ntcapi_burst_size == 8
        assert loaded.ntcapi_max_per_window == 180
        assert loaded.port == 8000

    def test_docker_workflow_disables_implicit_latest_for_four_part_rc_tags(self) -> None:
        workflow_path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "docker.yml"
        workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
        steps = workflow["jobs"]["merge-manifest"]["steps"]
        meta_steps = [
            step
            for step in steps
            if isinstance(step, dict)
            and str(step.get("uses", "")).startswith("docker/metadata-action@")
        ]
        assert len(meta_steps) == 1
        meta_with = meta_steps[0]["with"]

        flavor_lines = [
            line.strip() for line in str(meta_with.get("flavor", "")).splitlines() if line.strip()
        ]
        assert "latest=false" in flavor_lines

        tag_lines = [
            line.strip() for line in str(meta_with.get("tags", "")).splitlines() if line.strip()
        ]
        assert "type=raw,value=latest,enable=${{ !contains(github.ref_name, '-') }}" in tag_lines


class TestMcpRouteOverviewTotalDepartures:
    def test_total_departures_uses_deduplicated_per_minute_count(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "enable_mcp", True)
        duplicate_schedule = [
            {"day_type": "H", "direction": "G", "departure_time": "08:00"},
            {"day_type": "H", "direction": "G", "departure_time": "08:00"},  # duplicate minute
            {"day_type": "H", "direction": "G", "departure_time": "08:15"},
            {"day_type": "H", "direction": "G", "departure_time": "08:30"},
            {"day_type": "H", "direction": "G", "departure_time": "08:30"},  # duplicate minute
            {"day_type": "C", "direction": "G", "departure_time": "09:00"},  # wrong day_type
        ]
        with (
            patch("app.routers.routes.get_route_metadata", new=AsyncMock(return_value=[])),
            patch("app.routers.routes.fetch_route_buses_data", new=AsyncMock(return_value=[])),
            patch(
                "app.routers.mcp.current_istanbul_day_and_minutes",
                return_value=("H", 470, "07:50"),
            ),
            patch(
                "app.routers.routes.fetch_route_schedule_data",
                new=AsyncMock(return_value=duplicate_schedule),
            ),
            patch(
                "app.routers.routes.fetch_route_announcements_data",
                new=AsyncMock(return_value=[]),
            ),
        ):
            resp = client.post(
                "/mcp",
                headers=_MCP_HEADERS,
                json={
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {"name": "get_route_overview", "arguments": {"route_code": "14M"}},
                },
            )
        assert resp.status_code == 200
        payload = json.loads(resp.json()["result"]["content"][0]["text"])
        g_dir = payload["schedule"]["directions"]["G"]
        # 5 raw weekday rows deduplicate to 3 unique minutes (08:00, 08:15, 08:30)
        assert g_dir["total_departures"] == 3
        assert sum(b["trip_count"] for b in g_dir["frequency_bands"]) == 3
