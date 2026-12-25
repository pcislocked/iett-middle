"""Tests for v0.5.3 live-test backend revisions (Madde 3, 4, 6, 7, 8, 14, 16, 18)."""

from __future__ import annotations

import asyncio
import datetime
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aioresponses import aioresponses
from fastapi.testclient import TestClient

from app.config import settings
from app.models.bus import Arrival, BusPosition
from app.routers import routes as routes_router
from app.routers import stops as stops_router
from app.services import ntcapi_client, route_cache
from app.services.normalizers import arrivals as arr_norm
from app.services.ntcapi_client import NtcApiError, _parse_ybs_local_dt


class TestDeparVariantStopResolution:
    """Madde 3 & 6: strict depar variant stop lookup, coords, and RAM mirrors."""

    def test_depar_variant_resolves_own_stop_and_never_falls_back_to_canonical(self) -> None:
        route_cache.upsert_route_stops(
            "121A",
            [
                {
                    "route_code": "121A_G_D0",
                    "direction": "G",
                    "sequence": 7,
                    "stop_code": "260100",
                    "stop_name": "ANA GÜZERGAH 7. DURAK",
                    "latitude": 41.0950,
                    "longitude": 29.0900,
                },
                {
                    "route_code": "121A_G_D4512",
                    "direction": "G",
                    "sequence": 7,
                    "stop_code": "260211",
                    "stop_name": "KAVACIK SAPAĞI",
                    "latitude": 41.0890,
                    "longitude": 29.0880,
                },
            ],
        )

        assert route_cache.has_route_stops_in_memory("121A") is True
        assert route_cache.has_route_stops_in_memory("121a") is True
        assert route_cache.has_route_stops_in_memory("999X") is False

        # Known depar variant resolves its own stop #7 (2-tuple & full 4-tuple)
        assert route_cache.resolve_variant_stop(
            "121A_G_D4512", 7, hat_kodu="121A", direction="G"
        ) == ("260211", "KAVACIK SAPAĞI")
        full = route_cache.resolve_variant_stop_full(
            "121A_G_D4512", 7, hat_kodu="121A", direction="G"
        )
        assert full is not None
        assert full[0] == "260211"
        assert full[1] == "KAVACIK SAPAĞI"
        assert full[2] == pytest.approx(41.0890)
        assert full[3] == pytest.approx(29.0880)

        # Absent depar variant MUST NOT fall back to canonical 121A_G_D0 stop #7
        assert (
            route_cache.resolve_variant_stop("121A_G_D9999", 7, hat_kodu="121A", direction="G")
            is None
        )
        assert (
            route_cache.resolve_variant_stop_full("121A_G_D9999", 7, hat_kodu="121A", direction="G")
            is None
        )

        # Empty variant or canonical variant (_D0/_G0) MAY fall back to route+dir map
        assert route_cache.resolve_variant_stop(None, 7, hat_kodu="121A", direction="G") == (
            "260100",
            "ANA GÜZERGAH 7. DURAK",
        )
        assert route_cache.resolve_variant_stop("121A_G_D0", 7, hat_kodu="121A", direction="G") == (
            "260100",
            "ANA GÜZERGAH 7. DURAK",
        )

        # Clear cache resets all new RAM mirrors
        route_cache.clear_cache()
        assert route_cache.has_route_stops_in_memory("121A") is False

    def test_preload_and_variant_direction_name_mirror(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        db_file = str(tmp_path / "routes_rev.db")
        monkeypatch.setattr(settings, "route_cache_path", db_file)
        route_cache.close_all_connections()
        try:
            route_cache.upsert_route_variants(
                "15KÇ",
                [
                    {
                        "variant_code": "15KÇ_D_D6831",
                        "direction": 1,
                        "direction_name": "ÜSKÜDAR CAMİİ ÖNÜ - KÖPRÜBAŞI",
                        "full_name": "6831 ÜSKÜDAR CAMİİ ÖNÜ - KÖPRÜBAŞI Dönüş",
                        "depar_no": 6831,
                        "hat_id": 815,
                    }
                ],
            )
            route_cache.upsert_route_stops(
                "15KÇ",
                [
                    {
                        "route_code": "15KÇ_D_D6831",
                        "direction": "D",
                        "sequence": 1,
                        "stop_code": "220101",
                        "stop_name": "TEKEL DEPOSU",
                        "latitude": 41.0500,
                        "longitude": 29.0700,
                    }
                ],
            )
            assert (
                route_cache.get_cached_variant_direction_name("15kç_d_d6831")
                == "ÜSKÜDAR CAMİİ ÖNÜ - KÖPRÜBAŞI"
            )
            assert route_cache.has_route_stops_in_memory("15KÇ") is True

            # Simulate restart: close connections -> mirrors cleared -> preload restores them
            route_cache.close_all_connections()
            assert route_cache.has_route_stops_in_memory("15KÇ") is False
            assert route_cache.get_cached_variant_direction_name("15KÇ_D_D6831") is None

            route_cache.preload_in_memory()
            assert route_cache.has_route_stops_in_memory("15KÇ") is True
            assert (
                route_cache.get_cached_variant_direction_name("15KÇ_D_D6831")
                == "ÜSKÜDAR CAMİİ ÖNÜ - KÖPRÜBAŞI"
            )
            full = route_cache.resolve_variant_stop_full("15KÇ_D_D6831", 1)
            assert full == ("220101", "TEKEL DEPOSU", pytest.approx(41.05), pytest.approx(29.07))
        finally:
            route_cache.close_all_connections()


class TestColdRouteAutoWarmAndLastStopDistance:
    """Madde 3 & 6: /v1/routes/{hat_kodu}/buses cold-route stop warm & distance calculation."""

    def test_cold_route_buses_auto_warms_stops_and_computes_distance(
        self, client: TestClient
    ) -> None:
        # Seed only hat_id (route stops NOT in routes.db / RAM yet)
        route_cache.upsert_catalog(
            [{"hat_kodu": "121A", "name": "BEYKOZ - MECİDİYEKÖY", "hat_id": 121}]
        )
        assert route_cache.has_route_stops_in_memory("121A") is False

        # Bus is ~5.3 km away from TEKEL DEPOSU / KAVACIK SAPAĞI (41.045, 29.040 vs 41.089, 29.088)
        fake_bus = BusPosition(
            kapino="M-2268",
            latitude=41.0450,
            longitude=29.0400,
            last_seen="2026-12-25 19:02:14",
            route_code="121A",
            route_variant="121A_G_D4512",
            direction_letter="G",
            stop_sequence=7,
            last_stop_passed_at="2026-12-25 18:33:00",
            last_stop_passed_age_s=1754,
        )

        raw_g = [
            {
                "route_code": "121A_G_D0",
                "stop_code": "260100",
                "stop_name": "WRONG CANONICAL STOP 7",
                "sequence": 7,
                "lat": 41.0950,
                "lon": 29.0950,
                "district": "Beykoz",
                "direction_letter": "G",
            },
            {
                "route_code": "121A_G_D4512",
                "stop_code": "260211",
                "stop_name": "KAVACIK SAPAĞI",
                "sequence": 7,
                "lat": 41.0890,
                "lon": 29.0880,
                "district": "Beykoz",
                "direction_letter": "G",
            },
        ]

        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch(
                "app.routers.routes.ntcapi_client.get_route_buses_ybs",
                new=AsyncMock(return_value=[fake_bus]),
            ),
            patch(
                "app.routers.routes.ntcapi_client.get_route_stops",
                new=AsyncMock(side_effect=[raw_g, []]),
            ) as mock_stops,
        ):
            resp = client.get("/v1/routes/121A/buses")

        assert resp.status_code == 200
        body = resp.json()
        assert len(body) == 1
        assert mock_stops.await_count == 2  # auto-warmed G & D on first call
        assert route_cache.has_route_stops_in_memory("121A") is True
        assert body[0]["last_stop_code"] == "260211"
        assert body[0]["last_stop_name"] == "KAVACIK SAPAĞI"
        # Haversine between (41.045, 29.040) and (41.089, 29.088) is ~6340 m
        assert isinstance(body[0]["last_stop_distance_m"], int)
        assert 5500 <= body[0]["last_stop_distance_m"] <= 7000

    @pytest.mark.asyncio
    async def test_last_stop_distance_falls_back_to_stop_info_coords(self) -> None:
        route_cache.upsert_catalog([{"hat_kodu": "15F", "name": "BEYKOZ - KADIKÖY", "hat_id": 150}])
        route_cache.upsert_route_stops(
            "15F",
            [
                {
                    "route_code": "15F_G_D0",
                    "direction": "G",
                    "sequence": 3,
                    "stop_code": "260211",
                    "stop_name": "KAVACIK SAPAĞI",
                    "latitude": None,
                    "longitude": None,
                }
            ],
        )
        fake_bus = BusPosition(
            kapino="C-1080",
            latitude=41.0900,
            longitude=29.0880,
            last_seen="2026-12-25 12:00:00",
            route_code="15F",
            route_variant="15F_G_D0",
            direction_letter="G",
            stop_sequence=3,
        )
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch(
                "app.routers.routes.ntcapi_client.get_route_buses_ybs",
                new=AsyncMock(return_value=[fake_bus]),
            ),
            patch(
                "app.deps.get_stop_info_by_code",
                return_value={"stop_code": "260211", "latitude": 41.0890, "longitude": 29.0880},
            ),
        ):
            buses = await routes_router.fetch_route_buses_data("15F")

        assert len(buses) == 1
        assert buses[0].last_stop_code == "260211"
        assert buses[0].last_stop_name == "KAVACIK SAPAĞI"
        # ~111 m per 0.001 deg latitude
        assert buses[0].last_stop_distance_m is not None
        assert 100 <= buses[0].last_stop_distance_m <= 125


