"""Tests for v0.5.3 live-test backend revisions (Madde 3, 4, 6, 7, 8)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.models.bus import Arrival, BusPosition
from app.routers import routes as routes_router
from app.routers import stops as stops_router
from app.services import route_cache
from app.services.normalizers import arrivals as arr_norm
from app.services.ntcapi_client import NtcApiError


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
