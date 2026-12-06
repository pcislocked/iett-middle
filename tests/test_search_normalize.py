"""Tests for BUG-05: Turkish-aware search normalization, ranking, and in-memory index."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

import app.deps as deps
import app.routers.routes as routes_router
import app.services.cache as cache_mod
import app.services.stop_cache as stop_cache
from app.main import app
from app.models.route import RouteSearchResult
from app.models.stop import NearbyStop
from app.services.iett_client import IettApiError, IettClient
from app.utils.search_normalize import (
    compact_key,
    fold_turkish,
    route_query_variants,
    score_match,
    tokenize,
    turkish_upper,
)


def test_fold_and_compact_turkish():
    assert fold_turkish("İSTANBUL IĞDIR ŞİŞLİ ÖĞRENCİ ÇAĞLAYAN ÜSKÜDAR") == (
        "istanbul igdir sisli ogrenci caglayan uskudar"
    )
    assert compact_key("E-3 SABİHA GÖKÇEN - LEVENT") == "e3sabihagokcenlevent"
    assert compact_key("Sabıha Gökçen İİİİ") == "sabihagokceniiii"
    assert compact_key("E 58") == "e58"
    assert compact_key("E-58") == "e58"
    assert compact_key("E58") == "e58"
    assert tokenize("E-3 SABİHA GÖKÇEN - LEVENT") == ["e", "3", "sabiha", "gokcen", "levent"]
    assert turkish_upper("şişli kadıköy") == "ŞİŞLİ KADIKÖY"


def test_route_query_variants_and_linear_time():
    assert "E-58" in route_query_variants("E 58")
    assert "E-58" in route_query_variants("E58")
    assert route_query_variants("   ") == []

    # ReDoS regression guard: long pathological inputs must complete in milliseconds
    t0 = time.monotonic()
    for payload in ("E " + "1" * 10_000 + "!", "E" + "1" * 10_000 + "!", "AB" + "9" * 10_000 + "-"):
        assert len(route_query_variants(payload)) >= 1
    assert time.monotonic() - t0 < 0.5


def test_score_match_tiers_tiebreakers_and_noise_suppression():
    # Exact code match beats prefix and substring
    s_exact = score_match("E 58", "E-58", "ESENKENT - MECİDİYEKÖY")
    assert s_exact is not None and s_exact[0] == 0

    s_14 = score_match("14", "14", "KADIKÖY")
    s_14m = score_match("14", "14M", "KAVACIK - KADIKÖY")
    s_114 = score_match("14", "114", "TEST")
    assert s_14 is not None and s_14m is not None and s_114 is not None
    assert s_14 < s_14m < s_114

    # Exact stop name beats longer prefix-matching stop even when its stop_code is numerically larger
    s_exact_name = score_match("kadikoy", "301234", "KADIKÖY")
    s_prefix_short = score_match("kadikoy", "200001", "KADIKÖY RIHTIM")
    s_prefix_long = score_match("kadikoy", "100001", "KADIKÖY ANADOLU LİSESİ")
    assert s_exact_name is not None and s_prefix_short is not None and s_prefix_long is not None
    assert s_exact_name < s_prefix_short < s_prefix_long

    # Out-of-order multi-token match
    s_multi = score_match("levent sabiha", "E-3", "SABİHA GÖKÇEN - LEVENT")
    assert s_multi is not None and s_multi[0] == 4

    # Glued compact match
    s_glued = score_match("sabihagokcen", "E-3", "SABİHA GÖKÇEN - LEVENT")
    assert s_glued is not None and s_glued[0] == 3

    # No cross-boundary code+name false match ('14A' + 'KADIKÖY' must NOT match 'aka')
    assert score_match("aka", "14A", "KADIKÖY") is None

    # Short split route-code query ('E-3') must NOT match unrelated routes via loose 1-char splits
    assert score_match("E-3", "E-3", "SABİHA GÖKÇEN - LEVENT") is not None
    assert score_match("E-3", "34A", "BEŞİKTAŞ") is None
    assert score_match("E-3", "34A", "EDİRNEKAPI") is None
    assert score_match("E-3", "E-58", "ESENKENT") is None

    # Punctuation-only query matches nothing
    assert score_match("---", "E-58", "ESENKENT") is None


@pytest.mark.asyncio
async def test_get_all_routes_defensive_parsing_and_error():
    client = IettClient(MagicMock())
    client.mobiett._post_service = AsyncMock(
        return_value=[
            {"HAT_HAT_KODU": " E-58 ", "HAT_HAT_ADI": " ESENKENT "},
            {"HAT_HAT_KODU": "E-58", "HAT_HAT_ADI": "DUPLICATE"},
            {"HAT_HAT_KODU": "", "HAT_HAT_ADI": "BLANK"},
            {"HAT_HAT_KODU": None, "HAT_HAT_ADI": "NONE"},
            "not-a-dict",
            {"HAT_HAT_KODU": 14, "HAT_HAT_ADI": None},
        ]
    )
    routes = await client.get_all_routes()
    assert [(r.hat_kodu, r.name) for r in routes] == [("E-58", "ESENKENT"), ("14", "")]

    client.mobiett._post_service = AsyncMock(return_value={"unexpected": True})
    assert await client.get_all_routes() == []

    client.mobiett._post_service = AsyncMock(side_effect=RuntimeError("boom"))
    with pytest.raises(IettApiError):
        await client.get_all_routes()


@pytest.mark.asyncio
async def test_routes_search_matches_e58_space_glued_and_turkish_catalog():
    cache_mod._store.clear()
    routes_router._catalog_fail_until = 0.0
    catalog = [
        RouteSearchResult(hat_kodu="E-58", name="ESENKENT BAHÇEŞEHİR - MECİDİYEKÖY"),
        RouteSearchResult(hat_kodu="E-3", name="SABİHA GÖKÇEN HAVALİMANI - 4. LEVENT METRO"),
        RouteSearchResult(hat_kodu="500T", name="TUZLA ŞİFA MAHALLESİ - 4. LEVENT METRO"),
        RouteSearchResult(hat_kodu="14M", name="KAVACIK YENİ CAMİİ - KADIKÖY"),
    ]
    mock_client = MagicMock()
    mock_client.get_all_routes = AsyncMock(return_value=catalog)
    mock_client.search_routes = AsyncMock(return_value=[])

    try:
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=mock_client),
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                for q in ("E 58", "E58", "e-58"):
                    resp = await client.get("/v1/routes/search", params={"q": q})
                    assert resp.status_code == 200
                    data = resp.json()
                    assert data and data[0]["hat_kodu"] == "E-58"

                for q in ("Sabıha Gökçen", "sabihagokcen", "levent sabiha"):
                    resp = await client.get("/v1/routes/search", params={"q": q})
                    assert resp.status_code == 200
                    codes = [item["hat_kodu"] for item in resp.json()]
                    assert "E-3" in codes

                resp_500 = await client.get("/v1/routes/search", params={"q": "500 t"})
                assert resp_500.status_code == 200
                assert resp_500.json()[0]["hat_kodu"] == "500T"
    finally:
        routes_router._catalog_fail_until = 0.0
        cache_mod._store.clear()


@pytest.mark.asyncio
async def test_routes_search_fallback_variants_cooldown_and_502():
    cache_mod._store.clear()
    routes_router._catalog_fail_until = 0.0
    mock_client = MagicMock()
    mock_client.get_all_routes = AsyncMock(side_effect=IettApiError("catalog down"))

    async def _fake_search(variant: str):
        if variant == "E-58":
            return [RouteSearchResult(hat_kodu="E-58", name="ESENKENT - MECİDİYEKÖY")]
        return []

    mock_client.search_routes = AsyncMock(side_effect=_fake_search)

    try:
        with (
            patch("app.routers.routes.get_session", return_value=MagicMock()),
            patch("app.routers.routes.IettClient", return_value=mock_client),
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                r1 = await client.get("/v1/routes/search", params={"q": "E 58"})
                assert r1.status_code == 200
                assert r1.json()[0]["hat_kodu"] == "E-58"
                assert mock_client.get_all_routes.await_count == 1

                # Second request during negative cooldown should not re-hit get_all_routes
                mock_client.search_routes = AsyncMock(side_effect=IettApiError("search down"))
                r2 = await client.get("/v1/routes/search", params={"q": "E 99"})
                assert r2.status_code == 502
                assert mock_client.get_all_routes.await_count == 1
    finally:
        routes_router._catalog_fail_until = 0.0
        cache_mod._store.clear()


@pytest.mark.asyncio
async def test_stops_search_in_memory_turkish_order_independent_and_typo_no_502():
    cache_mod._store.clear()
    deps.clear_stop_store()
    deps.update_stop_index(
        [
            NearbyStop(
                stop_code="218882",
                stop_name="KAVACIK MEZARLIK",
                latitude=41.09,
                longitude=29.09,
                district="BEYKOZ",
                direction="BEYKOZ YÖNÜ",
            ),
            NearbyStop(
                stop_code="301234",
                stop_name="SABİHA GÖKÇEN HAVALİMANI",
                latitude=40.89,
                longitude=29.31,
                district="PENDİK",
                direction="KADIKÖY",
            ),
        ]
    )
    failing_client = MagicMock()
    failing_client.search_stops = AsyncMock(side_effect=IettApiError("mobiett down"))
    try:
        with (
            patch("app.routers.stops.get_session", return_value=MagicMock()),
            patch("app.routers.stops.IettClient", return_value=failing_client),
        ):
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                r1 = await client.get("/v1/stops/search", params={"q": "Sabıha Gökçen"})
                assert r1.status_code == 200
                assert r1.json()[0]["dcode"] == "301234"

                r2 = await client.get("/v1/stops/search", params={"q": "mezarlik kavacik"})
                assert r2.status_code == 200
                assert r2.json()[0]["dcode"] == "218882"

                # Full index loaded: typo returns 200 [] without calling Mobiett or 502
                r3 = await client.get("/v1/stops/search", params={"q": "zzzznonexistent"})
                assert r3.status_code == 200
                assert r3.json() == []
                failing_client.search_stops.assert_not_awaited()
    finally:
        deps.clear_stop_store()
        cache_mod._store.clear()


def test_record_stops_batch_backfills_search_index_on_name_update():
    deps.clear_stop_store()
    try:
        deps.record_stops_batch(
            [{"stop_code": "555111", "stop_name": "", "latitude": 41.0, "longitude": 29.0}],
            persist=False,
        )
        assert deps.search_stops_in_memory("Üsküdar İskele") == []

        deps.record_stops_batch(
            [{"stop_code": "555111", "stop_name": "ÜSKÜDAR İSKELE"}],
            persist=False,
        )
        matches = deps.search_stops_in_memory("uskudar iskele")
        assert len(matches) == 1
        assert matches[0]["stop_code"] == "555111"
    finally:
        deps.clear_stop_store()


def test_stop_cache_search_scores_all_candidates_past_100_rows(monkeypatch):
    monkeypatch.setattr("app.config.settings.stop_cache_path", ":memory:")
    stop_cache.close_connection()
    try:
        rows = [
            {
                "stop_code": f"{100000 + i}",
                "stop_name": f"KADIKÖY EK DURAK {i:03d}",
                "latitude": 40.99,
                "longitude": 29.02,
            }
            for i in range(110)
        ]
        rows.append(
            {
                "stop_code": "399999",
                "stop_name": "KADIKÖY",
                "latitude": 40.99,
                "longitude": 29.02,
            }
        )
        stop_cache.upsert_stops_batch(rows)
        results = stop_cache.search_stops("kadikoy", limit=10)
        assert results
        assert results[0]["stop_code"] == "399999"
    finally:
        stop_cache.close_connection()
