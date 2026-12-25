"""Tests for v0.5.3 Wave 2: Watchdog JSON logs, /health route_cache wiring, stop_indexer backoff,
soap_router pool hygiene, and /v1/fleet/meta staleness metadata."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import aiohttp
import pytest
from starlette.testclient import TestClient

from app.config import settings
from app.main import app
from app.models.stop import NearbyStop
from app.services.iett_client import IettApiError
from app.services.soap_router import SoapRouteManager, _fmt_exc
from app.services.stop_indexer import _compute_retry_delay, index_stops_forever
from app.services.telegram_reporter import TelegramReporter
from app.services.watchdog import RingBufferLogHandler, WatchdogMonitor


def _make_fake_app(bg_tasks: dict | None = None, uptime_s: float = 600.0) -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(
            start_time=time.time() - uptime_s,
            bg_tasks=bg_tasks or {},
        )
    )


def _extract_watchdog_json_events(
    records: list[logging.LogRecord],
) -> list[tuple[int, dict]]:
    events: list[tuple[int, dict]] = []
    for rec in records:
        if rec.name != "app.services.watchdog":
            continue
        msg = rec.getMessage()
        if "\n" in msg:
            pytest.fail(f"Watchdog structured JSON log must be single-line, got: {msg!r}")
        try:
            parsed = json.loads(msg)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and parsed.get("event") == "watchdog_incident":
            events.append((rec.levelno, parsed))
    return events


# ---------------------------------------------------------------------------
# 1. Watchdog structured JSON logs & /health wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_watchdog_emits_structured_json_open_cooldown_and_recovery_with_telegram_disabled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    handler = RingBufferLogHandler(maxlen=100)
    reporter = TelegramReporter()
    monitor = WatchdogMonitor(handler, reporter=reporter)

    fake_app = _make_fake_app(uptime_s=600.0)
    stale_time = datetime.now(timezone.utc) - timedelta(seconds=3600)
    now_m = time.monotonic()

    with (
        caplog.at_level(logging.INFO, logger="app.services.watchdog"),
        patch.object(settings, "enable_telegram_reporter", False),
        patch.object(settings, "watchdog_fleet_stale_seconds", 1800),
        patch.object(settings, "watchdog_alert_cooldown_seconds", 900),
        patch("app.deps.get_fleet_updated_at", return_value=stale_time),
        patch("app.deps.get_fleet_snapshot", return_value=[{"kapino": "C-1"}, {"kapino": "C-2"}]),
    ):
        # 1. First open emits ERROR JSON
        await monitor.check_once(fake_app, now_mono=now_m)
        events = _extract_watchdog_json_events(caplog.records)
        assert len(events) == 1
        lvl, ev = events[0]
        assert lvl == logging.ERROR
        assert ev["event"] == "watchdog_incident"
        assert ev["state"] == "opened"
        assert ev["incident"] == "fleet:stale"
        assert ev["severity"] == "critical"
        assert isinstance(ev["detail"], str) and ev["detail"]
        assert isinstance(ev["fleet_age_seconds"], int) and ev["fleet_age_seconds"] >= 3590
        assert ev["fleet_bus_count"] == 2

        # 2. Inside cooldown -> no duplicate JSON error
        await monitor.check_once(fake_app, now_mono=now_m + 120.0)
        assert len(_extract_watchdog_json_events(caplog.records)) == 1

        # 3. After cooldown -> emits repeat ERROR JSON
        await monitor.check_once(fake_app, now_mono=now_m + 901.0)
        events = _extract_watchdog_json_events(caplog.records)
        assert len(events) == 2
        assert events[1][0] == logging.ERROR
        assert events[1][1]["state"] == "opened"

        # 4. Recovery -> emits INFO JSON with state="recovered"
        with patch("app.deps.get_fleet_updated_at", return_value=datetime.now(timezone.utc)):
            await monitor.check_once(fake_app, now_mono=now_m + 960.0)
        events = _extract_watchdog_json_events(caplog.records)
        assert len(events) == 3
        rec_lvl, rec_ev = events[2]
        assert rec_lvl == logging.INFO
        assert rec_ev["event"] == "watchdog_incident"
        assert rec_ev["state"] == "recovered"
        assert rec_ev["incident"] == "fleet:stale"
        assert rec_ev["severity"] == "recovered"
        assert "detail" in rec_ev and rec_ev["detail"]
        assert rec_ev["fleet_bus_count"] == 2
        assert isinstance(rec_ev["fleet_age_seconds"], int) and rec_ev["fleet_age_seconds"] < 10


@pytest.mark.asyncio
async def test_watchdog_json_log_cooldown_is_independent_of_telegram_delivery_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    handler = RingBufferLogHandler(maxlen=100)
    reporter = TelegramReporter()
    reporter.send_alert = AsyncMock(return_value=False)
    monitor = WatchdogMonitor(handler, reporter=reporter)

    fake_app = _make_fake_app(uptime_s=600.0)
    now_m = time.monotonic()

    with (
        caplog.at_level(logging.INFO, logger="app.services.watchdog"),
        patch.object(settings, "enable_telegram_reporter", True),
        patch.object(settings, "telegram_bot_token", "123456:ABCDEFGHIJKLMNOPQRSTUVWX"),
        patch.object(settings, "telegram_chat_id", "99999"),
        patch.object(settings, "watchdog_alert_cooldown_seconds", 900),
        patch("app.deps.get_fleet_updated_at", return_value=None),
    ):
        await monitor.check_once(fake_app, now_mono=now_m)
        await monitor.check_once(fake_app, now_mono=now_m + 60.0)

        events = _extract_watchdog_json_events(caplog.records)
        assert len(events) == 1
        assert events[0][1]["state"] == "opened"
        assert events[0][1]["fleet_age_seconds"] is None

        # Recovery still emits structured INFO JSON even though Telegram send failed
        with patch("app.deps.get_fleet_updated_at", return_value=datetime.now(timezone.utc)):
            await monitor.check_once(fake_app, now_mono=now_m + 120.0)
        events = _extract_watchdog_json_events(caplog.records)
        assert len(events) == 2
        assert events[1][0] == logging.INFO
        assert events[1][1]["state"] == "recovered"


def test_health_returns_degraded_on_active_watchdog_incidents_and_exposes_route_cache(
    client: TestClient,
) -> None:
    monitor = WatchdogMonitor(RingBufferLogHandler(maxlen=100))
    prev_watchdog = getattr(app.state, "watchdog", None)
    app.state.watchdog = monitor
    try:
        # Healthy baseline
        r_ok = client.get("/health")
        assert r_ok.status_code == 200
        body_ok = r_ok.json()
        assert body_ok["status"] == "ok"
        assert "routes" in body_ok["persistent_caches"]
        route_stats = body_ok["persistent_caches"]["routes"]
        assert "catalog_count" in route_stats
        assert "variant_count" in route_stats
        assert "stop_row_count" in route_stats

        # Active watchdog incident degrades top-level status while keeping HTTP 200
        monitor._active_incidents["fleet:stale"] = "Fleet data is stale"
        r_deg = client.get("/health")
        assert r_deg.status_code == 200
        body_deg = r_deg.json()
        assert body_deg["status"] == "degraded"
        assert "fleet:stale" in body_deg["watchdog"]["active_incidents"]
    finally:
        app.state.watchdog = prev_watchdog


def test_lifespan_preloads_route_cache_starts_trickle_and_closes_on_shutdown() -> None:
    preload_mock = MagicMock(return_value={"catalog": 1, "variants": 2, "stops": 3})
    close_mock = MagicMock()
    trickle_started = False

    async def fake_trickle() -> None:
        nonlocal trickle_started
        trickle_started = True
        await asyncio.sleep(3600)

    with (
        patch.object(settings, "enable_route_cache_trickle", True),
        patch("app.services.route_cache.preload_in_memory", preload_mock),
        patch("app.services.route_cache.route_trickle_loop", fake_trickle),
        patch("app.services.route_cache.close_all_connections", close_mock),
        patch("app.services.stop_indexer.index_stops_forever", AsyncMock()),
        patch("app.services.cache.sweep_forever", AsyncMock()),
        patch("app.services.notice_poller.notice_poll_loop", AsyncMock()),
        patch("app.services.fleet_poller.refresh_fleet_forever", AsyncMock()),
        patch("app.services.betterstack_ips.betterstack_ip_refresh_loop", AsyncMock()),
        TestClient(app) as tc,
    ):
        resp = tc.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["background_tasks"].get("route_trickle") == "running"
        assert "routes" in body["persistent_caches"]
        assert preload_mock.call_count == 1
        assert trickle_started is True

    assert close_mock.call_count == 1


def test_lifespan_omits_route_trickle_when_disabled() -> None:
    with (
        patch.object(settings, "enable_route_cache_trickle", False),
        patch("app.services.stop_indexer.index_stops_forever", AsyncMock()),
        patch("app.services.cache.sweep_forever", AsyncMock()),
        patch("app.services.notice_poller.notice_poll_loop", AsyncMock()),
        patch("app.services.fleet_poller.refresh_fleet_forever", AsyncMock()),
        patch("app.services.betterstack_ips.betterstack_ip_refresh_loop", AsyncMock()),
        TestClient(app) as tc,
    ):
        resp = tc.get("/health")
        assert resp.status_code == 200
        assert "route_trickle" not in resp.json()["background_tasks"]


# ---------------------------------------------------------------------------
# 2. stop_indexer exponential backoff vs empty-DB fast retry
# ---------------------------------------------------------------------------


def test_compute_retry_delay_formula() -> None:
    assert [_compute_retry_delay(i, has_loaded_stops=False) for i in range(5)] == [
        60,
        60,
        60,
        60,
        60,
    ]
    assert [_compute_retry_delay(i, has_loaded_stops=True) for i in range(10)] == [
        60,
        120,
        240,
        480,
        960,
        1920,
        3840,
        7200,
        7200,
        7200,
    ]


@pytest.mark.asyncio
async def test_stop_indexer_exponential_backoff_when_preloaded_and_resets_on_success() -> None:
    preloaded = [
        {
            "stop_code": "301341",
            "stop_name": "4.LEVENT METRO",
            "latitude": 41.0842,
            "longitude": 29.0073,
            "district": "Şişli",
        }
    ]
    attempt = 0

    async def flaky_fetch():
        nonlocal attempt
        attempt += 1
        if attempt in (1, 2):
            raise IettApiError("soap timeout")
        if attempt == 3:
            raise RuntimeError("unexpected")
        if attempt == 4:
            return [
                NearbyStop(
                    stop_code="301341",
                    stop_name="4.LEVENT METRO",
                    latitude=41.0842,
                    longitude=29.0073,
                    district="Şişli",
                    distance_m=0.0,
                )
            ]
        # 5th attempt (after daily sleep): fail again -> must have reset to 60s
        raise IettApiError("later outage")

    mock_client = MagicMock()
    mock_client.get_all_stops = flaky_fetch
    sleeps: list[float] = []

    async def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        if len(sleeps) >= 5:
            raise asyncio.CancelledError

    with (
        patch("app.services.stop_cache.get_all_stops", return_value=preloaded),
        patch("app.services.iett_client.IettClient", return_value=mock_client),
        patch("app.deps.get_session", return_value=MagicMock()),
        patch("app.deps.record_stops_batch"),
        patch("app.deps.update_stop_index"),
        patch("asyncio.sleep", side_effect=fake_sleep),
    ):
        with pytest.raises(asyncio.CancelledError):
            await index_stops_forever()

    # Failures 1..3 -> 60, 120, 240; success -> 86400; failure after success -> reset to 60
    assert sleeps == [60, 120, 240, 86400, 60]


@pytest.mark.asyncio
async def test_stop_indexer_keeps_fixed_60s_when_cold_start_empty() -> None:
    mock_client = MagicMock()
    mock_client.get_all_stops = AsyncMock(side_effect=IettApiError("cold outage"))
    sleeps: list[float] = []

    async def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        if len(sleeps) >= 3:
            raise asyncio.CancelledError

    with (
        patch("app.services.stop_cache.get_all_stops", return_value=[]),
        patch("app.services.iett_client.IettClient", return_value=mock_client),
        patch("app.deps.get_session", return_value=MagicMock()),
        patch("asyncio.sleep", side_effect=fake_sleep),
    ):
        with pytest.raises(asyncio.CancelledError):
            await index_stops_forever()

    assert sleeps == [60, 60, 60]


# ---------------------------------------------------------------------------
# 3. soap_router _fmt_exc & upstream-timeout vs proxy-connect differentiation
# ---------------------------------------------------------------------------


def test_fmt_exc_formats_bare_and_messaged_exceptions() -> None:
    assert _fmt_exc(TimeoutError()) == "TimeoutError"
    assert _fmt_exc(TimeoutError("read timed out")) == "TimeoutError: read timed out"
    assert _fmt_exc(aiohttp.ServerTimeoutError()) == "ServerTimeoutError"
    assert (
        _fmt_exc(aiohttp.ServerDisconnectedError())
        == "ServerDisconnectedError: Server disconnected"
    )


@pytest.mark.asyncio
async def test_soap_router_bare_timeout_logs_type_name_and_caps_cooldown_at_30s(
    caplog: pytest.LogCaptureFixture,
) -> None:
    router = SoapRouteManager()
    session = AsyncMock(spec=aiohttp.ClientSession)
    p1 = "http://proxy1.test:8080"
    p2 = "http://proxy2.test:8080"

    # Direct raises bare TimeoutError(), P1 raises bare ServerTimeoutError(), P2 raises ServerDisconnectedError()
    session.post.side_effect = [
        TimeoutError(),
        aiohttp.ServerTimeoutError(),
        aiohttp.ServerDisconnectedError(),
    ]

    with (
        caplog.at_level(logging.WARNING, logger="app.services.soap_router"),
        patch.object(settings, "soap_proxy_urls", f"{p1},{p2}"),
        patch.object(settings, "soap_proxy_min_interval", 0.0),
        patch.object(settings, "soap_proxy_max_attempts", 2),
        pytest.raises(IettApiError) as exc_info,
    ):
        await router.post(session, "https://api.ibb.gov.tr/test", b"", {}, aiohttp.ClientTimeout())

    # Logs never contain bare empty "()"
    combined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "()" not in combined_logs
    assert "TimeoutError" in combined_logs
    assert "ServerTimeoutError" in combined_logs
    assert "ServerDisconnectedError" in combined_logs
    assert "TimeoutError" in str(exc_info.value)

    # Upstream timeouts must NOT escalate consecutive_failures and cooldown is <= 30s
    ep1 = router.get_endpoint(p1)
    ep2 = router.get_endpoint(p2)
    assert ep1.consecutive_failures == 0
    assert ep2.consecutive_failures == 0
    assert ep1.is_available() is False
    with patch("app.services.soap_router.time.monotonic", return_value=ep1.last_failure + 31.0):
        assert ep1.is_available() is True

    # Repeated upstream timeouts stay bounded at <= 30s (never escalate to 180s/600s)
    for _ in range(5):
        cd = ep1.mark_upstream_timeout()
        assert cd <= 30.0
        assert ep1.consecutive_failures == 0


@pytest.mark.asyncio
async def test_soap_router_proxy_connect_errors_retain_exponential_backoff() -> None:
    router = SoapRouteManager()
    router._direct_healthy = False
    router._last_direct_failure = time.monotonic()
    p1 = "http://proxy1.test:8080"
    session = AsyncMock(spec=aiohttp.ClientSession)

    connect_err = aiohttp.ClientProxyConnectionError(
        connection_key=Mock(), os_error=OSError("proxy refused")
    )
    session.post.side_effect = connect_err

    with (
        patch.object(settings, "soap_proxy_urls", p1),
        patch.object(settings, "soap_proxy_min_interval", 0.0),
        patch.object(settings, "soap_direct_probe_interval", 3600.0),
        pytest.raises(IettApiError),
    ):
        await router.post(session, "https://api.ibb.gov.tr/test", b"", {}, aiohttp.ClientTimeout())

    ep1 = router.get_endpoint(p1)
    assert ep1.consecutive_failures == 1
    assert ep1._active_cooldown == 60.0

    # After 61s cooldown elapses, second proxy connect error escalates to 180s
    with (
        patch("app.services.soap_router.time.monotonic", return_value=ep1.last_failure + 61.0),
        patch.object(settings, "soap_proxy_urls", p1),
        patch.object(settings, "soap_proxy_min_interval", 0.0),
        patch.object(settings, "soap_direct_probe_interval", 3600.0),
        pytest.raises(IettApiError),
    ):
        await router.post(session, "https://api.ibb.gov.tr/test", b"", {}, aiohttp.ClientTimeout())

    assert ep1.consecutive_failures == 2
    assert ep1._active_cooldown == 180.0


@pytest.mark.asyncio
async def test_soap_router_get_upstream_timeout_short_cooldown_and_fmt_exc(
    caplog: pytest.LogCaptureFixture,
) -> None:
    router = SoapRouteManager()
    router._get_direct_healthy = False
    router._last_get_direct_failure = time.monotonic()
    p1 = "http://proxy1.test:8080"
    session = AsyncMock(spec=aiohttp.ClientSession)
    session.get.side_effect = TimeoutError()

    with (
        caplog.at_level(logging.WARNING, logger="app.services.soap_router"),
        patch.object(settings, "soap_proxy_urls", p1),
        patch.object(settings, "soap_proxy_min_interval", 0.0),
        patch.object(settings, "soap_direct_probe_interval", 3600.0),
        pytest.raises(IettApiError),
    ):
        await router.get(
            session, "https://tkmservices.ibb.gov.tr/test", {}, aiohttp.ClientTimeout()
        )

    ep1 = router.get_endpoint(p1)
    assert ep1.consecutive_failures == 0
    assert ep1._active_cooldown <= 30.0
    combined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "()" not in combined
    assert "TimeoutError" in combined


# ---------------------------------------------------------------------------
# 4. GET /v1/fleet/meta additive staleness fields
# ---------------------------------------------------------------------------


def test_fleet_meta_fresh_and_stale_full_snapshots(client: TestClient) -> None:
    fresh_ts = datetime.now(timezone.utc) - timedelta(seconds=120)
    with (
        patch("app.routers.fleet.ensure_fleet_fresh", AsyncMock()),
        patch("app.routers.fleet.get_fleet_snapshot", return_value=[{"kapino": "A-1"}]),
        patch("app.routers.fleet.get_fleet_updated_at", return_value=fresh_ts),
        patch.object(settings, "watchdog_fleet_stale_seconds", 1800),
    ):
        resp = client.get("/v1/fleet/meta")
    assert resp.status_code == 200
    data = resp.json()
    assert data["bus_count"] == 1
    assert data["updated_at"] == fresh_ts.isoformat()
    assert data["is_full_snapshot"] is True
    assert isinstance(data["age_seconds"], int) and 115 <= data["age_seconds"] <= 130
    assert data["stale"] is False

    stale_ts = datetime.now(timezone.utc) - timedelta(seconds=2400)
    with (
        patch("app.routers.fleet.ensure_fleet_fresh", AsyncMock()),
        patch("app.routers.fleet.get_fleet_snapshot", return_value=[{"kapino": "A-1"}]),
        patch("app.routers.fleet.get_fleet_updated_at", return_value=stale_ts),
        patch.object(settings, "watchdog_fleet_stale_seconds", 1800),
    ):
        resp_stale = client.get("/v1/fleet/meta")
    assert resp_stale.status_code == 200
    data_stale = resp_stale.json()
    assert data_stale["is_full_snapshot"] is True
    assert isinstance(data_stale["age_seconds"], int) and data_stale["age_seconds"] >= 2395
    assert data_stale["stale"] is True


def test_fleet_meta_partial_or_empty_respects_startup_grace(client: TestClient) -> None:
    prev_start = getattr(app.state, "start_time", None)
    try:
        # Within startup grace -> stale=False
        app.state.start_time = time.time() - 30.0
        with (
            patch("app.routers.fleet.ensure_fleet_fresh", AsyncMock()),
            patch("app.routers.fleet.get_fleet_snapshot", return_value=[]),
            patch("app.routers.fleet.get_fleet_updated_at", return_value=None),
            patch.object(settings, "watchdog_startup_grace_seconds", 180),
        ):
            r_grace = client.get("/v1/fleet/meta")
        assert r_grace.status_code == 200
        d_grace = r_grace.json()
        assert d_grace == {
            "bus_count": 0,
            "updated_at": None,
            "is_full_snapshot": False,
            "age_seconds": None,
            "stale": False,
        }

        # Past startup grace with no full snapshot -> stale=True
        app.state.start_time = time.time() - 600.0
        with (
            patch("app.routers.fleet.ensure_fleet_fresh", AsyncMock()),
            patch("app.routers.fleet.get_fleet_snapshot", return_value=[{"kapino": "YBS-1"}]),
            patch("app.routers.fleet.get_fleet_updated_at", return_value=None),
            patch.object(settings, "watchdog_startup_grace_seconds", 180),
        ):
            r_past = client.get("/v1/fleet/meta")
        assert r_past.status_code == 200
        d_past = r_past.json()
        assert d_past == {
            "bus_count": 1,
            "updated_at": None,
            "is_full_snapshot": False,
            "age_seconds": None,
            "stale": True,
        }
    finally:
        if prev_start is None:
            if hasattr(app.state, "start_time"):
                delattr(app.state, "start_time")
        else:
            app.state.start_time = prev_start


@pytest.mark.asyncio
async def test_production_stdout_formatter_emits_pure_parseable_json_for_watchdog_incidents() -> (
    None
):
    """Production _AppStdoutHandler must emit pure single-line JSON without LEVEL:NAME: prefixes."""
    import io

    from app.main import (
        _AppStdoutHandler,
        _configure_app_stdout_logging,
        _is_console_stream_handler,
    )

    app_logger = logging.getLogger("app")
    root_logger = logging.getLogger()
    orig_app_handlers = list(app_logger.handlers)
    orig_root_handlers = list(root_logger.handlers)
    orig_app_level = app_logger.level
    try:
        app_logger.handlers.clear()
        root_logger.handlers = [
            h for h in root_logger.handlers if not _is_console_stream_handler(h)
        ]
        app_logger.setLevel(logging.NOTSET)
        _configure_app_stdout_logging()

        stdout_handlers = [h for h in app_logger.handlers if isinstance(h, _AppStdoutHandler)]
        assert len(stdout_handlers) == 1
        buf = io.StringIO()
        stdout_handlers[0].setStream(buf)

        monitor = WatchdogMonitor(RingBufferLogHandler(maxlen=50), reporter=TelegramReporter())
        fake_app = _make_fake_app(uptime_s=600.0)
        stale_time = datetime.now(timezone.utc) - timedelta(seconds=3600)
        fresh_time = datetime.now(timezone.utc) - timedelta(seconds=10)
        now_m = time.monotonic()

        with (
            patch.object(settings, "enable_telegram_reporter", False),
            patch.object(settings, "watchdog_fleet_stale_seconds", 1800),
            patch("app.deps.get_fleet_updated_at", return_value=stale_time),
            patch("app.deps.get_fleet_snapshot", return_value=[{"kapino": "C-1"}]),
        ):
            await monitor.check_once(fake_app, now_mono=now_m)

        with (
            patch.object(settings, "enable_telegram_reporter", False),
            patch.object(settings, "watchdog_fleet_stale_seconds", 1800),
            patch("app.deps.get_fleet_updated_at", return_value=fresh_time),
            patch("app.deps.get_fleet_snapshot", return_value=[{"kapino": "C-1"}]),
        ):
            await monitor.check_once(fake_app, now_mono=now_m + 60.0)

        lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
        assert len(lines) == 2
        opened = json.loads(lines[0])
        recovered = json.loads(lines[1])
        assert opened["event"] == "watchdog_incident"
        assert opened["state"] == "opened"
        assert opened["level"] == "error"
        assert opened["logger"] == "app.services.watchdog"
        assert recovered["event"] == "watchdog_incident"
        assert recovered["state"] == "recovered"
        assert recovered["level"] == "info"
        assert recovered["logger"] == "app.services.watchdog"
    finally:
        app_logger.handlers = orig_app_handlers
        root_logger.handlers = orig_root_handlers
        app_logger.setLevel(orig_app_level)
