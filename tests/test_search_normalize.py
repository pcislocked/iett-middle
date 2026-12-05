"""Tests for BUG-05: Turkish-aware search normalization, ranking, and in-memory index."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

import app.deps as deps
import app.services.cache as cache_mod
from app.main import app
from app.models.route import RouteSearchResult
from app.models.stop import NearbyStop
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


def test_route_query_variants():
    assert "E-58" in route_query_variants("E 58")
    assert "E-58" in route_query_variants("E58")
    assert route_query_variants("   ") == []


def test_score_match_tiers_and_ordering():
    # Exact code match beats prefix and substring
    s_exact = score_match("E 58", "E-58", "ESENKENT - MECİDİYEKÖY")
    assert s_exact is not None and s_exact[0] == 0

    s_14 = score_match("14", "14", "KADIKÖY")
    s_14m = score_match("14", "14M", "KAVACIK - KADIKÖY")
    s_114 = score_match("14", "114", "TEST")
    assert s_14 is not None and s_14m is not None and s_114 is not None
    assert s_14 < s_14m < s_114

    # Out-of-order multi-token match
    s_multi = score_match("levent sabiha", "E-3", "SABİHA GÖKÇEN - LEVENT")
    assert s_multi is not None and s_multi[0] == 2

    # Glued compact match
    s_glued = score_match("sabihagokcen", "E-3", "SABİHA GÖKÇEN - LEVENT")
    assert s_glued is not None and s_glued[0] == 3

    # Punctuation-only query matches nothing
    assert score_match("---", "E-58", "ESENKENT") is None


@pytest.mark.asyncio
async def test_routes_search_matches_e58_space_glued_and_turkish_catalog():
    cache_mod._store.clear()
    catalog = [
        RouteSearchResult(hat_kodu="E-58", name="ESENKENT BAHÇEŞEHİR - MECİDİYEKÖY"),
        RouteSearchResult(hat_kodu="E-3", name="SABİHA GÖKÇEN HAVALİMANI - 4. LEVENT METRO"),
        RouteSearchResult(hat_kodu="500T", name="TUZLA ŞİFA MAHALLESİ - 4. LEVENT METRO"),
        RouteSearchResult(hat_kodu="14M", name="KAVACIK YENİ CAMİİ - KADIKÖY"),
    ]
    mock_client = MagicMock()
    mock_client.get_all_routes = AsyncMock(return_value=catalog)
    mock_client.search_routes = AsyncMock(return_value=[])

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

    cache_mod._store.clear()


@pytest.mark.asyncio
async def test_stops_search_in_memory_turkish_and_order_independent():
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
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r1 = await client.get("/v1/stops/search", params={"q": "Sabıha Gökçen"})
            assert r1.status_code == 200
            assert r1.json()[0]["dcode"] == "301234"

            r2 = await client.get("/v1/stops/search", params={"q": "mezarlik kavacik"})
            assert r2.status_code == 200
            assert r2.json()[0]["dcode"] == "218882"
    finally:
        deps.clear_stop_store()
        cache_mod._store.clear()