class TestArrivalDataSourceAndDirectionality:
    """Madde 4 & 7: data_source and destination_is_directional semantics."""

    def test_normalizer_flags_for_ntcapi_and_html(self) -> None:
        # Complete hattip -> directional=True, data_source="ntcapi_ybs"
        from_hattip = arr_norm.from_ntcapi_ybs(
            {
                "hatkodu": "15KÇ",
                "hattip": "ÜSKÜDAR CAMİİ ÖNÜ - KÖPRÜBAŞI",
                "hatadi": "KÖPRÜBAŞI - ÜSKÜDAR",
                "dakika": 4,
                "saat": "19:05",
            }
        )
        assert from_hattip["destination"] == "ÜSKÜDAR CAMİİ ÖNÜ - KÖPRÜBAŞI"
        assert from_hattip["destination_is_directional"] is True
        assert from_hattip["data_source"] == "ntcapi_ybs"

        # Missing or incomplete hattip with hatadi -> directional=False
        from_hatadi = arr_norm.from_ntcapi_ybs(
            {
                "hatkodu": "15KÇ",
                "hattip": "ÜSKÜDAR -",
                "hatadi": "KÖPRÜBAŞI - ÜSKÜDAR",
                "dakika": 4,
                "saat": "19:05",
            }
        )
        assert from_hatadi["destination"] == "KÖPRÜBAŞI - ÜSKÜDAR"
        assert from_hatadi["destination_is_directional"] is False
        assert from_hatadi["data_source"] == "ntcapi_ybs"

        # HTML fallback -> data_source="iett_html", directional=False
        from_html = arr_norm.from_iett_html(
            {
                "route_code": "500T",
                "destination": "TUZLA - 4.LEVENT",
                "eta_minutes": 6,
                "eta_raw": "6 dk",
            }
        )
        assert from_html["data_source"] == "iett_html"
        assert from_html["destination_is_directional"] is False

    @pytest.mark.asyncio
    async def test_stops_router_prefers_variant_direction_name_over_static_route_name(
        self,
    ) -> None:
        # Seed variant direction_name for 15KÇ_D_D6831, and static catalog name for 15TY
        route_cache.upsert_route_variants(
            "15KÇ",
            [
                {
                    "variant_code": "15KÇ_D_D6831",
                    "direction": 1,
                    "direction_name": "ÜSKÜDAR CAMİİ ÖNÜ - KÖPRÜBAŞI",
                    "full_name": "6831 ÜSKÜDAR CAMİİ ÖNÜ - KÖPRÜBAŞI Dönüş",
                    "depar_no": 6831,
                    "hat_id": 815,
                }
            ],
        )
        route_cache.upsert_catalog(
            [{"hat_kodu": "15TY", "name": "TOKATKÖY - ÜMRANİYE", "hat_id": 497}]
        )

        raw_items = [
            # 1) Complete hattip -> True
            {
                "hatkodu": "14M",
                "hattip": "KADIKÖY - YENİ CAMİİ",
                "hatadi": "YENİ CAMİİ - KADIKÖY",
                "dakika": "2",
                "saat": "19:02",
                "guzergah": "14M_G_D0",
            },
            # 2) Missing hattip/hatadi, but cached variant direction_name exists -> True
            {
                "hatkodu": "15KÇ",
                "hattip": "",
                "hatadi": "",
                "dakika": "4",
                "saat": "19:04",
                "guzergah": "15KÇ_D_D6831",
            },
            # 3) Incomplete hattip, no cached variant direction_name -> falls back to static catalog -> False
            {
                "hatkodu": "15TY",
                "hattip": "TOKATKÖY -",
                "hatadi": "",
                "dakika": "6",
                "saat": "19:06",
                "guzergah": "15TY_G_D999",
            },
        ]

        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch(
                "app.routers.stops.ntcapi_client.get_stop_arrivals",
                new=AsyncMock(return_value=raw_items),
            ),
        ):
            arrs = await stops_router.fetch_stop_arrivals_data("220611")

        by_code = {a.route_code: a for a in arrs}
        assert by_code["14M"].destination == "KADIKÖY - YENİ CAMİİ"
        assert by_code["14M"].destination_is_directional is True
        assert by_code["14M"].data_source == "ntcapi_ybs"

        assert by_code["15KÇ"].destination == "ÜSKÜDAR CAMİİ ÖNÜ - KÖPRÜBAŞI"
        assert by_code["15KÇ"].destination_is_directional is True
        assert by_code["15KÇ"].data_source == "ntcapi_ybs"

        assert by_code["15TY"].destination == "TOKATKÖY - ÜMRANİYE"
        assert by_code["15TY"].destination_is_directional is False
        assert by_code["15TY"].data_source == "ntcapi_ybs"

    @pytest.mark.asyncio
    async def test_stops_router_html_fallback_sets_iett_html_and_non_directional(self) -> None:
        mock_iett = MagicMock()
        mock_iett.get_stop_arrivals = AsyncMock(
            return_value=[
                Arrival(
                    route_code="500T",
                    destination="TUZLA - 4.LEVENT",
                    eta_minutes=8,
                    eta_raw="8 dk",
                )
            ]
        )
        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch(
                "app.routers.stops.ntcapi_client.get_stop_arrivals",
                new=AsyncMock(side_effect=NtcApiError("down")),
            ),
            patch("app.routers.stops.IettClient", return_value=mock_iett),
        ):
            arrs = await stops_router.fetch_stop_arrivals_data("220611")

        assert len(arrs) == 1
        assert arrs[0].data_source == "iett_html"
        assert arrs[0].destination_is_directional is False


class TestAracSuggestCompactPlateNormalization:
    """Madde 8: compact lowercase plate normalization and empty-list cache fallback."""

    def test_suggest_normalizes_compact_plate_for_upstream(self, client: TestClient) -> None:
        mock_arac = MagicMock()
        mock_arac._post_json = AsyncMock(
            return_value={
                "isSuccess": True,
                "data": [{"doorNumber": "A-003", "plate": "34 HO 1002"}],
            }
        )
        with patch("app.routers.arac.AracClient", return_value=mock_arac):
            resp = client.get("/v1/arac/suggest?q=34ho1002")

        assert resp.status_code == 200
        body = resp.json()
        assert body == [{"doorNumber": "A-003", "plate": "34 HO 1002", "source": "arac"}]
        mock_arac._post_json.assert_awaited_once_with(
            "/Home/GetAllVehicleSelectList",
            {"page": 1, "pageSize": 20, "search": "34 HO 1002"},
        )

    def test_suggest_falls_back_to_vehicle_cache_when_upstream_returns_empty(
        self, client: TestClient
    ) -> None:
        mock_arac = MagicMock()
        mock_arac._post_json = AsyncMock(return_value={"isSuccess": True, "data": []})
        with (
            patch("app.routers.arac.AracClient", return_value=mock_arac),
            patch(
                "app.services.vehicle_cache.search_vehicles",
                return_value=[{"door_number": "A-003", "plate": "34 HO 1002"}],
            ) as mock_cache_search,
        ):
            resp = client.get("/v1/arac/suggest?q=34ho1002")

        assert resp.status_code == 200
        body = resp.json()
        assert body == [{"doorNumber": "A-003", "plate": "34 HO 1002", "source": "cache"}]
        mock_cache_search.assert_called_once_with("34ho1002", 20)


# ---------------------------------------------------------------------------
# Round-2 Live-Test Fixes (Madde 14, 16, 18)
# ---------------------------------------------------------------------------

_NTC_TOKEN_URL = "https://ntcapi.iett.istanbul/oauth2/v2/auth"
_NTC_SERVICE_URL = "https://ntcapi.iett.istanbul/service"


