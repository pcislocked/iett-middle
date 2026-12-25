"""Tests for persistent SQLite WAL route cache, passive persistence, O(1) mirrors, and trickle loop."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import settings
from app.models.bus import BusPosition
from app.models.route import RouteSearchResult
from app.routers import routes as routes_router
from app.routers import stops as stops_router
from app.services import route_cache
from app.services.cache import _store
from app.services.iett_client import IettApiError
from app.services.ntcapi_client import (
    ExternalNtcApiBudgetError,
    NtcApiError,
    NtcApiRateLimitError,
)


@pytest.fixture()
def isolated_route_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    db_file = str(tmp_path / "routes.db")
    monkeypatch.setattr(settings, "route_cache_path", db_file)
    route_cache.close_all_connections()
    yield db_file
    route_cache.close_all_connections()


class TestRouteCacheSQLite:
    def test_wal_schema_coalesce_upserts_and_preload(self, isolated_route_db: str) -> None:
        # 1. Catalog non-destructive COALESCE upsert
        count = route_cache.upsert_catalog(
            [{"hat_kodu": "15TY", "name": "TOKATKÖY - ÜMRANİYE", "hat_id": 497}]
        )
        assert count == 1
        # Empty name / None hat_id must not overwrite existing values
        route_cache.upsert_catalog([{"hat_kodu": "15TY", "name": "", "hat_id": None}])
        cat = route_cache.get_catalog()
        assert cat == [{"hat_kodu": "15TY", "name": "TOKATKÖY - ÜMRANİYE"}]
        assert route_cache.get_cached_hat_id("15ty") == 497
        assert route_cache.get_cached_route_name("15TY") == "TOKATKÖY - ÜMRANİYE"

        # 2. Variants non-destructive COALESCE upsert
        route_cache.upsert_route_variants(
            "15TY",
            [
                {
                    "variant_code": "15TY_D_D0",
                    "direction": 1,
                    "direction_name": "ÜMRANİYE - TOKATKÖY",
                    "full_name": "0 ÜMRANİYE - TOKATKÖY Dönüş",
                    "depar_no": 0,
                    "hat_id": 497,
                }
            ],
        )
        route_cache.upsert_route_variants(
            "15TY",
            [
                {
                    "variant_code": "15TY_D_D0",
                    "direction": 1,
                    "direction_name": "",
                    "full_name": None,
                    "depar_no": None,
                    "hat_id": None,
                }
            ],
        )
        variants = route_cache.get_route_variants("15TY")
        assert len(variants) == 1
        assert variants[0]["direction_name"] == "ÜMRANİYE - TOKATKÖY"
        assert variants[0]["hat_id"] == 497

        # 3. Route stops non-destructive COALESCE upsert + canonical preference
        route_cache.upsert_route_stops(
            "15TY",
            [
                {
                    "route_code": "15TY_D_D0",
                    "direction": "D",
                    "sequence": 5,
                    "stop_code": "260211",
                    "stop_name": "KAVACIK SAPAĞI",
                    "latitude": 41.089,
                    "longitude": 29.088,
                    "district": "Beykoz",
                },
                {
                    "route_code": "15TY_D_D2886",
                    "direction": "D",
                    "sequence": 5,
                    "stop_code": "260999",
                    "stop_name": "DEPAR DURAĞI",
                    "latitude": 41.090,
                    "longitude": 29.089,
                    "district": "Beykoz",
                },
            ],
        )
        # Re-upsert missing coords/district -> COALESCE preserves them
        route_cache.upsert_route_stops(
            "15TY",
            [
                {
                    "route_code": "15TY_D_D0",
                    "direction": "D",
                    "sequence": 5,
                    "stop_code": "260211",
                    "stop_name": "KAVACIK SAPAĞI",
                    "latitude": None,
                    "longitude": None,
                    "district": None,
                }
            ],
        )
        stops = route_cache.get_route_stops("15TY")
        d0_stop = next(s for s in stops if s["route_code"] == "15TY_D_D0")
        assert d0_stop["latitude"] == pytest.approx(41.089)
        assert d0_stop["district"] == "Beykoz"

        # Verify O(1) resolution before and after close + preload_in_memory
        assert route_cache.resolve_variant_stop("15TY_D_D2886", 5) == ("260999", "DEPAR DURAĞI")
        assert route_cache.resolve_variant_stop(None, 5, hat_kodu="15TY", direction="D") == (
            "260211",
            "KAVACIK SAPAĞI",
        )

        # Simulate restart: close all connections and preload from SQLite file
        route_cache.close_all_connections()
        assert route_cache.get_cached_hat_id("15TY") is None
        counts = route_cache.preload_in_memory()
        assert counts == {"catalog": 1, "variants": 1, "stops": 2}
        assert route_cache.get_cached_hat_id("15TY") == 497
        assert route_cache.get_cached_route_name("15TY") == "TOKATKÖY - ÜMRANİYE"
        assert route_cache.resolve_variant_stop("15TY_D_D0", 5) == ("260211", "KAVACIK SAPAĞI")

        stats = route_cache.get_cache_stats()
        assert stats["is_memory"] is False
        assert stats["catalog_count"] == 1
        assert stats["variant_count"] == 1
        assert stats["stop_row_count"] == 2
        assert stats["memory_hat_ids"] == 1

    def test_ttl_expiry_and_reconnect_on_sqlite_error(self, isolated_route_db: str) -> None:
        old_ts = time.time() - 40 * 86400
        route_cache.upsert_route_variants(
            "500T",
            [
                {
                    "variant_code": "500T_G_D0",
                    "direction": 0,
                    "direction_name": "TUZLA - LEVENT",
                    "full_name": "0 TUZLA - LEVENT Gidiş",
                    "depar_no": 0,
                    "hat_id": 500,
                }
            ],
            updated_at=old_ts,
        )
        # Fresh lookup (30d) misses, unbounded stale lookup succeeds
        assert route_cache.get_route_variants("500T", max_age_seconds=30 * 86400) == []
        assert len(route_cache.get_route_variants("500T", max_age_seconds=None)) == 1

        # Simulate a broken thread-local connection -> reconnects cleanly on sqlite3.Error
        conn = route_cache.get_db_connection()
        conn.close()
        stale = route_cache.get_route_variants("500T", max_age_seconds=None)
        assert len(stale) == 1

    def test_memory_fallback_when_disk_unwritable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "route_cache_path", "/nonexistent/readonly/routes.db")
        route_cache.close_all_connections()

        orig_open = route_cache._open_route_conn

        def fake_open(target: str, *, uri: bool) -> sqlite3.Connection:
            if not uri:
                raise OSError("Read-only file system")
            return orig_open(target, uri=uri)

        monkeypatch.setattr(route_cache, "_open_route_conn", fake_open)
        try:
            route_cache.upsert_catalog([{"hat_kodu": "14M", "name": "KADIKÖY - YENİ CAMİİ"}])
            stats = route_cache.get_cache_stats()
            assert stats["is_memory"] is True
            assert stats["fallback_reason"] == "memory_fallback"
            assert stats["catalog_count"] == 1
        finally:
            route_cache.close_all_connections()


class TestRoutesSquidPersistenceAndEnrichment:
    @pytest.mark.asyncio
    async def test_metadata_persists_serves_fresh_and_falls_back_stale(self) -> None:
        raw_meta = [
            {
                "variant_code": "14M_G_D0",
                "direction": 0,
                "direction_name": "KADIKÖY - YENİ CAMİİ",
                "full_name": "0 KADIKÖY - YENİ CAMİİ Gidiş",
                "depar_no": 0,
                "hat_id": 140,
            }
        ]
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                new=AsyncMock(return_value=raw_meta),
            ) as mock_meta,
        ):
            first = await routes_router.get_route_metadata("14M")
        assert len(first) == 1
        assert mock_meta.await_count == 1
        assert route_cache.get_cached_hat_id("14M") == 140

        # Clear RAM cache -> second call serves from fresh routes.db with 0 upstream calls
        _store.clear()
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                new=AsyncMock(side_effect=AssertionError("should not hit upstream")),
            ),
        ):
            second = await routes_router.get_route_metadata("14M")
        assert second[0]["variant_code"] == "14M_G_D0"

        # Age disk record >30d and fail upstream -> stale routes.db fallback succeeds
        _store.clear()
        route_cache.upsert_route_variants("14M", raw_meta, updated_at=time.time() - 40 * 86400)
        mock_iett = MagicMock()
        mock_iett.get_route_metadata = AsyncMock(side_effect=IettApiError("soap down"))
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                new=AsyncMock(side_effect=NtcApiError("ntc down")),
            ),
            patch("app.routers.routes.IettClient", return_value=mock_iett),
        ):
            stale_res = await routes_router.get_route_metadata("14M")
        assert stale_res[0]["hat_id"] == 140

        # ExternalNtcApiBudgetError MUST propagate (never swallowed into stale fallback)
        _store.clear()
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch(
                "app.routers.routes.ntcapi_client.get_route_metadata",
                new=AsyncMock(side_effect=ExternalNtcApiBudgetError("budget")),
            ),
            pytest.raises(ExternalNtcApiBudgetError),
        ):
            await routes_router.get_route_metadata("14M")

    @pytest.mark.asyncio
    async def test_stops_persist_serve_fresh_and_enrich_route_buses_o1(self) -> None:
        raw_g = [
            {
                "route_code": "15F_G_D0",
                "stop_code": "260211",
                "stop_name": "KAVACIK SAPAĞI",
                "sequence": 12,
                "lat": 41.089,
                "lon": 29.088,
                "district": "Beykoz",
                "direction_letter": "G",
            }
        ]
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch(
                "app.routers.routes.ntcapi_client.get_route_stops",
                new=AsyncMock(side_effect=[raw_g, []]),
            ) as mock_stops,
        ):
            stops = await routes_router.get_route_stops("15F")
        assert len(stops) == 1
        assert mock_stops.await_count == 2

        # Clear RAM -> serves fresh from routes.db without upstream calls
        _store.clear()
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch(
                "app.routers.routes.ntcapi_client.get_route_stops",
                new=AsyncMock(side_effect=AssertionError("should not hit upstream")),
            ),
        ):
            stops_disk = await routes_router.get_route_stops("15F")
        assert stops_disk[0]["stop_code"] == "260211"

        # Seed hat_id in route_cache -> fetch_route_buses_data skips get_route_metadata
        # and enriches last_stop_code / last_stop_name in O(1)
        route_cache.upsert_catalog([{"hat_kodu": "15F", "name": "BEYKOZ - KADIKÖY", "hat_id": 150}])
        assert stops_router._lookup_warm_route_name("15F") == "BEYKOZ - KADIKÖY"

        fake_bus = BusPosition(
            kapino="C-1080",
            latitude=41.089,
            longitude=29.088,
            last_seen="2026-12-25 12:00:00",
            route_code="15F",
            route_variant="15F_G_D0",
            direction_letter="G",
            stop_sequence=12,
            last_stop_passed_at="2026-12-25 11:58:00",
            last_stop_passed_age_s=120,
        )
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch(
                "app.routers.routes.get_route_metadata",
                new=AsyncMock(side_effect=AssertionError("should use cached hat_id")),
            ),
            patch(
                "app.routers.routes.ntcapi_client.get_route_buses_ybs",
                new=AsyncMock(return_value=[fake_bus]),
            ),
        ):
            buses = await routes_router.fetch_route_buses_data("15F")

        assert len(buses) == 1
        assert buses[0].last_stop_code == "260211"
        assert buses[0].last_stop_name == "KAVACIK SAPAĞI"


class TestRouteTrickleLoop:
    @pytest.mark.asyncio
    async def test_trickle_warms_one_route_when_idle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "enable_route_cache_trickle", True)
        monkeypatch.setattr(settings, "route_cache_trickle_min_seconds", 0)
        monkeypatch.setattr(settings, "route_cache_trickle_max_seconds", 0)
        monkeypatch.setattr(settings, "route_cache_trickle_block_sleep_seconds", 60)

        stop_ev = asyncio.Event()
        mock_iett = MagicMock()
        mock_iett.get_all_routes = AsyncMock(
            return_value=[RouteSearchResult(hat_kodu="15F", name="BEYKOZ - KADIKÖY")]
        )

        async def fake_stops(hat_kodu: str, direction: str, session: Any) -> list[dict[str, Any]]:
            if direction == "D":
                stop_ev.set()
                return []
            return [
                {
                    "route_code": "15F_G_D0",
                    "stop_code": "260211",
                    "stop_name": "KAVACIK",
                    "sequence": 1,
                    "lat": 41.089,
                    "lon": 29.088,
                    "district": "Beykoz",
                    "direction_letter": "G",
                }
            ]

        with (
            patch("app.deps.get_session", return_value=MagicMock()),
            patch("app.services.iett_client.IettClient", return_value=mock_iett),
            patch(
                "app.services.ntcapi_client.get_governor_status",
                return_value={"in_window_requests": 0, "cooldown_active": False},
            ),
            patch(
                "app.services.ntcapi_client.get_route_metadata",
                new=AsyncMock(
                    return_value=[
                        {
                            "variant_code": "15F_G_D0",
                            "direction": 0,
                            "direction_name": "BEYKOZ - KADIKÖY",
                            "full_name": "0 BEYKOZ - KADIKÖY Gidiş",
                            "depar_no": 0,
                            "hat_id": 150,
                        }
                    ]
                ),
            ),
            patch(
                "app.services.ntcapi_client.get_route_stops", new=AsyncMock(side_effect=fake_stops)
            ),
        ):
            await asyncio.wait_for(route_cache.route_trickle_loop(stop_ev), timeout=3.0)

        assert route_cache.get_cached_hat_id("15F") == 150
        assert route_cache.resolve_variant_stop("15F_G_D0", 1) == ("260211", "KAVACIK")

    @pytest.mark.asyncio
    async def test_trickle_sleeps_block_duration_on_429(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "enable_route_cache_trickle", True)
        monkeypatch.setattr(settings, "route_cache_trickle_min_seconds", 0)
        monkeypatch.setattr(settings, "route_cache_trickle_max_seconds", 0)
        monkeypatch.setattr(settings, "route_cache_trickle_block_sleep_seconds", 21600)

        route_cache.upsert_catalog([{"hat_kodu": "500T", "name": "TUZLA - LEVENT"}])
        stop_ev = asyncio.Event()
        sleeps: list[float] = []

        async def fake_sleep(seconds: float, ev: asyncio.Event | None) -> bool:
            sleeps.append(seconds)
            if seconds >= 21600:
                stop_ev.set()
                return True
            return False

        with (
            patch("app.deps.get_session", return_value=MagicMock()),
            patch(
                "app.services.ntcapi_client.get_governor_status",
                return_value={"in_window_requests": 1, "cooldown_active": False},
            ),
            patch(
                "app.services.ntcapi_client.get_route_metadata",
                new=AsyncMock(side_effect=NtcApiRateLimitError("Service call blocked 429")),
            ),
            patch("app.services.route_cache._sleep_or_stop", new=AsyncMock(side_effect=fake_sleep)),
        ):
            await asyncio.wait_for(route_cache.route_trickle_loop(stop_ev), timeout=3.0)

        assert 21600.0 in sleeps

    @pytest.mark.asyncio
    async def test_trickle_skips_when_server_busy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "enable_route_cache_trickle", True)
        monkeypatch.setattr(settings, "route_cache_trickle_min_seconds", 0)
        monkeypatch.setattr(settings, "route_cache_trickle_max_seconds", 0)

        route_cache.upsert_catalog([{"hat_kodu": "500T", "name": "TUZLA - LEVENT"}])
        stop_ev = asyncio.Event()
        calls = 0

        async def fake_sleep(seconds: float, ev: asyncio.Event | None) -> bool:
            nonlocal calls
            calls += 1
            if calls >= 2:
                stop_ev.set()
                return True
            return False

        with (
            patch(
                "app.services.ntcapi_client.get_governor_status",
                return_value={"in_window_requests": 5, "cooldown_active": False},
            ),
            patch(
                "app.services.ntcapi_client.get_route_metadata",
                new=AsyncMock(side_effect=AssertionError("must not warm when busy")),
            ),
            patch("app.services.route_cache._sleep_or_stop", new=AsyncMock(side_effect=fake_sleep)),
        ):
            await asyncio.wait_for(route_cache.route_trickle_loop(stop_ev), timeout=3.0)
