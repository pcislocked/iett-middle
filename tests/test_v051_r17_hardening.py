"""Round 17 hardening regression tests for iett-middle v0.5.1.

Covers:
- HIGH 1: Failed cold plate claim retains displace-others intent across restart while preserving hashes & sequence ordering.
- HIGH 2: Timestamp-less ownership transfer retains per-plate timestamp floor against older claims while allowing newer ones.
- HIGH 3: Invalidated door rejects all SQLite alias lookup paths (forward sync/async, batch, reverse fleet, ARAC hash/search) while preserving direct door matching.
- MEDIUM 1: Arrival request memo cannot resurrect a plate invalidated during sibling location lookup.
- MEDIUM 2: Shutdown holds exclusive retry scheduling and recovers cleanly across two transient clear failures.
- MEDIUM 3: Ordinary 24h RAM expiration preserves valid SQLite historical fallback while retaining in-flight revision protection.
- MEDIUM 4: Strict HTML validation rejects error+empty marker combos and malformed announcement hrefs (userinfo, invalid ports, whitespace hosts, %20 IDs).
- Performance: Mixed active + ARAC workload evicts via O(1) inactive pools without rescanning protected active fleet entries.
- Security: NTCAPI HTTP error exceptions exclude raw upstream bodies and bound diagnostic key lengths.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aioresponses import aioresponses
from starlette.requests import Request

import app.deps as deps
from app.models.bus import BusPosition
from app.routers import stops as stops_router
from app.services import arac_client, iett_scraper, ntcapi_client, vehicle_cache
from app.services.cache import _store
from app.services.iett_client import IettApiError
from app.services.iett_parser import (
    SoapPayloadError,
    parse_route_stops_html,
    parse_stop_arrivals_html,
)


def _make_request(path: str = "/v1/stops/301341/arrivals") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": [],
            "query_string": b"",
            "client": ("127.0.0.1", 12345),
        }
    )


class _CountingDict(dict[str, str]):
    """Dict subclass counting full dictionary iterations to verify O(1) inactive-pool eviction."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.iter_steps = 0

    def __iter__(self) -> Any:
        for k in super().__iter__():
            self.iter_steps += 1
            yield k


@pytest.fixture(autouse=True)
async def _isolated_r17_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    await deps.shutdown_plate_writes(timeout=2.0)
    deps.clear_fleet_store()
    _store.clear()
    vehicle_cache.close_connection()
    monkeypatch.setattr("app.config.settings.vehicle_cache_path", str(tmp_path / "r17_vehicles.db"))
    vehicle_cache.reopen_connection()
    vehicle_cache.get_db_connection()
    deps.reopen_plate_writes()
    yield
    await deps.shutdown_plate_writes(timeout=2.0)
    deps.clear_fleet_store()
    _store.clear()
    vehicle_cache.close_connection()
    deps.reopen_plate_writes()