def _build_121a_main_get_route_raw() -> list[dict[str, object]]:
    """Realistic IETT mainGetRoute payload with duplicate leading GUZERGAH_SEGMENT_SIRA=1."""
    return [
        {
            "GUZERGAH_GUZERGAH_KODU": "121A_G_D0",
            "DURAK_DURAK_KODU": "302371",
            "DURAK_ADI": "MECİDİYEKÖY MEZARLIK",
            "DURAK_ID": 659257,
            "GUZERGAH_SEGMENT_SIRA": 1,
            "DURAK_GEOLOC": {"y": 41.0660, "x": 28.9940},
            "ILCELER_ILCEADI": "Şişli",
        },
        {
            "GUZERGAH_GUZERGAH_KODU": "121A_G_D0",
            "DURAK_DURAK_KODU": "302361",
            "DURAK_ADI": "MECİDİYEKÖY VİYADÜK",
            "DURAK_ID": 659256,
            "GUZERGAH_SEGMENT_SIRA": 1,
            "DURAK_GEOLOC": {"y": 41.0675, "x": 28.9975},
            "ILCELER_ILCEADI": "Şişli",
        },
        {
            "GUZERGAH_GUZERGAH_KODU": "121A_G_D0",
            "DURAK_DURAK_KODU": "302351",
            "DURAK_ADI": "GAYRETTEPE",
            "DURAK_ID": 659255,
            "GUZERGAH_SEGMENT_SIRA": 2,
            "DURAK_GEOLOC": {"y": 41.0695, "x": 29.0050},
            "ILCELER_ILCEADI": "Beşiktaş",
        },
        {
            "GUZERGAH_GUZERGAH_KODU": "121A_G_D0",
            "DURAK_DURAK_KODU": "302341",
            "DURAK_ADI": "ZİNCİRLİKUYU",
            "DURAK_ID": 659254,
            "GUZERGAH_SEGMENT_SIRA": 3,
            "DURAK_GEOLOC": {"y": 41.0730, "x": 29.0110},
            "ILCELER_ILCEADI": "Beşiktaş",
        },
        {
            "GUZERGAH_GUZERGAH_KODU": "121A_G_D0",
            "DURAK_DURAK_KODU": "302331",
            "DURAK_ADI": "LEVENT",
            "DURAK_ID": 659253,
            "GUZERGAH_SEGMENT_SIRA": 4,
            "DURAK_GEOLOC": {"y": 41.0780, "x": 29.0145},
            "ILCELER_ILCEADI": "Beşiktaş",
        },
        {
            "GUZERGAH_GUZERGAH_KODU": "121A_G_D0",
            "DURAK_DURAK_KODU": "302321",
            "DURAK_ADI": "4. LEVENT",
            "DURAK_ID": 659252,
            "GUZERGAH_SEGMENT_SIRA": 5,
            "DURAK_GEOLOC": {"y": 41.0825, "x": 29.0190},
            "ILCELER_ILCEADI": "Kağıthane",
        },
        {
            "GUZERGAH_GUZERGAH_KODU": "121A_G_D0",
            "DURAK_DURAK_KODU": "113333",
            "DURAK_ADI": "FABRİKALAR",
            "DURAK_ID": 680933,
            "GUZERGAH_SEGMENT_SIRA": 6,
            "DURAK_GEOLOC": {"y": 41.0845, "x": 29.0245},
            "ILCELER_ILCEADI": "Beşiktaş",
        },
        {
            "GUZERGAH_GUZERGAH_KODU": "121A_G_D0",
            "DURAK_DURAK_KODU": "220642",
            "DURAK_ADI": "KAVACIK KÖPRÜSÜ",
            "DURAK_ID": 293140,
            "GUZERGAH_SEGMENT_SIRA": 7,
            "DURAK_GEOLOC": {"y": 41.0915, "x": 29.0930},
            "ILCELER_ILCEADI": "Beykoz",
        },
    ]


