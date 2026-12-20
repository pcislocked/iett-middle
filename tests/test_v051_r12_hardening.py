"""Deterministic regression tests for v0.5.1 Astra Round 12 hardening fixes (H1–H3, M1–M6)."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from fastapi.testclient import TestClient

from app import deps
from app.config import settings
from app.main import app
from app.models.bus import BusPosition
from app.services import iett_scraper, ntcapi_client, vehicle_cache
from app.services.cache import _store
from app.services.soap_router import SoapRouteManager


class _FakeBinaryResponse:
    """Minimal aiohttp-like binary response for strict wire decoding tests."""

    def __init__(
        self,
        body: bytes,
        status: int = 200,
        charset: str = "utf-8",
        content_type: str = "text/html",
    ) -> None:
        self.status = status
        self.reason = "OK" if status < 400 else "ERR"
        self.headers: dict[str, str] = {"content-type": f"{content_type}; charset={charset}"}
        self.charset = charset
        self._body = body
        self.content = self._make_stream()

    def _make_stream(self):
        body = self._body
        sent = False

        class _Stream:
            async def readany(self) -> bytes:
                nonlocal sent
                if sent:
                    return b""
                sent = True
                return body

        return _Stream()

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class TestV051R12Hardening:
    @pytest.mark.asyncio
    async def test_returning_vehicle_cannot_reclaim_reassigned_live_plate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H1: Returning vehicle without a plate never reclaims a plate reassigned to another live bus."""
        deps.clear_fleet_store()
        _store.clear()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()

        # 1. C-466 owns 34 ABC 99
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 ABC 99",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)

        # 2. Next full snapshot contains ONLY C-467, which now owns 34 ABC 99
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 ABC 99",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:01:00",
                    route_code="15F",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert deps._live_plate_owner.get("34ABC99") == "C467"
        assert "C466" not in deps._known_plate_mappings

        # 3. YBS rediscovers C-466 without a plate via /v1/routes/500T/buses
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.routers.routes.get_route_metadata",
            AsyncMock(return_value=[{"hat_id": 500}]),
        )
        monkeypatch.setattr(
            ntcapi_client,
            "get_route_buses_ybs",
            AsyncMock(
                return_value=[
                    BusPosition(
                        kapino="C-466",
                        plate=None,
                        latitude=41.03,
                        longitude=29.03,
                        last_seen="10:02:00",
                        route_code="500T",
                    )
                ]
            ),
        )

        client = TestClient(app)
        route_resp = client.get("/v1/routes/500T/buses")
        assert route_resp.status_code == 200
        buses = route_resp.json()
        assert len(buses) == 1
        assert buses[0]["kapino"] == "C-466"
        assert buses[0]["plate"] is None

        # /v1/fleet/34ABC99 MUST still return C-467 (not C-466)
        fleet_resp = client.get("/v1/fleet/34ABC99")
        assert fleet_resp.status_code == 200
        assert fleet_resp.json()["kapino"] == "C-467"
        assert deps._fleet["C-466"]["plate"] is None
        assert deps._fleet["C-467"]["plate"] == "34 ABC 99"

    @pytest.mark.asyncio
    async def test_same_plate_confirmation_advances_observation_timestamp(self) -> None:
        """H2: Same-plate confirmations on older-position updates advance accepted plate timestamp."""
        for is_full in (True, False):
            deps.clear_fleet_store()
            vehicle_cache.reopen_connection()
            vehicle_cache.clear_cache()

            # 1. Plate A observed at 10:00:00
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 AAA 01",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="10:00:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )
            await deps.flush_plate_writes(timeout=3.0)
            gen_before = deps.get_fleet_generation()
            rev_before = deps.get_plate_mapping_revision()

            # 2. Position-only update at 10:00:30
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate=None,
                        latitude=41.03,
                        longitude=29.03,
                        last_seen="10:00:30",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=False,
                expected_gen=gen_before,
                expected_plate_rev=rev_before,
            )
            assert deps._known_plate_obs_ts["C466"] == "10:00:00"

            # 3. Same-plate confirmation for Plate A arrives at 10:00:20 (older than 10:00:30 position)
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 AAA 01",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:00:20",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=is_full,
                expected_gen=gen_before,
                expected_plate_rev=rev_before,
            )
            assert deps._known_plate_obs_ts["C466"] == "10:00:20"
            assert deps._fleet["C-466"]["last_seen"] == "10:00:30"

            # 4. Delayed Plate B arrives at 10:00:10 -> MUST be rejected because Plate A was confirmed at 10:00:20
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 BBB 02",
                        latitude=41.015,
                        longitude=29.015,
                        last_seen="10:00:10",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=is_full,
            )
            await deps.flush_plate_writes(timeout=3.0)
            assert deps._fleet["C-466"]["plate"] == "34 AAA 01"
            veh = vehicle_cache.get_vehicle("C-466")
            assert veh is not None and veh["plate"] == "34 AAA 01"

    def test_historical_alias_eviction_is_linear_on_large_fleet(self) -> None:
        """H3: O(1) reverse historical plate index keeps large warm fleet updates fast (no quadratic scan)."""
        deps.clear_fleet_store()
        deps._plate_persist_closed = True
        try:
            # Seed 300 historical aliases
            hist_buses = [
                BusPosition(
                    kapino=f"H-{i:04d}",
                    plate=None,
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
                for i in range(300)
            ]
            deps.update_fleet(hist_buses, is_full_snapshot=True)
            for i in range(300):
                deps.record_plate_mapping(f"H-{i:04d}", f"34 HS {1000 + i}", is_historical=True)
            assert len(deps._historical_plate_owners) == 300

            # Warm update of 2,000 live buses (including 50 claiming plates from historical aliases)
            live_buses = [
                BusPosition(
                    kapino=f"L-{i:04d}",
                    plate=f"34 HS {1000 + i}" if i < 50 else f"34 LV {2000 + i}",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:01:00",
                    route_code="15F",
                )
                for i in range(2000)
            ]

            # Wrap _historical_plate_owners in a dict that forbids full-table iteration so
            # we deterministically enforce O(1) per-plate lookup (not O(N * H) quadratic scans),
            # independent of CPU load or coverage instrumentation overhead.
            class _NoFullScanDict(dict):
                def items(self):  # type: ignore[override]
                    raise AssertionError(
                        "Quadratic full scan of _historical_plate_owners forbidden"
                    )

                def __iter__(self):  # type: ignore[override]
                    raise AssertionError(
                        "Quadratic iteration over _historical_plate_owners forbidden"
                    )

            deps._historical_plate_owners = _NoFullScanDict(deps._historical_plate_owners)
            deps.update_fleet(live_buses, is_full_snapshot=True)

            assert deps._live_plate_owner["34HS1000"] == "L0000"
            assert "34HS1000" not in deps._historical_plate_owners
        finally:
            deps._historical_plate_owners = {}
            deps.reopen_plate_writes()
            deps.clear_fleet_store()

    @pytest.mark.asyncio
    async def test_arrival_memo_and_route_cache_revalidate_live_ownership(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M1: Arrivals memo/cache and route buses cache revalidate plates against current live ownership."""
        deps.clear_fleet_store()
        _store.clear()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()

        # SQLite historically maps C-466 -> 34 ABC 99
        vehicle_cache.upsert_vehicle("C-466", plate="34 ABC 99")

        monkeypatch.setattr("app.routers.stops.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            ntcapi_client,
            "get_stop_arrivals",
            AsyncMock(
                return_value=[
                    {
                        "hatkodu": "500T",
                        "hatadi": "TUZLA",
                        "dakika": 3,
                        "saat": "10:03",
                        "kapino": "C-466",
                        "son_konum_saati": "10:00:00",
                    },
                    {
                        "hatkodu": "15F",
                        "hatadi": "KADIKÖY",
                        "dakika": 5,
                        "saat": "10:05",
                        "kapino": "C-467",
                        "son_konum_saati": "10:00:05",
                    },
                ]
            ),
        )
        # During the same request, live bus location resolves C-467 to 34 ABC 99
        monkeypatch.setattr(
            ntcapi_client,
            "get_bus_location",
            AsyncMock(
                return_value={
                    "kapino": "C-467",
                    "plate": "34 ABC 99",
                    "lat": 41.02,
                    "lon": 29.02,
                    "speed": 20,
                    "ts": "10:00:05",
                }
            ),
        )

        client = TestClient(app)
        # Case A: Same arrivals request must strip C-466's historical memo plate after C-467 claims it live
        r1 = client.get("/v1/stops/225652/arrivals")
        assert r1.status_code == 200
        by_k = {row["kapino"]: row["plate"] for row in r1.json()}
        assert by_k["C-467"] == "34 ABC 99"
        assert by_k["C-466"] is None

        # Case B: Cached arrival hit must strip a plate after another vehicle claims it live
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-468",
                    plate="34 ABC 99",
                    latitude=41.03,
                    longitude=29.03,
                    last_seen="10:01:00",
                    route_code="14M",
                )
            ],
            is_full_snapshot=True,
        )
        r2 = client.get("/v1/stops/225652/arrivals")
        assert r2.status_code == 200
        by_k2 = {row["kapino"]: row["plate"] for row in r2.json()}
        assert by_k2["C-467"] is None

        # Case C: Cached /v1/routes/500T/buses response must also strip a displaced plate on cache hit
        deps.clear_fleet_store()
        _store.clear()
        vehicle_cache.clear_cache()
        vehicle_cache.upsert_vehicle("C-466", plate="34 DEF 88")

        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.routers.routes.get_route_metadata",
            AsyncMock(return_value=[{"hat_id": 500}]),
        )
        monkeypatch.setattr(
            ntcapi_client,
            "get_route_buses_ybs",
            AsyncMock(
                return_value=[
                    BusPosition(
                        kapino="C-466",
                        plate=None,
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="10:00:00",
                        route_code="500T",
                    )
                ]
            ),
        )
        rr1 = client.get("/v1/routes/500T/buses")
        assert rr1.status_code == 200
        assert rr1.json()[0]["plate"] == "34 DEF 88"

        # Now C-467 claims 34 DEF 88 live -> cached /v1/routes/500T/buses hit MUST strip C-466's stale alias
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 DEF 88",
                    latitude=41.04,
                    longitude=29.04,
                    last_seen="10:00:05",
                    route_code="15F",
                )
            ],
            is_full_snapshot=False,
        )
        rr2 = client.get("/v1/routes/500T/buses")
        assert rr2.status_code == 200
        assert rr2.json()[0]["kapino"] == "C-466"
        assert rr2.json()[0]["plate"] is None

    def test_equal_timestamps_and_frozen_poll_recovery(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M2: Equal timestamps return exact 0.0 for fractional elapsed times; frozen hourly polls recover."""
        # Part A: Fractional elapsed times on equal timestamps produce exact 0.0 (zero float drift)
        assert (
            deps._observation_time_diff_seconds("10:00:00", "10:00:00", elapsed_seconds=0.1) == 0.0
        )
        assert (
            deps._observation_time_diff_seconds("10:00:00", "10:00:00", elapsed_seconds=0.3) == 0.0
        )
        assert not deps._is_strictly_newer_observation("10:00:00", "10:00:00", elapsed_seconds=0.1)
        assert not deps._is_strictly_older_observation("10:00:00", "10:00:00", elapsed_seconds=0.3)

        # Concurrent equal-timestamp plate overwrite with elapsed=0.1 MUST be rejected
        deps.clear_fleet_store()
        clock = [5000.0]
        monkeypatch.setattr(deps.time, "monotonic", lambda: clock[0])
        rev_before = deps.get_plate_mapping_revision()
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 WIN 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        clock[0] = 5000.1
        res = deps.record_plate_mapping(
            "C-466",
            "34 LOS 02",
            expected_plate_rev=rev_before,
            observation_ts="10:00:00",
        )
        assert res == "34 WIN 01"
        assert deps._fleet["C-466"]["plate"] == "34 WIN 01"

        # Part B: Frozen 06:00:00 snapshot repeated hourly for 16h MUST accept fresh 22:00:00 observation
        deps.clear_fleet_store()
        clock[0] = 10_000.0
        for hour in range(16):
            clock[0] = 10_000.0 + hour * 3600.0
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 OLD 01",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="06:00:00",
                        route_code="500T",
                    )
                ],
                is_full_snapshot=True,
            )

        clock[0] = 10_000.0 + 16 * 3600.0
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 NEW 02",
                    latitude=41.05,
                    longitude=29.05,
                    last_seen="22:00:00",
                    route_code="15F",
                )
            ],
            is_full_snapshot=True,
        )
        assert deps._fleet["C-466"]["last_seen"] == "22:00:00"
        assert deps._fleet["C-466"]["latitude"] == 41.05
        assert deps._fleet["C-466"]["plate"] == "34 NEW 02"

    @pytest.mark.asyncio
    async def test_arac_replacement_invalidates_historical_ram_alias(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M3: ARAC replacement updates/invalidates obsolete historical RAM alias & reverse index."""
        deps.clear_fleet_store()
        _store.clear()
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()

        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate=None,
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        assert deps.record_plate_mapping("C-466", "34 ABC 99", is_historical=True) == "34 ABC 99"

        # ARAC supplies replacement plate 34 NEW 12
        await deps.persist_arac_vehicles_batch(
            [{"doorNumber": "C-466", "plate": "34 NEW 12", "value": "hash-12"}]
        )

        client = TestClient(app)
        # Old historical plate MUST return 404; new ARAC plate MUST return 200
        old_lookup = client.get("/v1/fleet/34ABC99")
        assert old_lookup.status_code == 404
        new_lookup = client.get("/v1/fleet/34NEW12")
        assert new_lookup.status_code == 200
        assert new_lookup.json()["kapino"] == "C-466"
        assert new_lookup.json()["plate"] == "34 NEW 12"

        # Uncached route request must return the new plate (not the old historical plate)
        monkeypatch.setattr("app.routers.routes.get_session", lambda: MagicMock())
        monkeypatch.setattr(
            "app.routers.routes.get_route_metadata",
            AsyncMock(return_value=[{"hat_id": 500}]),
        )
        monkeypatch.setattr(
            ntcapi_client,
            "get_route_buses_ybs",
            AsyncMock(
                return_value=[
                    BusPosition(
                        kapino="C-466",
                        plate=None,
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:01:00",
                        route_code="500T",
                    )
                ]
            ),
        )
        route_resp = client.get("/v1/routes/500T/buses")
        assert route_resp.status_code == 200
        assert route_resp.json()[0]["plate"] == "34 NEW 12"

    @pytest.mark.asyncio
    async def test_invalid_wire_payload_preserves_gateway_health_and_stale_scraper_cache(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M4 & M5: Payload decode errors do not degrade SOAP transports or overwrite stale scraper caches."""
        # Part A (M4): Invalid UTF-8 HTTP 200 on direct does NOT mark direct unhealthy or cascade proxies
        router = SoapRouteManager()
        fake_session = MagicMock()
        fake_session.post = MagicMock(
            return_value=_FakeBinaryResponse(b"bad\xffsoap", status=200, content_type="text/xml")
        )
        with patch.object(settings, "soap_proxy_urls", "http://p1.local:8080,http://p2.local:8080"):
            with pytest.raises(UnicodeDecodeError):
                await router.post(
                    fake_session,
                    "https://api.ibb.gov.tr/iett/FiloDurum/SeferGerceklesme.asmx",
                    b"<xml/>",
                    {},
                    aiohttp.ClientTimeout(total=5),
                )
            assert fake_session.post.call_count == 1
            assert router._direct_healthy is True

            # Same when routed through proxy directly: does NOT mark proxy unhealthy or rotate to proxy #2
            router._direct_healthy = False
            router._last_direct_failure = time.monotonic()
            fake_session.post.reset_mock()
            fake_session.post.return_value = _FakeBinaryResponse(
                b"bad\xffsoap", status=200, content_type="text/xml"
            )
            with pytest.raises(UnicodeDecodeError):
                await router.post(
                    fake_session,
                    "https://api.ibb.gov.tr/iett/FiloDurum/SeferGerceklesme.asmx",
                    b"<xml/>",
                    {},
                    aiohttp.ClientTimeout(total=5),
                )
            assert fake_session.post.call_count == 1
            for ep in router._endpoints.values():
                assert ep.is_available() is True

        # Part B (M5): Scraper decoding errors preserve valid stale official announcements & footnotes
        _store.clear()
        good_ann_html = (
            b'<html><body><input id="totalItems" value="1" />'
            b'<a class="mini-news-row" href="/tr/Announcement/Detail/77">'
            b'<span class="date">20.12.2026</span>'
            b'<span class="info">Valid Notice</span></a></body></html>'
        )
        good_fn_html = (
            b'<html><body><table class="line-table"><thead><tr>'
            b'<th class="routedetailstartend">MERKEZ KALKIS</th></tr></thead>'
            b"<tbody><tr><td>06:10 (-1)</td></tr></tbody></table></body></html>"
        )
        ann_session = MagicMock()
        ann_session.post = MagicMock(return_value=_FakeBinaryResponse(good_ann_html))
        app.dependency_overrides[deps.get_session] = lambda: ann_session
        try:
            client = TestClient(app)
            r_ok = client.get("/v1/announcements/official?page=0")
            assert r_ok.status_code == 200
            assert r_ok.json()["total_items"] == 1

            # Expire fresh TTL while keeping stale TTL valid, then return corrupt wire bytes
            ann_entry = _store["announcements:official:0"]
            _store["announcements:official:0"] = (
                ann_entry[0],
                time.monotonic() - 10.0,
                time.monotonic() + 3600.0,
                ann_entry[3],
            )
            ann_session.post.return_value = _FakeBinaryResponse(b"corrupt\xffhtml")
            r_stale = client.get("/v1/announcements/official?page=0")
            assert r_stale.status_code == 200
            assert r_stale.json()["total_items"] == 1
            assert r_stale.json()["items"][0]["id"] == "77"
            # Even after background refresh completes, stale valid notice MUST remain intact
            r_after = client.get("/v1/announcements/official?page=0")
            assert r_after.status_code == 200
            assert r_after.json()["total_items"] == 1
        finally:
            app.dependency_overrides.pop(deps.get_session, None)

        fn_session = MagicMock()
        fn_session.post = MagicMock(return_value=_FakeBinaryResponse(good_fn_html))
        fn_ok = await iett_scraper.get_official_footnotes("500T", fn_session)
        assert "MERKEZ KALKIS" in fn_ok
        fn_entry = _store["official_notes:500T"]
        _store["official_notes:500T"] = (
            fn_entry[0],
            time.monotonic() - 10.0,
            time.monotonic() + 3600.0,
            fn_entry[3],
        )
        fn_session.post.return_value = _FakeBinaryResponse(b"corrupt\xfffootnotes")
        fn_stale = await iett_scraper.get_official_footnotes("500T", fn_session)
        assert "MERKEZ KALKIS" in fn_stale
        import asyncio

        await asyncio.sleep(0.05)
        fn_after = await iett_scraper.get_official_footnotes("500T", fn_session)
        assert "MERKEZ KALKIS" in fn_after

    def test_arac_suggest_handles_bad_charset_oversized_int_and_surrogates(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M6: /v1/arac/suggest degrades to SQLite fallback on unknown charset, huge int JSON, or lone surrogates."""
        vehicle_cache.reopen_connection()
        vehicle_cache.clear_cache()
        vehicle_cache.upsert_vehicle("C-999", plate="34 FALL 99")

        fake_session = MagicMock()
        monkeypatch.setattr(
            "app.routers.arac._get_shared_or_temp_session",
            lambda: (fake_session, False),
        )
        client = TestClient(app)

        # 0. Control: valid JSON with lowercase content-type header returns upstream ARAC suggestion
        good_json = b'{"isSuccess":true,"data":[{"doorNumber":"C-999","plate":"34 LIVE 99"}]}'
        fake_session.post = MagicMock(
            return_value=_FakeBinaryResponse(good_json, content_type="application/json")
        )
        r0 = client.get("/v1/arac/suggest?q=999")
        assert r0.status_code == 200
        assert r0.json() == [{"doorNumber": "C-999", "plate": "34 LIVE 99", "source": "arac"}]
        # Reset RAM + SQLite back to fallback value before testing failure modes
        deps.clear_fleet_store()
        vehicle_cache.clear_cache()
        vehicle_cache.upsert_vehicle("C-999", plate="34 FALL 99")

        # 1. Unknown charset -> LookupError translated to AracApiError -> SQLite fallback 200
        fake_session.post = MagicMock(
            return_value=_FakeBinaryResponse(
                b'{"isSuccess":true,"data":[]}',
                charset="unknown-charset-xyz",
                content_type="application/json",
            )
        )
        r1 = client.get("/v1/arac/suggest?q=999")
        assert r1.status_code == 200
        assert r1.json() == [{"doorNumber": "C-999", "plate": "34 FALL 99", "source": "cache"}]

        # 2. Oversized 5000-digit integer JSON -> ValueError caught cleanly -> SQLite fallback 200
        huge_int_json = ('{"isSuccess":true,"data":[{"id":' + ("9" * 5000) + "}]}").encode("utf-8")
        fake_session.post = MagicMock(
            return_value=_FakeBinaryResponse(huge_int_json, content_type="application/json")
        )
        r2 = client.get("/v1/arac/suggest?q=999")
        assert r2.status_code == 200
        assert r2.json() == [{"doorNumber": "C-999", "plate": "34 FALL 99", "source": "cache"}]

        # 3. Escaped lone surrogate in returned plate -> rejected cleanly -> SQLite fallback 200
        surrogate_json = (
            b'{"isSuccess":true,"data":[{"doorNumber":"C-999","plate":"34 AB\\ud800"}]}'
        )
        fake_session.post = MagicMock(
            return_value=_FakeBinaryResponse(surrogate_json, content_type="application/json")
        )
        r3 = client.get("/v1/arac/suggest?q=999")
        assert r3.status_code == 200
        assert r3.json() == [{"doorNumber": "C-999", "plate": "34 FALL 99", "source": "cache"}]