class TestR17Hardening:
    @pytest.mark.asyncio
    async def test_failed_cold_claim_preserves_displacement_after_restart(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """HIGH 1: Failed live claim against cold SQLite owner retains displacement intent & preserves hash."""
        # 1. Seed A -> (P, HASH_A) exclusively in SQLite, then simulate restart (RAM empty)
        vehicle_cache.upsert_vehicles_batch(
            [{"door_number": "C-466", "plate": "34 CLD 01", "hash_value": "HASH_A"}]
        )
        deps.clear_fleet_store()
        deps.reopen_plate_writes()
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") == "34 CLD 01"

        orig_upsert = vehicle_cache.upsert_vehicles_batch
        fail_first = [True]

        def fail_once(items: list[dict[str, Any]], **kwargs: Any) -> None:
            if fail_first[0]:
                fail_first[0] = False
                raise sqlite3.OperationalError("database is locked")
            orig_upsert(items, **kwargs)

        monkeypatch.setattr(vehicle_cache, "upsert_vehicles_batch", fail_once)
        monkeypatch.setattr(deps, "_PLATE_CLEAR_RETRY_BASE_DELAY", 10.0)

        # 2. Live B claims P while A is absent from RAM -> transaction fails once
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 CLD 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:01:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert deps.PlateClearOp("displace_other", "C467", "34CLD01") in deps._deferred_plate_clears
        assert deps.PlateClearOp("door_not_plate", "C467", "34CLD01") in deps._deferred_plate_clears

        # 3. SQLite recovers and B changes to Q
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 NEW 02",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:02:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert not deps._deferred_plate_clears

        # 4. Simulate restart: cold A -> P must NOT return, while A's hash metadata is preserved
        deps.clear_fleet_store()
        deps.reopen_plate_writes()
        row_a = vehicle_cache.get_vehicle("C-466")
        assert row_a is not None
        assert row_a.get("plate") is None
        assert row_a.get("hash_value") == "HASH_A"
        assert vehicle_cache.get_vehicle("34CLD01") is None
        assert (vehicle_cache.get_vehicle("C-467") or {}).get("plate") == "34 NEW 02"

        # 5. Sequence ordering: a stale deferred displace-others clear (1 <= seq < committed_seq)
        # cannot erase a newer committed owner for the same plate.
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-469",
                    plate="34 SEQ 99",
                    latitude=41.00,
                    longitude=29.00,
                    last_seen="10:04:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-468",
                    plate="34 CLD 01",
                    latitude=41.03,
                    longitude=29.03,
                    last_seen="10:05:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert (vehicle_cache.get_vehicle("C-468") or {}).get("plate") == "34 CLD 01"
        committed_seq = deps._persisted_plate_seq["C468"]
        assert committed_seq >= 2
        stale_seq = committed_seq - 1
        assert stale_seq >= 1
        stale_op = deps.PlateClearOp("displace_other", "C467", "34CLD01")
        deps._set_clear_op(deps._deferred_plate_clears, stale_op, stale_seq)
        deps._merge_deferred_plate_clears()
        assert stale_op in deps._pending_plate_clears
        deps._schedule_plate_persist()
        await deps.flush_plate_writes(timeout=3.0)
        assert (vehicle_cache.get_vehicle("C-468") or {}).get("plate") == "34 CLD 01"
        assert not deps._deferred_plate_clears
        assert not deps._pending_plate_clears

    @pytest.mark.asyncio
    async def test_timestamp_less_transfer_retains_plate_timestamp_floor(self) -> None:
        """HIGH 2: A -> P @10:05, B -> P @N/A must still reject C -> P @10:03 and accept C -> P @10:06."""
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 FLR 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:05:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert deps._live_plate_owner.get("34FLR01") == "C466"

        # Timestamp-less transfer to B
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 FLR 01",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="N/A",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert deps._live_plate_owner.get("34FLR01") == "C467"

        # Older claim C -> P @10:03 MUST be rejected
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-468",
                    plate="34 FLR 01",
                    latitude=41.03,
                    longitude=29.03,
                    last_seen="10:03:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert deps._live_plate_owner.get("34FLR01") == "C467"
        assert deps._clean_fleet["C468"]["plate"] is None
        assert (vehicle_cache.get_vehicle("34FLR01") or {}).get("clean_kapino") == "C467"

        # Genuinely newer claim C -> P @10:06 MUST be accepted
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-468",
                    plate="34 FLR 01",
                    latitude=41.04,
                    longitude=29.04,
                    last_seen="10:06:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert deps._live_plate_owner.get("34FLR01") == "C468"
        assert deps._clean_fleet["C468"]["plate"] == "34 FLR 01"
        assert (vehicle_cache.get_vehicle("34FLR01") or {}).get("clean_kapino") == "C468"

    @pytest.mark.asyncio
    async def test_invalidated_door_rejects_all_sqlite_alias_paths(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """HIGH 3: Invalidated cold collision loser rejects forward, batch, reverse, and ARAC alias lookups."""
        # Seed cold A -> (Q, HASH_A) in SQLite only
        vehicle_cache.upsert_vehicles_batch(
            [{"door_number": "C-466", "plate": "34 QQQ 01", "hash_value": "HASH_A"}]
        )
        deps.clear_fleet_store()
        deps.reopen_plate_writes()

        # Fail SQLite clear so obsolete A -> Q remains in SQLite while RAM invalidates A
        def always_fail(items: list[dict[str, Any]], **kwargs: Any) -> None:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(vehicle_cache, "upsert_vehicles_batch", always_fail)
        monkeypatch.setattr(deps, "_PLATE_CLEAR_RETRY_BASE_DELAY", 10.0)

        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 PPP 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:01:00",
                    route_code="500T",
                ),
                BusPosition(
                    kapino="C-467",
                    plate="34 PPP 01",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:02:00",
                    route_code="500T",
                ),
            ],
            is_full_snapshot=False,
        )
        await deps.flush_plate_writes(timeout=3.0)

        # SQLite still holds stale A -> Q
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") == "34 QQQ 01"

        # 1. Batch plate lookup rejects stale Q
        assert await deps.get_plates_by_kapinos_async(["C-466"]) == {"C-466": None}
        # 2. Single sync and async plate lookups reject stale Q
        assert deps.get_plate_by_kapino("C-466") is None
        assert await deps.get_plate_by_kapino_async("C-466") is None
        # 3. Reverse fleet lookups reject stale plate alias Q, while direct door C-466 works
        assert deps.find_bus_in_fleet("34 QQQ 01") == (None, None)
        assert await deps.find_bus_in_fleet_async("34 QQQ 01") == (None, None)
        bus_direct, cap_direct = await deps.find_bus_in_fleet_async("C-466")
        assert bus_direct is not None and cap_direct == "C-466"

        # 4. ARAC hash lookup rejects stale SQLite alias Q, while direct door C-466 succeeds
        client = arac_client.AracClient(MagicMock())
        monkeypatch.setattr(
            client,
            "_post_json",
            AsyncMock(
                return_value={
                    "isSuccess": True,
                    "data": [{"doorNumber": "C-466", "value": "HASH_A"}],
                }
            ),
        )
        with pytest.raises(arac_client.AracApiError):
            await client.get_vehicle_hash("34 QQQ 01")
        assert await client.get_vehicle_hash("C-466") == "HASH_A"
        # Restore upsert before teardown so shutdown doesn't retry against always_fail
        monkeypatch.undo()

    @pytest.mark.asyncio
    async def test_arrival_memo_invalidated_during_sibling_lookup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """MEDIUM 1: Arrival memo from SQLite must not resurrect a plate cleared during sibling lookup."""
        vehicle_cache.upsert_vehicles_batch(
            [{"door_number": "C-466", "plate": "34 MEM 01"}]
        )
        deps.clear_fleet_store()
        deps.reopen_plate_writes()
        _store.clear()

        monkeypatch.setattr(stops_router, "get_session", lambda: MagicMock())
        get_stop_arrivals_mock = AsyncMock(
            return_value=[
                {
                    "hatkodu": "500T",
                    "hatadi": "TUZLA - CEVİZLİBAĞ",
                    "kapino": "C-466",
                    "dakika": 3,
                    "saat": "10:05",
                },
                {
                    "hatkodu": "14M",
                    "hatadi": "KADIKÖY - YENİCAMİ",
                    "kapino": "C-999",
                    "dakika": 5,
                    "saat": "10:07",
                },
            ]
        )
        monkeypatch.setattr(ntcapi_client, "get_stop_arrivals", get_stop_arrivals_mock)

        async def _sibling_bus_loc(kapino: str, session: Any) -> dict[str, Any] | None:
            # While sibling C-999 is being resolved, C-466 loses a plate collision and clears in SQLite
            deps.update_fleet(
                [
                    BusPosition(
                        kapino="C-466",
                        plate="34 COL 99",
                        latitude=41.01,
                        longitude=29.01,
                        last_seen="10:01:00",
                        route_code="500T",
                    ),
                    BusPosition(
                        kapino="C-467",
                        plate="34 COL 99",
                        latitude=41.02,
                        longitude=29.02,
                        last_seen="10:02:00",
                        route_code="500T",
                    ),
                ],
                is_full_snapshot=False,
            )
            await deps.flush_plate_writes(timeout=3.0)
            return None

        monkeypatch.setattr(ntcapi_client, "get_bus_location", _sibling_bus_loc)

        # First call (populates cache)
        arrivals_1 = await stops_router.get_arrivals(_make_request(), "301341", via=None, force=False)
        a_466_1 = next(a for a in arrivals_1 if a.kapino == "C-466")
        assert a_466_1.plate is None

        # Second call (served from cache) must ALSO keep plate None without re-fetching upstream
        arrivals_2 = await stops_router.get_arrivals(_make_request(), "301341", via=None, force=False)
        a_466_2 = next(a for a in arrivals_2 if a.kapino == "C-466")
        assert a_466_2.plate is None
        assert get_stop_arrivals_mock.await_count == 1

    @pytest.mark.asyncio
    async def test_shutdown_recovers_after_two_transient_clear_failures(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """MEDIUM 2: Shutdown owns retry scheduling exclusively and recovers after 2 transient failures."""
        # Persist A -> P
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 SHD 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") == "34 SHD 01"

        orig_upsert = vehicle_cache.upsert_vehicles_batch
        attempts = [0]

        def fail_twice(items: list[dict[str, Any]], **kwargs: Any) -> None:
            attempts[0] += 1
            if attempts[0] <= 2:
                raise sqlite3.OperationalError(f"transient lock #{attempts[0]}")
            orig_upsert(items, **kwargs)

        monkeypatch.setattr(vehicle_cache, "upsert_vehicles_batch", fail_twice)
        monkeypatch.setattr(deps, "_PLATE_CLEAR_RETRY_BASE_DELAY", 0.05)

        # Trigger displacement B -> P (queues clears; attempt 1 fails inside background drain or shutdown)
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-467",
                    plate="34 SHD 01",
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:01:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )

        with caplog.at_level(logging.WARNING, logger="app.deps"):
            await deps.shutdown_plate_writes(timeout=3.0)

        assert attempts[0] >= 3
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") is None
        assert not any(
            "unresolved SQLite plate displacement clear" in rec.message for rec in caplog.records
        )

    @pytest.mark.asyncio
    async def test_ordinary_expiration_preserves_sqlite_history(self) -> None:
        """MEDIUM 3: 24h RAM expiry keeps SQLite historical fallback usable upon plate-less return."""
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate="34 EXP 01",
                    latitude=41.01,
                    longitude=29.01,
                    last_seen="10:00:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)
        assert (vehicle_cache.get_vehicle("C-466") or {}).get("plate") == "34 EXP 01"

        # Expire C-466 (> 24h old) during another fleet update
        deps._kapino_updated_at["C-466"] = time.monotonic() - 90_000.0
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-900",
                    plate="34 OTH 90",
                    latitude=41.05,
                    longitude=29.05,
                    last_seen="10:05:00",
                    route_code="14M",
                )
            ],
            is_full_snapshot=True,
        )
        await deps.flush_plate_writes(timeout=3.0)

        assert "C466" not in deps._clean_fleet
        assert "C466" not in deps._known_plate_mappings
        assert "C466" not in deps._plate_invalidated_clean_ks

        # Reintroduce C-466 without a plate: SQLite history MUST remain valid
        deps.update_fleet(
            [
                BusPosition(
                    kapino="C-466",
                    plate=None,
                    latitude=41.02,
                    longitude=29.02,
                    last_seen="10:10:00",
                    route_code="500T",
                )
            ],
            is_full_snapshot=False,
        )
        assert await deps.get_plates_by_kapinos_async(["C-466"]) == {"C-466": "34 EXP 01"}
        assert await deps.get_plate_by_kapino_async("C-466") == "34 EXP 01"
        assert (
            deps.record_plate_mapping("C-466", "34 EXP 01", is_historical=True)
            == "34 EXP 01"
        )

    def test_strict_html_error_markers_and_announcement_url_validation(self) -> None:
        """MEDIUM 4: Reject error+empty marker combos and malformed announcement hrefs."""
        # Station arrivals and route stops: error indicators must override empty markers
        for bad_station_html in (
            '<div class="line-list">503 Service Unavailable Veri bulunamadı</div>',
            '<div class="line-list"><div class="line-item"><div class="content content-header">'
            "Hata: Durak bilgisi bulunamadı</div></div></div>",
        ):
            with pytest.raises(SoapPayloadError):
                parse_stop_arrivals_html(bad_station_html, strict=True)

        with pytest.raises(SoapPayloadError):
            parse_route_stops_html(
                '<div class="line-pass-list">503 Service Unavailable Veri bulunamadı</div>',
                "500T",
                strict=True,
            )

        # Legitimate route code containing "500" in header must NOT false-positive on HTTP 500
        assert (
            parse_stop_arrivals_html(
                '<div class="line-list"><div class="line-item"><div class="content content-header">'
                "500T Duraktan Geçen Otobüsler</div></div></div>",
                strict=True,
            )
            == []
        )

        # Footnotes & announcements: error markers override empty markers
        with pytest.raises(IettApiError):
            iett_scraper._parse_footnotes_html(
                "<div>503 Service Unavailable Sefer bulunamadı</div>", strict=True
            )
        with pytest.raises(IettApiError):
            iett_scraper._parse_official_announcements_html(
                "<div>503 Service Unavailable Duyuru bulunamadı</div>", page=0, strict=True
            )

        # Malformed announcement hrefs must be rejected
        for bad_href in (
            "https://user@/item/123",
            "https://user:pass@iett.istanbul/tr/Announcement/Detail/123",
            "https://iett.istanbul:99999/tr/Announcement/Detail/123",
            "https://iett.istanbul:0/tr/Announcement/Detail/123",
            "https://iett .istanbul/tr/Announcement/Detail/123",
            "https://iett.istanbul/tr/Announcement/Detail/%20",
            "/tr/Announcement/Detail/%20",
            "/tr/Announcement/Detail/123%20",
        ):
            bad_html = (
                f'<div><input id="totalItems" value="1" />'
                f'<a class="mini-news-row" href="{bad_href}">'
                f'<span class="date">20.12.2026</span>'
                f'<span class="info">Planlı Duyuru</span></a></div>'
            )
            with pytest.raises(IettApiError):
                iett_scraper._parse_official_announcements_html(bad_html, page=0, strict=True)

        # Legitimate announcement fixtures remain accepted
        good_html = (
            '<div><input id="totalItems" value="2" />'
            '<a class="mini-news-row" href="/tr/Announcement/Detail/101">'
            '<span class="date">20.12.2026</span><span class="info">Duyuru 1</span></a>'
            '<a class="mini-news-row" href="https://iett.istanbul/tr/Announcement/Detail/duyuru-102">'
            '<span class="date">20.12.2026</span><span class="info">Duyuru 2</span></a></div>'
        )
        parsed = iett_scraper._parse_official_announcements_html(good_html, page=0, strict=True)
        assert [item["id"] for item in parsed["items"]] == ["101", "duyuru-102"]

    @pytest.mark.asyncio
    async def test_mixed_workload_eviction_avoids_rescanning_active_fleet(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Performance: 90 active + 50 ARAC records under cap 40 must evict via O(1) inactive pools."""
        counting_known = _CountingDict()
        monkeypatch.setattr(deps, "_known_plate_mappings", counting_known)
        monkeypatch.setattr(deps, "_MAX_KNOWN_PLATE_MAPPINGS", 40)

        active_buses = [
            BusPosition(
                kapino=f"A-{i:03d}",
                plate=f"34 ACT {i:03d}",
                latitude=41.0 + i * 0.0001,
                longitude=29.0 + i * 0.0001,
                last_seen="10:00:00",
                route_code="500T",
            )
            for i in range(90)
        ]
        deps.update_fleet(active_buses, is_full_snapshot=True)
        await deps.flush_plate_writes(timeout=3.0)
        counting_known.iter_steps = 0

        arac_items = [
            {"doorNumber": f"R-{i:03d}", "plate": f"34 ARC {i:03d}", "value": f"H{i:03d}"}
            for i in range(50)
        ]
        deps.record_arac_vehicles_batch(arac_items)
        await deps.flush_plate_writes(timeout=3.0)

        # Zero full scans over the 90 protected active fleet entries
        assert counting_known.iter_steps == 0
        assert len(counting_known) <= 91
        for i in range(90):
            assert f"A{i:03d}" in counting_known

    @pytest.mark.asyncio
    async def test_ntcapi_error_redacts_upstream_body_and_bounds_keys(self) -> None:
        """Security: NTCAPI exceptions omit raw upstream error bodies and bound diagnostic key lengths."""
        ntcapi_client._token = None
        ntcapi_client._token_expiry = 0.0
        async with aiohttp.ClientSession() as session:
            with aioresponses() as m:
                m.post(
                    ntcapi_client._TOKEN_URL,
                    status=401,
                    body='{"secret_hint": "TOP_SECRET_TOKEN_BODY"}',
                )
                with pytest.raises(ntcapi_client.NtcApiError) as exc_tok:
                    await ntcapi_client.get_stop_arrivals("301341", session)
            assert "Token fetch failed 401" in str(exc_tok.value)
            assert "TOP_SECRET_TOKEN_BODY" not in str(exc_tok.value)

            long_key = "k" * 80
            with aioresponses() as m:
                m.post(
                    ntcapi_client._TOKEN_URL,
                    status=200,
                    payload={long_key: "SENSITIVE_VALUE"},
                )
                with pytest.raises(ntcapi_client.NtcApiError) as exc_keys:
                    await ntcapi_client.get_stop_arrivals("301341", session)
            assert "SENSITIVE_VALUE" not in str(exc_keys.value)
            assert long_key not in str(exc_keys.value)
            assert ("k" * 32) in str(exc_keys.value)

            ntcapi_client._token = "valid-tok"
            ntcapi_client._token_expiry = time.monotonic() + 3600.0
            with aioresponses() as m:
                m.post(
                    ntcapi_client._SERVICE_URL,
                    status=500,
                    body='{"trace": "UPSTREAM_INTERNAL_STACKTRACE"}',
                )
                with pytest.raises(ntcapi_client.NtcApiError) as exc_svc:
                    await ntcapi_client.get_stop_arrivals("301341", session)
            assert "Service call 'ybs' failed 500" in str(exc_svc.value)
            assert "UPSTREAM_INTERNAL_STACKTRACE" not in str(exc_svc.value)