class TestMainGetRouteSegmentSiraOffByOneAndDurakId:
    """Madde 14 & 16: duplicate GUZERGAH_SEGMENT_SIRA=1 renumbering & DURAK_ID extraction."""

    @pytest.mark.asyncio
    async def test_duplicate_leading_sira_renumbered_and_persisted_without_overwrite(self) -> None:
        ntcapi_client._token = None
        ntcapi_client._token_expiry = 0.0
        raw_route = _build_121a_main_get_route_raw()

        async with aiohttp.ClientSession() as session:
            with aioresponses() as m:
                m.post(_NTC_TOKEN_URL, payload={"access_token": "tok", "expires_in": 3600})
                m.post(_NTC_SERVICE_URL, payload=raw_route)
                stops = await ntcapi_client.get_route_stops("121A", "G", session)

        assert len(stops) == 8
        assert [s["sequence"] for s in stops] == [1, 2, 3, 4, 5, 6, 7, 8]
        # Stop #1 MUST NOT be overwritten by Stop #2
        assert stops[0]["stop_code"] == "302371"
        assert stops[0]["stop_name"] == "MECİDİYEKÖY MEZARLIK"
        assert stops[0]["durak_id"] == 659257
        assert stops[1]["stop_code"] == "302361"
        assert stops[1]["stop_name"] == "MECİDİYEKÖY VİYADÜK"
        assert stops[1]["durak_id"] == 659256
        # Stop #7 is FABRİKALAR and Stop #8 is KAVACIK KÖPRÜSÜ
        assert stops[6]["stop_code"] == "113333"
        assert stops[6]["stop_name"] == "FABRİKALAR"
        assert stops[6]["durak_id"] == 680933
        assert stops[7]["stop_code"] == "220642"
        assert stops[7]["stop_name"] == "KAVACIK KÖPRÜSÜ"
        assert stops[7]["durak_id"] == 293140

        # Persist through route_cache and verify no PK overwrite of Stop #1
        written = route_cache.upsert_route_stops("121A", stops)
        assert written == 8
        cached = route_cache.get_route_stops("121A")
        assert len(cached) == 8
        assert [c["sequence"] for c in cached] == [1, 2, 3, 4, 5, 6, 7, 8]
        assert cached[0]["stop_code"] == "302371"
        assert cached[1]["stop_code"] == "302361"
        assert cached[6]["stop_code"] == "113333"
        assert cached[6]["stop_name"] == "FABRİKALAR"
        assert cached[7]["stop_code"] == "220642"
        assert cached[7]["stop_name"] == "KAVACIK KÖPRÜSÜ"

    @pytest.mark.asyncio
    async def test_point_passing_resolves_fabrikalar_and_next_stop_segment_m(
        self, client: TestClient
    ) -> None:
        ntcapi_client._token = None
        ntcapi_client._token_expiry = 0.0
        raw_route = _build_121a_main_get_route_raw()

        # First parse mainGetRoute (as live ntcapi would)
        async with aiohttp.ClientSession() as session:
            with aioresponses() as m:
                m.post(_NTC_TOKEN_URL, payload={"access_token": "tok", "expires_in": 3600})
                m.post(_NTC_SERVICE_URL, payload=raw_route)
                parsed_stops = await ntcapi_client.get_route_stops("121A", "G", session)

        # Parse point-passing payload for 121A with SIRANO=7 and DURAKID=680933 (FABRİKALAR)
        # plus a second bus at terminal stop #8 (KAVACIK KÖPRÜSÜ) -> next_stop_segment_m=None
        ybs_raw = [
            {
                "K_ARAC_KAPINUMARASI": "M2268",
                "ENLEM": "41.0880",
                "BOYLAM": "29.0550",
                "SISTEMSAATI": "2026-12-25T19:05:00+0000",
                "K_GUZERGAH_GUZERGAHKODU": "121A_G_D0",
                "H_GOREV_DURAK_GECIS_SIRANO": 7,
                "H_GOREV_DURAK_GECIS_DURAKID": 680933,
                "H_GOREV_D_G_GECISZAMANI": "2026-12-25T19:01:00+0000",
            },
            {
                "K_ARAC_KAPINUMARASI": "M2269",
                "ENLEM": "41.0916",
                "BOYLAM": "29.0931",
                "SISTEMSAATI": "2026-12-25T19:05:00+0000",
                "K_GUZERGAH_GUZERGAHKODU": "121A_G_D0",
                "H_GOREV_DURAK_GECIS_SIRANO": 8,
                "H_GOREV_DURAK_GECIS_DURAKID": 293140,
                "H_GOREV_D_G_GECISZAMANI": None,
            },
        ]
        async with aiohttp.ClientSession() as session:
            with aioresponses() as m:
                m.post(_NTC_TOKEN_URL, payload={"access_token": "tok", "expires_in": 3600})
                m.post(_NTC_SERVICE_URL, payload=ybs_raw)
                parsed_buses = await ntcapi_client.get_route_buses_ybs(121, "121A", session)

        assert parsed_buses[0].last_stop_durak_id == 680933
        assert parsed_buses[0].last_stop_passed_age_s == 240
        assert parsed_buses[1].last_stop_durak_id == 293140
        assert parsed_buses[1].last_stop_passed_at is None
        assert parsed_buses[1].last_stop_passed_age_s is None

        # Seed only catalog hat_id; let /v1/routes/121A/buses auto-warm stops via get_route_stops
        route_cache.upsert_catalog(
            [{"hat_kodu": "121A", "name": "BEYKOZ - MECİDİYEKÖY", "hat_id": 121}]
        )
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch(
                "app.routers.routes.ntcapi_client.get_route_buses_ybs",
                new=AsyncMock(return_value=parsed_buses),
            ),
            patch(
                "app.routers.routes.ntcapi_client.get_route_stops",
                new=AsyncMock(side_effect=[parsed_stops, []]),
            ),
        ):
            resp = client.get("/v1/routes/121A/buses")

        assert resp.status_code == 200
        body = resp.json()
        assert len(body) == 2

        bus_bridge = body[0]
        assert bus_bridge["stop_sequence"] == 7
        assert bus_bridge["last_stop_durak_id"] == 680933
        assert bus_bridge["last_stop_code"] == "113333"
        assert bus_bridge["last_stop_name"] == "FABRİKALAR"
        # FABRİKALAR (41.0845, 29.0245) -> KAVACIK KÖPRÜSÜ (41.0915, 29.0930) is ~5800 m
        assert isinstance(bus_bridge["next_stop_segment_m"], int)
        assert 5500 <= bus_bridge["next_stop_segment_m"] <= 6100

        bus_terminal = body[1]
        assert bus_terminal["stop_sequence"] == 8
        assert bus_terminal["last_stop_code"] == "220642"
        assert bus_terminal["last_stop_name"] == "KAVACIK KÖPRÜSÜ"
        assert bus_terminal["next_stop_segment_m"] is None

    def test_durak_id_primary_match_overrides_shifted_sequence_and_survives_preload(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        db_file = str(tmp_path / "routes_durak_id.db")
        monkeypatch.setattr(settings, "route_cache_path", db_file)
        route_cache.close_all_connections()
        try:
            route_cache.upsert_route_stops(
                "121A",
                [
                    {
                        "route_code": "121A_G_D0",
                        "direction": "G",
                        "sequence": 7,
                        "stop_code": "113333",
                        "stop_name": "FABRİKALAR",
                        "durak_id": 680933,
                        "latitude": 41.0845,
                        "longitude": 29.0245,
                    },
                    {
                        "route_code": "121A_G_D0",
                        "direction": "G",
                        "sequence": 8,
                        "stop_code": "220642",
                        "stop_name": "KAVACIK KÖPRÜSÜ",
                        "durak_id": 293140,
                        "latitude": 41.0915,
                        "longitude": 29.0930,
                    },
                ],
            )
            # Restart & preload from SQLite
            route_cache.close_all_connections()
            route_cache.preload_in_memory()

            # Even if upstream sends shifted sequence=6, durak_id=680933 resolves true_seq=7 + next=8
            ctx = route_cache.resolve_bus_stop_context(
                "121A_G_D0",
                6,
                durak_id=680933,
                hat_kodu="121A",
                direction="G",
            )
            assert ctx is not None
            scode, sname, slat, slon, resolved_seq, next_stop = ctx
            assert scode == "113333"
            assert sname == "FABRİKALAR"
            assert slat == pytest.approx(41.0845)
            assert slon == pytest.approx(29.0245)
            assert resolved_seq == 7
            assert next_stop == ("220642", pytest.approx(41.0915), pytest.approx(29.0930))

            # Unknown non-canonical variant still resolves stop via global _durak_id_stop_map
            # without fabricating a canonical next_stop
            ctx_depar = route_cache.resolve_bus_stop_context(
                "121A_G_D9999",
                7,
                durak_id=680933,
                hat_kodu="121A",
                direction="G",
            )
            assert ctx_depar is not None
            assert ctx_depar[0] == "113333"
            assert ctx_depar[1] == "FABRİKALAR"
            assert ctx_depar[4] == 7
            assert ctx_depar[5] is None

            # replace_route_data cleans obsolete variant from _variant_durak_seq_map
            route_cache.replace_route_data(
                "121A",
                stops=[
                    {
                        "route_code": "121A_G_D100",
                        "direction": "G",
                        "sequence": 1,
                        "stop_code": "113333",
                        "stop_name": "FABRİKALAR",
                        "durak_id": 680933,
                        "latitude": 41.0845,
                        "longitude": 29.0245,
                    }
                ],
            )
            assert ("121A_G_D0", 680933) not in route_cache._variant_durak_seq_map
            assert route_cache._variant_durak_seq_map.get(("121A_G_D100", 680933)) == 1
        finally:
            route_cache.close_all_connections()


class TestLegacyRouteStopsDurakIdMigration:
    """Madde 14: one-time migration adds durak_id and purges legacy off-by-1 route_stops."""

    def test_pre_migration_db_adds_durak_id_purges_stops_and_preserves_catalog(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "legacy_routes.db"
        # Create pre-migration schema WITHOUT durak_id column
        raw_conn = sqlite3.connect(str(db_file))
        with raw_conn:
            raw_conn.execute(
                """
                CREATE TABLE route_catalog (
                    hat_kodu TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    hat_id INTEGER,
                    updated_at REAL NOT NULL
                );
                """
            )
            raw_conn.execute(
                """
                CREATE TABLE route_variants (
                    variant_code TEXT PRIMARY KEY,
                    hat_kodu TEXT NOT NULL,
                    direction INTEGER NOT NULL,
                    direction_name TEXT,
                    full_name TEXT,
                    depar_no INTEGER,
                    hat_id INTEGER,
                    updated_at REAL NOT NULL
                );
                """
            )
            raw_conn.execute(
                """
                CREATE TABLE route_stops (
                    hat_kodu TEXT NOT NULL,
                    variant_code TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    stop_code TEXT NOT NULL,
                    stop_name TEXT NOT NULL,
                    latitude REAL,
                    longitude REAL,
                    district TEXT,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (variant_code, direction, sequence)
                );
                """
            )
            raw_conn.execute(
                "INSERT INTO route_catalog (hat_kodu, name, hat_id, updated_at) VALUES (?, ?, ?, ?);",
                ("121A", "BEYKOZ - MECİDİYEKÖY", 121, 1700000000.0),
            )
            raw_conn.execute(
                """
                INSERT INTO route_stops (
                    hat_kodu, variant_code, direction, sequence, stop_code, stop_name,
                    latitude, longitude, district, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    "121A",
                    "121A_G_D0",
                    "G",
                    1,
                    "302361",
                    "MECİDİYEKÖY VİYADÜK",
                    41.06,
                    28.99,
                    "Şişli",
                    1700000000.0,
                ),
            )
        raw_conn.close()

        monkeypatch.setattr(settings, "route_cache_path", str(db_file))
        route_cache.close_all_connections()
        try:
            counts = route_cache.preload_in_memory()
            # Catalog preserved; legacy off-by-1 route_stops purged once
            assert counts["catalog"] == 1
            assert counts["stops"] == 0
            assert route_cache.get_cached_hat_id("121A") == 121
            assert route_cache.get_cached_route_name("121A") == "BEYKOZ - MECİDİYEKÖY"
            assert route_cache.get_route_stops("121A") == []

            conn = route_cache.get_db_connection()
            cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(route_stops);").fetchall()
            }
            assert "durak_id" in cols

            # Subsequent writes and restarts MUST NOT purge route_stops again
            route_cache.upsert_route_stops(
                "121A",
                [
                    {
                        "route_code": "121A_G_D0",
                        "direction": "G",
                        "sequence": 1,
                        "stop_code": "302371",
                        "stop_name": "MECİDİYEKÖY MEZARLIK",
                        "durak_id": 659257,
                        "latitude": 41.066,
                        "longitude": 28.994,
                    }
                ],
            )
            route_cache.close_all_connections()
            counts_after = route_cache.preload_in_memory()
            assert counts_after["stops"] == 1
            assert counts_after["catalog"] == 1
        finally:
            route_cache.close_all_connections()


class TestParseYbsLocalDtFormats:
    """Madde 16: _parse_ybs_local_dt handles ISO, dot/slash Turkish dates, and null values."""

    def test_parses_iso_dot_slash_and_handles_null(self) -> None:
        assert _parse_ybs_local_dt("2026-12-25T19:01:02+0000") == datetime.datetime(
            2026, 12, 25, 19, 1, 2
        )
        assert _parse_ybs_local_dt("2026-12-25 19:01:02Z") == datetime.datetime(
            2026, 12, 25, 19, 1, 2
        )
        assert _parse_ybs_local_dt("25.12.2026 19:01:02") == datetime.datetime(
            2026, 12, 25, 19, 1, 2
        )
        assert _parse_ybs_local_dt("25/12/2026 19:01:02+03:00") == datetime.datetime(
            2026, 12, 25, 19, 1, 2
        )
        assert _parse_ybs_local_dt(None) is None
        assert _parse_ybs_local_dt("") is None
        assert _parse_ybs_local_dt("not-a-timestamp") is None


class TestAstraRound2ReviewEdgeCases:
    """Astra 6.3 review edge-case regressions: DURAK_ID eviction, root stream JSON, cold vehicle lookup."""

    def test_replace_route_evicts_unreferenced_durak_id_from_global_mirror(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(settings, "route_cache_path", str(tmp_path / "evict_durak.db"))
        route_cache.close_all_connections()
        try:
            route_cache.upsert_route_stops(
                "121A",
                [
                    {
                        "route_code": "121A_G_D0",
                        "direction": "G",
                        "sequence": 1,
                        "stop_code": "113333",
                        "stop_name": "FABRİKALAR",
                        "durak_id": 680933,
                        "latitude": 41.0845,
                        "longitude": 29.0245,
                    },
                    {
                        "route_code": "121A_G_D0",
                        "direction": "G",
                        "sequence": 2,
                        "stop_code": "220642",
                        "stop_name": "KAVACIK KÖPRÜSÜ",
                        "durak_id": 293140,
                        "latitude": 41.0910,
                        "longitude": 29.0890,
                    },
                ],
            )
            assert (
                route_cache.resolve_bus_stop_context(
                    "121A_G_D999", None, durak_id=680933, hat_kodu="121A", direction="G"
                )
                is not None
            )

            # Replace 121A WITHOUT durak_id=680933
            route_cache.replace_route_data(
                "121A",
                stops=[
                    {
                        "route_code": "121A_G_D0",
                        "direction": "G",
                        "sequence": 1,
                        "stop_code": "220642",
                        "stop_name": "KAVACIK KÖPRÜSÜ",
                        "durak_id": 293140,
                        "latitude": 41.0910,
                        "longitude": 29.0890,
                    }
                ],
            )
            assert 680933 not in route_cache._durak_id_stop_map
            assert (
                route_cache.resolve_bus_stop_context(
                    "121A_G_D999", None, durak_id=680933, hat_kodu="121A", direction="G"
                )
                is None
            )
        finally:
            route_cache.close_all_connections()

    def test_replace_route_preserves_durak_id_still_referenced_by_another_route(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(settings, "route_cache_path", str(tmp_path / "shared_durak.db"))
        route_cache.close_all_connections()
        try:
            shared_stop = {
                "direction": "G",
                "sequence": 1,
                "stop_code": "113333",
                "stop_name": "FABRİKALAR",
                "durak_id": 680933,
                "latitude": 41.0845,
                "longitude": 29.0245,
            }
            route_cache.upsert_route_stops("121A", [{**shared_stop, "route_code": "121A_G_D0"}])
            route_cache.upsert_route_stops("622", [{**shared_stop, "route_code": "622_G_D0"}])

            # Replace 121A without 680933; 622 still references 680933
            route_cache.replace_route_data(
                "121A",
                stops=[
                    {
                        "route_code": "121A_G_D0",
                        "direction": "G",
                        "sequence": 1,
                        "stop_code": "220642",
                        "stop_name": "KAVACIK KÖPRÜSÜ",
                        "durak_id": 293140,
                        "latitude": 41.0910,
                        "longitude": 29.0890,
                    }
                ],
            )
            assert 680933 in route_cache._durak_id_stop_map
            ctx = route_cache.resolve_bus_stop_context(
                "622_G_D0", 7, durak_id=680933, hat_kodu="622", direction="G"
            )
            assert ctx is not None
            assert ctx[0] == "113333"
            assert ctx[1] == "FABRİKALAR"
        finally:
            route_cache.close_all_connections()

    def test_preexisting_root_stream_handler_emits_pure_json_watchdog_incident(self) -> None:
        import io
        import json
        import logging
        import sys

        from app.main import _configure_app_stdout_logging
        from app.services.watchdog import WatchdogMonitor

        app_logger = logging.getLogger("app")
        root_logger = logging.getLogger()
        orig_app_handlers = list(app_logger.handlers)
        orig_root_handlers = list(root_logger.handlers)
        orig_app_level = app_logger.level
        try:
            app_logger.handlers.clear()
            root_stream = logging.StreamHandler(sys.stdout)
            root_stream.setFormatter(logging.Formatter("INFO_PREFIX:%(name)s:%(message)s"))
            root_logger.handlers = [root_stream]

            _configure_app_stdout_logging()

            buf = io.StringIO()
            root_stream.setStream(buf)
            WatchdogMonitor._emit_incident_log(
                state="opened",
                inc_key="fleet_stale",
                severity="critical",
                detail="Fleet snapshot stale",
                health_snapshot={"fleet_age_seconds": 300, "fleet_bus_count": 100},
            )
            logging.getLogger("app.startup").info("Plain text startup message")
            lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
            assert len(lines) == 2
            parsed = json.loads(lines[0])
            assert parsed["event"] == "watchdog_incident"
            assert parsed["state"] == "opened"
            assert parsed["level"] == "error"
            assert parsed["logger"] == "app.services.watchdog"
            assert lines[1] == "INFO_PREFIX:app.startup:Plain text startup message"
        finally:
            app_logger.handlers = orig_app_handlers
            root_logger.handlers = orig_root_handlers
            app_logger.setLevel(orig_app_level)

    @pytest.mark.asyncio
    async def test_cold_vehicle_lookup_on_event_loop_never_touches_sqlite(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.services import vehicle_cache

        orig_preloaded = vehicle_cache._mem_preloaded
        called_sqlite = False

        def _forbidden_get_vehicle(_q: str) -> dict[str, object] | None:
            nonlocal called_sqlite
            called_sqlite = True
            raise AssertionError("Synchronous SQLite get_vehicle called on active event loop")

        monkeypatch.setattr(vehicle_cache, "_mem_preloaded", False)
        monkeypatch.setattr(vehicle_cache, "get_vehicle", _forbidden_get_vehicle)
        try:
            assert vehicle_cache.get_vehicle_fast("Z-9999") is None
            assert called_sqlite is False
        finally:
            monkeypatch.setattr(vehicle_cache, "_mem_preloaded", orig_preloaded)


def _make_variant_stops(
    variant_code: str,
    direction: str,
    stop_codes: list[str],
) -> list[dict[str, object]]:
    return [
        {
            "route_code": variant_code,
            "direction": direction,
            "sequence": idx,
            "stop_code": scode,
            "stop_name": f"STOP_{scode}",
            "latitude": 41.05 + idx * 0.002,
            "longitude": 29.05 + idx * 0.002,
        }
        for idx, scode in enumerate(stop_codes, start=1)
    ]


class TestTrueDeparClassification:
    """Round-3 (Madde 24): passenger-focused true depar classification via stop-sequence mirrors."""

    def test_classify_true_depar_identical_short_turn_divergent_and_cold(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(settings, "route_cache_path", str(tmp_path / "true_depar.db"))
        route_cache.close_all_connections()
        try:
            kb_stops_8 = ["101", "102", "103", "104", "105", "106", "107", "108"]
            kb_stops_5 = ["101", "102", "103", "104", "105"]  # skips last 3 stops
            route_cache.upsert_route_stops(
                "15KB",
                _make_variant_stops("15KB_G_D0", "G", kb_stops_8)
                + _make_variant_stops("15KB_G_D6642", "G", kb_stops_8)
                + _make_variant_stops("15KB_G_D6233", "G", kb_stops_5),
            )

            ty_canon = ["201", "202", "203", "204"]
            ty_alt = ["201", "202", "299", "204"]  # same count, different intermediate stop
            route_cache.upsert_route_stops(
                "15TY",
                _make_variant_stops("15TY_D_D0", "D", ty_canon)
                + _make_variant_stops("15TY_D_D2707", "D", ty_alt),
            )

            # Canonical -> False
            assert route_cache.classify_true_depar("15KB_G_D0") is False
            # Identical 8 stops to _D0 -> False (schedule-only depar)
            assert route_cache.classify_true_depar("15KB_G_D6642") is False
            # Skips 3 stops -> True (short-turn true depar)
            assert route_cache.classify_true_depar("15KB_G_D6233") is True
            # Same stop count but different intermediate stop -> True
            assert route_cache.classify_true_depar("15TY_D_D2707") is True
            # Cold uncached route -> None
            assert route_cache.classify_true_depar("500T_G_D9999") is None
            assert route_cache.classify_true_depar(None) is None

            # Verify restart + preload_in_memory restores identical classification
            route_cache.close_all_connections()
            assert route_cache.classify_true_depar("15KB_G_D6642") is None
            route_cache.preload_in_memory()
            assert route_cache.classify_true_depar("15KB_G_D6642") is False
            assert route_cache.classify_true_depar("15KB_G_D6233") is True
            assert route_cache.classify_true_depar("15TY_D_D2707") is True
        finally:
            route_cache.close_all_connections()

    def test_replace_route_data_rebuilds_and_evicts_stop_seq_tuples(self) -> None:
        kb_stops_8 = ["101", "102", "103", "104", "105", "106", "107", "108"]
        route_cache.upsert_route_stops(
            "15KB",
            _make_variant_stops("15KB_G_D0", "G", kb_stops_8)
            + _make_variant_stops("15KB_G_D6642", "G", kb_stops_8)
            + _make_variant_stops("15KB_G_D6233", "G", kb_stops_8[:5]),
        )
        assert route_cache.classify_true_depar("15KB_G_D6642") is False
        assert route_cache.classify_true_depar("15KB_G_D6233") is True

        # Refresh 15KB: D6642 now diverges from D0, and D6233 is removed upstream
        route_cache.replace_route_data(
            "15KB",
            stops=_make_variant_stops("15KB_G_D0", "G", kb_stops_8)
            + _make_variant_stops("15KB_G_D6642", "G", kb_stops_8[:6]),
        )
        assert route_cache.classify_true_depar("15KB_G_D6642") is True
        assert route_cache.classify_true_depar("15KB_G_D6233") is None
        assert "15KB_G_D6233" not in route_cache._variant_stop_seq_tuples

    def test_arrivals_and_route_buses_populate_is_true_depar(self, client: TestClient) -> None:
        kb_stops_8 = ["101", "102", "103", "104", "105", "106", "107", "108"]
        route_cache.upsert_catalog([{"hat_kodu": "15KB", "name": "KAVACIK - BEYKOZ", "hat_id": 15}])
        route_cache.upsert_route_stops(
            "15KB",
            _make_variant_stops("15KB_G_D0", "G", kb_stops_8)
            + _make_variant_stops("15KB_G_D6642", "G", kb_stops_8)
            + _make_variant_stops("15KB_G_D6233", "G", kb_stops_8[:5]),
        )

        # 1) /v1/stops/{dcode}/arrivals
        raw_arrivals = [
            {
                "hatkodu": "15KB",
                "hattip": "KAVACIK - BEYKOZ",
                "dakika": "2",
                "saat": "18:02",
                "guzergah": "15KB_G_D6642",
            },
            {
                "hatkodu": "15KB",
                "hattip": "KAVACIK - ORTAÇEŞME",
                "dakika": "5",
                "saat": "18:05",
                "guzergah": "15KB_G_D6233",
            },
            {
                "hatkodu": "15KB",
                "hattip": "KAVACIK - BEYKOZ",
                "dakika": "8",
                "saat": "18:08",
                "guzergah": "15KB_G_D0",
            },
        ]
        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch(
                "app.routers.stops.ntcapi_client.get_stop_arrivals",
                new=AsyncMock(return_value=raw_arrivals),
            ),
        ):
            resp_arr = client.get("/v1/stops/220611/arrivals")

        assert resp_arr.status_code == 200
        arr_by_var = {a["route_variant"]: a for a in resp_arr.json()}
        assert arr_by_var["15KB_G_D6642"]["is_true_depar"] is False
        assert arr_by_var["15KB_G_D6233"]["is_true_depar"] is True
        assert arr_by_var["15KB_G_D0"]["is_true_depar"] is False

        # 2) /v1/routes/{hat_kodu}/buses
        fake_buses = [
            BusPosition(
                kapino="C-1001",
                latitude=41.052,
                longitude=29.052,
                last_seen="2026-12-25 18:00:00",
                route_code="15KB",
                route_variant="15KB_G_D6642",
                direction_letter="G",
                stop_sequence=2,
            ),
            BusPosition(
                kapino="C-1002",
                latitude=41.054,
                longitude=29.054,
                last_seen="2026-12-25 18:00:00",
                route_code="15KB",
                route_variant="15KB_G_D6233",
                direction_letter="G",
                stop_sequence=3,
            ),
        ]
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch(
                "app.routers.routes.ntcapi_client.get_route_buses_ybs",
                new=AsyncMock(return_value=fake_buses),
            ),
        ):
            resp_buses = client.get("/v1/routes/15KB/buses")

        assert resp_buses.status_code == 200
        bus_by_var = {b["route_variant"]: b for b in resp_buses.json()}
        assert bus_by_var["15KB_G_D6642"]["is_true_depar"] is False
        assert bus_by_var["15KB_G_D6233"]["is_true_depar"] is True

    @pytest.mark.asyncio
    async def test_stops_arrivals_enqueues_bg_route_stops_warm_for_cold_depar(self) -> None:
        raw_arrivals = [
            {
                "hatkodu": "15KB",
                "hattip": "KAVACIK - BEYKOZ",
                "dakika": "3",
                "saat": "18:03",
                "guzergah": "15KB_G_D6642",
            },
            {
                "hatkodu": "15TY",
                "hattip": "TOKATKÖY - ÜMRANİYE",
                "dakika": "6",
                "saat": "18:06",
                "guzergah": "15TY_D_D2707",
            },
            {
                "hatkodu": "15F",
                "hattip": "BEYKOZ - KADIKÖY",
                "dakika": "9",
                "saat": "18:09",
                "guzergah": "15F_G_D9999",
            },
        ]
        # bundle_fast=True must NOT enqueue background stop warms
        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch(
                "app.routers.stops.ntcapi_client.get_stop_arrivals",
                new=AsyncMock(return_value=raw_arrivals),
            ),
            patch("app.routers.stops._enqueue_route_stops_enrichment") as mock_enq_fast,
        ):
            await stops_router.fetch_stop_arrivals_data("220611", bundle_fast=True)
        mock_enq_fast.assert_not_called()

        # Full StopPage read enqueues cold non-canonical routes (capped at max 2 inside helper)
        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch(
                "app.routers.stops.ntcapi_client.get_stop_arrivals",
                new=AsyncMock(return_value=raw_arrivals),
            ),
            patch("app.routers.routes.get_route_stops", new=AsyncMock(return_value=[])) as mock_rs,
        ):
            arrs = await stops_router.fetch_stop_arrivals_data("220611", force=True)
            assert all(a.is_true_depar is None for a in arrs)
            if stops_router._route_stops_bg_tasks:
                await stops_router.asyncio.gather(*list(stops_router._route_stops_bg_tasks))

        # Capped at max 2 routes per call
        assert mock_rs.await_count == 2
        await stops_router.cancel_plate_enrichment_tasks()


class TestAstraRound3ReviewEdgeCases:
    """Astra 6.3 Round-3 review edge cases: fleet merge, missing stop codes, concurrent preload, bg guards."""

    def test_fleet_merge_preserves_and_invalidates_is_true_depar_across_partial_and_full_snapshots(
        self,
    ) -> None:
        from app import deps
        from app.models.bus import BusPosition

        def _reset_fleet() -> None:
            deps._fleet.clear()
            deps._clean_fleet.clear()
            deps._plate_fleet.clear()
            deps._trail.clear()
            deps._kapino_last_route.clear()

        _reset_fleet()
        try:
            # 1. Initial route bus with classified is_true_depar=False (e.g. 15KB_G_D6642)
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="M-4745",
                        latitude=41.09,
                        longitude=29.09,
                        last_seen="2026-12-25 20:55:24",
                        route_code="15KB",
                        route_variant="15KB_G_D6642",
                        direction_letter="G",
                        is_true_depar=False,
                    )
                ],
                is_full_snapshot=False,
            )
            # 2. Subsequent partial update omitting is_true_depar & route_variant on same route
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="M-4745",
                        latitude=41.091,
                        longitude=29.091,
                        last_seen="2026-12-25 20:55:40",
                        route_code="15KB",
                        direction_letter="G",
                    )
                ],
                is_full_snapshot=False,
            )
            bus_partial, _ = deps.find_bus_in_fleet("M-4745")
            assert bus_partial is not None
            assert bus_partial["route_variant"] == "15KB_G_D6642"
            assert bus_partial["is_true_depar"] is False

            # 3. Full SOAP snapshot omitting route_variant on same route preserves classification
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="M-4745",
                        latitude=41.092,
                        longitude=29.092,
                        last_seen="2026-12-25 20:56:00",
                        route_code="15KB",
                    )
                ],
                is_full_snapshot=True,
            )
            bus_full, _ = deps.find_bus_in_fleet("M-4745")
            assert bus_full is not None
            assert bus_full["is_true_depar"] is False

            # 4. Reassignment to a different route or variant drops stale classification
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="M-4745",
                        latitude=41.093,
                        longitude=29.093,
                        last_seen="2026-12-25 21:30:00",
                        route_code="11ÇB",
                        route_variant="11ÇB_G_D1234",
                        direction_letter="G",
                    )
                ],
                is_full_snapshot=False,
            )
            bus_reassigned, _ = deps.find_bus_in_fleet("M-4745")
            assert bus_reassigned is not None
            assert bus_reassigned["is_true_depar"] is None
        finally:
            _reset_fleet()

    def test_missing_stop_codes_return_none_instead_of_false_equivalence(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(settings, "route_cache_path", str(tmp_path / "missing_scode.db"))
        route_cache.close_all_connections()
        try:
            route_cache.upsert_route_stops(
                "15KB",
                [
                    {
                        "route_code": "15KB_G_D0",
                        "direction": "G",
                        "sequence": 1,
                        "stop_code": "401001",
                        "stop_name": "KAVACIK AKTARMA",
                    },
                    {
                        "route_code": "15KB_G_D0",
                        "direction": "G",
                        "sequence": 2,
                        "stop_code": "",
                        "stop_name": "İSİMLİ KODSUZ DURAK",
                    },
                    {
                        "route_code": "15KB_G_D0",
                        "direction": "G",
                        "sequence": 3,
                        "stop_code": "225672",
                        "stop_name": "BOSTANCI KÖPRÜSÜ",
                    },
                    {
                        "route_code": "15KB_G_D6233",
                        "direction": "G",
                        "sequence": 1,
                        "stop_code": "401001",
                        "stop_name": "KAVACIK AKTARMA",
                    },
                    {
                        "route_code": "15KB_G_D6233",
                        "direction": "G",
                        "sequence": 2,
                        "stop_code": "225672",
                        "stop_name": "BOSTANCI KÖPRÜSÜ",
                    },
                ],
            )
            # Incomplete canonical sequence ([A, "", C]) must NOT match [A, C] as False
            assert route_cache.classify_true_depar("15KB_G_D6233", hat_kodu="15KB") is None

            route_cache.close_all_connections()
            route_cache.preload_in_memory()
            assert route_cache.classify_true_depar("15KB_G_D6233", hat_kodu="15KB") is None
        finally:
            route_cache.close_all_connections()

    def test_preload_retries_when_concurrent_replace_mutates_generation(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(settings, "route_cache_path", str(tmp_path / "preload_race.db"))
        route_cache.close_all_connections()
        try:
            route_cache.upsert_route_stops(
                "15KB",
                [
                    {
                        "route_code": "15KB_G_D0",
                        "direction": "G",
                        "sequence": 1,
                        "stop_code": "401001",
                        "stop_name": "KAVACIK AKTARMA",
                        "latitude": 41.09,
                        "longitude": 29.09,
                    },
                    {
                        "route_code": "15KB_G_D0",
                        "direction": "G",
                        "sequence": 2,
                        "stop_code": "225672",
                        "stop_name": "BOSTANCI KÖPRÜSÜ",
                        "latitude": 40.96,
                        "longitude": 29.10,
                    },
                    {
                        "route_code": "15KB_G_D6642",
                        "direction": "G",
                        "sequence": 1,
                        "stop_code": "401001",
                        "stop_name": "KAVACIK AKTARMA",
                        "latitude": 41.09,
                        "longitude": 29.09,
                    },
                    {
                        "route_code": "15KB_G_D6642",
                        "direction": "G",
                        "sequence": 2,
                        "stop_code": "225672",
                        "stop_name": "BOSTANCI KÖPRÜSÜ",
                        "latitude": 40.96,
                        "longitude": 29.10,
                    },
                ],
            )
            assert route_cache.classify_true_depar("15KB_G_D6642", hat_kodu="15KB") is False

            orig_exec = route_cache._execute_with_reconnect
            injected = False

            def _interleaved_exec(fn, *, write=False):  # type: ignore[no-untyped-def]
                nonlocal injected
                res = orig_exec(fn, write=write)
                if not injected:
                    injected = True
                    # Concurrent replace_route_data makes D6642 diverge from D0 mid-preload
                    route_cache.replace_route_data(
                        "15KB",
                        stops=[
                            {
                                "route_code": "15KB_G_D0",
                                "direction": "G",
                                "sequence": 1,
                                "stop_code": "401001",
                                "stop_name": "KAVACIK AKTARMA",
                                "latitude": 41.09,
                                "longitude": 29.09,
                            },
                            {
                                "route_code": "15KB_G_D0",
                                "direction": "G",
                                "sequence": 2,
                                "stop_code": "225672",
                                "stop_name": "BOSTANCI KÖPRÜSÜ",
                                "latitude": 40.96,
                                "longitude": 29.10,
                            },
                            {
                                "route_code": "15KB_G_D6642",
                                "direction": "G",
                                "sequence": 1,
                                "stop_code": "401001",
                                "stop_name": "KAVACIK AKTARMA",
                                "latitude": 41.09,
                                "longitude": 29.09,
                            },
                        ],
                    )
                return res

            monkeypatch.setattr(route_cache, "_execute_with_reconnect", _interleaved_exec)
            route_cache.preload_in_memory()
            # Preload must NOT overwrite the concurrent replace_route_data update with stale False
            assert route_cache.classify_true_depar("15KB_G_D6642", hat_kodu="15KB") is True

            # Retry exhaustion (mutations on all 3 attempts) must also leave newer mirrors intact
            exhaust_calls = 0

            def _always_mutating_exec(fn, *, write=False):  # type: ignore[no-untyped-def]
                nonlocal exhaust_calls
                res = orig_exec(fn, write=write)
                if exhaust_calls < 3:
                    exhaust_calls += 1
                    with route_cache._mem_lock:
                        route_cache._mutation_gen += 1
                        route_cache._route_name_by_route["15KB"] = f"NEWER_GEN_{exhaust_calls}"
                return res

            monkeypatch.setattr(route_cache, "_execute_with_reconnect", _always_mutating_exec)
            route_cache.preload_in_memory()
            assert exhaust_calls == 3
            assert route_cache.get_cached_route_name("15KB") == "NEWER_GEN_3"
            assert route_cache.classify_true_depar("15KB_G_D6642", hat_kodu="15KB") is True
        finally:
            route_cache.close_all_connections()

    @pytest.mark.asyncio
    async def test_bg_route_stops_warmer_skips_external_surface_and_governor_cooldown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock, patch

        from app.routers import stops as stops_router
        from app.services import ntcapi_client

        stops_router._reset_arrivals_force_cooldown()
        try:
            # 1. External surface -> skipped
            surf_tok = ntcapi_client.request_surface.set("external")
            try:
                assert stops_router._enqueue_route_stops_enrichment(["15KB"]) == 0
            finally:
                ntcapi_client.request_surface.reset(surf_tok)

            # 2. Governor cooldown -> skipped
            monkeypatch.setattr(
                ntcapi_client,
                "get_governor_status",
                lambda: {"cooldown_active": True, "cooldown_remaining_seconds": 45.0},
            )
            with patch(
                "app.routers.routes.get_route_stops", new=AsyncMock(return_value=[])
            ) as mock_rs:
                count = stops_router._enqueue_route_stops_enrichment(["15KB"])
                if count and stops_router._route_stops_bg_tasks:
                    await stops_router.asyncio.gather(*list(stops_router._route_stops_bg_tasks))
                mock_rs.assert_not_awaited()
        finally:
            await stops_router.cancel_plate_enrichment_tasks()


class TestAstraRound4FinalAuditEdgeCases:
    """Astra 6.3 final release audit edge cases: atomic IP quota reservation, vehicle mirror bounds/gen, coalesced stop writes."""

    @pytest.mark.asyncio
    async def test_concurrent_ip_force_refresh_reservation_and_failure_rollback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import patch

        from fastapi import HTTPException
        from starlette.requests import Request

        from app import deps
        from app.config import settings
        from app.models.stop import StopDetail
        from app.routers import routes as routes_router
        from app.routers import stops as stops_router
        from app.services import refresh_guard

        refresh_guard.reset_force_refresh_state()
        monkeypatch.setattr(settings, "cache_force_refresh_ip_hourly_max", 2)
        monkeypatch.setattr(settings, "cache_force_refresh_cooldown_seconds", 3600)
        monkeypatch.setattr(deps.limiter, "enabled", False)

        gate = asyncio.Event()
        entered = 0
        two_in_flight = asyncio.Event()

        async def _slow_route_refresh(hat_kodu: str) -> dict[str, object]:
            nonlocal entered
            entered += 1
            if entered >= 2:
                two_in_flight.set()
            await gate.wait()
            if hat_kodu == "FAIL1":
                raise HTTPException(status_code=502, detail="upstream failed")
            return {"meta": [{}], "stops": [{}], "info": {"hat_tipi": "İETT"}}

        async def _slow_stop_refresh(dcode: str) -> dict[str, object]:
            nonlocal entered
            entered += 1
            if entered >= 2:
                two_in_flight.set()
            await gate.wait()
            return {
                "info": {"ilce": "BEYKOZ"},
                "detail": StopDetail(
                    dcode=dcode, name="KAVACIK", latitude=41.09, longitude=29.09
                ).model_dump(),
                "routes": ["15KB"],
            }

        def _fake_req(path: str = "/v1/routes/15KB/cache/refresh") -> Request:
            return Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": path,
                    "headers": [],
                    "client": ("198.51.100.42", 12345),
                }
            )

        try:
            with (
                patch.object(
                    routes_router, "invalidate_and_refresh_route", new=_slow_route_refresh
                ),
                patch.object(stops_router, "invalidate_and_refresh_stop", new=_slow_stop_refresh),
                patch.object(
                    routes_router.ntcapi_client,
                    "get_governor_status",
                    return_value={"cooldown_active": False},
                ),
            ):
                # Start 2 concurrent refreshes from same IP (1 will fail upstream, 1 will succeed)
                t1 = asyncio.create_task(
                    routes_router.refresh_route_cache(
                        _fake_req("/v1/routes/FAIL1/cache/refresh"), "FAIL1"
                    )
                )
                t2 = asyncio.create_task(
                    stops_router.refresh_stop_cache(
                        _fake_req("/v1/stops/220611/cache/refresh"), "220611"
                    )
                )
                await asyncio.wait_for(two_in_flight.wait(), timeout=2.0)

                # While both reservations are in-flight, 3rd route & stop refreshes from same IP must get 429
                r3 = await routes_router.refresh_route_cache(
                    _fake_req("/v1/routes/15KB/cache/refresh"), "15KB"
                )
                r4 = await stops_router.refresh_stop_cache(
                    _fake_req("/v1/stops/225653/cache/refresh"), "225653"
                )
                assert getattr(r3, "status_code", None) == 429
                assert getattr(r4, "status_code", None) == 429

                # Release in-flight tasks: FAIL1 raises 502 and rolls back its reservation; 220611 commits 1/2 quota
                gate.set()
                with pytest.raises(HTTPException) as exc_info:
                    await t1
                assert exc_info.value.status_code == 502
                res2 = await t2
                assert getattr(res2, "status", None) == "refreshed"

                # FAIL1 did NOT consume entity cooldown or IP quota -> 1 slot remains for 15KB!
                assert refresh_guard.get_entity_cooldown_remaining("route:FAIL1") == 0
                res5 = await routes_router.refresh_route_cache(
                    _fake_req("/v1/routes/15KB/cache/refresh"), "15KB"
                )
                assert getattr(res5, "status", None) == "refreshed"

                # Now 2/2 committed slots are used -> next distinct entity gets 429
                r6 = await stops_router.refresh_stop_cache(
                    _fake_req("/v1/stops/301341/cache/refresh"), "301341"
                )
                assert getattr(r6, "status_code", None) == 429

                # Exercise bounded LRU eviction in refresh_guard trackers
                monkeypatch.setattr(refresh_guard, "_MAX_TRACKED_ENTITIES", 2)
                monkeypatch.setattr(refresh_guard, "_MAX_TRACKED_IPS", 2)
                refresh_guard.record_force_refresh_success("route:E1", "203.0.113.1", now_mono=10.0)
                refresh_guard.record_force_refresh_success("route:E2", "203.0.113.2", now_mono=20.0)
                refresh_guard.record_force_refresh_success(
                    "route:E3", "203.0.113.3", now_mono=4000.0
                )
                assert len(refresh_guard._entity_cooldown_until) <= 2
                assert len(refresh_guard._ip_hourly_hits) <= 2
                ok_a, _, _, tok_a = refresh_guard.reserve_force_refresh(
                    "route:R1", "192.0.2.1", now_mono=5000.0
                )
                ok_b, _, _, tok_b = refresh_guard.reserve_force_refresh(
                    "route:R2", "192.0.2.2", now_mono=5001.0
                )
                ok_c, _, _, tok_c = refresh_guard.reserve_force_refresh(
                    "route:R3", "192.0.2.3", now_mono=5002.0
                )
                assert ok_a and ok_b and ok_c
                assert len(refresh_guard._ip_inflight_reservations) <= 2
                refresh_guard.release_force_refresh_reservation("192.0.2.2", tok_b)
                refresh_guard.commit_force_refresh_reservation(
                    "route:R3", "192.0.2.3", tok_c, now_mono=5003.0
                )
                refresh_guard.release_force_refresh_reservation("192.0.2.1", tok_a)
        finally:
            refresh_guard.reset_force_refresh_state()

    def test_vehicle_cache_preload_concurrent_upsert_generation_guard(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.config import settings
        from app.services import vehicle_cache

        db_file = tmp_path / "vehicles_gen.db"
        monkeypatch.setattr(settings, "vehicle_cache_path", str(db_file))
        vehicle_cache.close_all_connections()
        try:
            vehicle_cache.upsert_vehicle("M-1001", "34 AA 1001")
            orig_exec = vehicle_cache._execute_with_reconnect
            injected = False

            def _once_mutating_exec(fn, *, write=False):  # type: ignore[no-untyped-def]
                nonlocal injected
                res = orig_exec(fn, write=write)
                if not write and not injected:
                    injected = True
                    vehicle_cache.upsert_vehicle("C-2002", "34 BB 2002")
                return res

            monkeypatch.setattr(vehicle_cache, "_execute_with_reconnect", _once_mutating_exec)
            count = vehicle_cache.preload_in_memory()
            assert injected is True
            assert count == 2
            assert vehicle_cache.get_vehicle_in_memory("C-2002") is not None
            assert vehicle_cache.get_vehicle_in_memory("34BB2002") is not None

            # Retry exhaustion (mutations across all 3 attempts) preserves newer live mirror
            exhaust_calls = 0

            def _always_mutating_exec(fn, *, write=False):  # type: ignore[no-untyped-def]
                nonlocal exhaust_calls
                res = orig_exec(fn, write=write)
                if not write and exhaust_calls < 3:
                    exhaust_calls += 1
                    vehicle_cache._index_vehicle_in_memory(
                        clean_kapino=f"LIVE{exhaust_calls}",
                        door_number=f"LIVE-{exhaust_calls}",
                        plate=f"34 ZZ 000{exhaust_calls}",
                        clean_plate=f"34ZZ000{exhaust_calls}",
                        hash_value=None,
                        hash_updated_at=None,
                        updated_at=9999999999.0 + exhaust_calls,
                    )
                return res

            monkeypatch.setattr(vehicle_cache, "_execute_with_reconnect", _always_mutating_exec)
            vehicle_cache.preload_in_memory()
            assert exhaust_calls == 3
            assert vehicle_cache.get_vehicle_in_memory("LIVE-3") is not None
            assert vehicle_cache.get_vehicle_in_memory("34ZZ0003") is not None
        finally:
            vehicle_cache.close_all_connections()

    def test_vehicle_cache_bounded_eviction_and_plate_consistency(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.config import settings
        from app.services import vehicle_cache

        db_file = tmp_path / "vehicles_cap.db"
        monkeypatch.setattr(settings, "vehicle_cache_path", str(db_file))
        monkeypatch.setattr(vehicle_cache, "_MAX_MEM_VEHICLES", 3)
        vehicle_cache.close_all_connections()
        try:
            vehicle_cache.upsert_vehicle("A-001", "34 AA 0001")
            vehicle_cache.upsert_vehicle("A-002", "34 AA 0002")
            vehicle_cache.upsert_vehicle("A-003", "34 AA 0003")
            vehicle_cache.upsert_vehicle("A-004", "34 AA 0004")

            # A-001 evicted from both kapino and plate mirrors
            assert len(vehicle_cache._mem_by_kapino) == 3
            assert vehicle_cache.get_vehicle_in_memory("A-001") is None
            assert vehicle_cache.get_vehicle_in_memory("34AA0001") is None
            assert vehicle_cache.get_vehicle_in_memory("34AA0004") is not None

            # Plate 34 AA 0002 reassigned from A-002 to A-005; A-002 evicted cleanly without breaking A-005's plate
            vehicle_cache.upsert_vehicle("A-005", "34 AA 0002")
            assert len(vehicle_cache._mem_by_kapino) == 3
            assert vehicle_cache.get_vehicle_in_memory("A-002") is None
            owner = vehicle_cache.get_vehicle_in_memory("34AA0002")
            assert owner is not None
            assert owner["door_number"] == "A-005"
        finally:
            vehicle_cache.close_all_connections()

    @pytest.mark.asyncio
    async def test_stop_persistence_coalescing_bounded_writer_and_drain(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading

        from app import deps
        from app.services import stop_cache

        deps.clear_stop_store()
        monkeypatch.setattr(deps, "_MAX_COALESCED_STOP_WRITES", 4)

        first_entered = threading.Event()
        release_first = threading.Event()
        persisted_batches: list[list[dict[str, object]]] = []

        def _fake_upsert(items: list[dict[str, object]]) -> None:
            persisted_batches.append([dict(x) for x in items])
            if len(persisted_batches) == 1:
                first_entered.set()
                release_first.wait(timeout=3.0)

        monkeypatch.setattr(stop_cache, "upsert_stops_batch", _fake_upsert)
        try:
            # Kick off first write (will block inside worker thread)
            deps.record_stops_batch(
                [
                    {
                        "stop_code": "100001",
                        "stop_name": "FIRST STOP",
                        "latitude": 41.0,
                        "longitude": 29.0,
                    }
                ]
            )
            await asyncio.to_thread(first_entered.wait, 2.0)

            # While worker is busy, fire 25 updates across 5 stop codes (cap=4 -> oldest overflow evicted, in-cache duplicates merged)
            for code in ("200000", "200001", "200002", "200003", "200004"):
                for rev in range(5):
                    deps.record_stops_batch(
                        [
                            {
                                "stop_code": code,
                                "stop_name": f"STOP {code} v{rev}",
                                "district": "BEYKOZ" if rev == 0 else None,
                                "latitude": 41.09,
                                "longitude": 29.09,
                            }
                        ]
                    )

            assert len(deps._coalesced_stop_writes) == 4
            assert "200000" not in deps._coalesced_stop_writes
            assert len(deps._pending_stop_persist_futures) == 1

            release_first.set()
            await deps.drain_pending_stop_persistence()

            # Strictly 2 SQLite batch calls total (initial batch + 1 coalesced batch)
            assert len(persisted_batches) == 2
            second_by_code = {str(x["stop_code"]): x for x in persisted_batches[1]}
            assert len(second_by_code) == 4
            # Non-None district from rev=0 merged onto latest rev=4 update
            assert second_by_code["200004"]["stop_name"] == "STOP 200004 v4"
            assert second_by_code["200004"]["district"] == "BEYKOZ"
        finally:
            release_first.set()
            await deps.drain_pending_stop_persistence()
            deps.clear_stop_store()
