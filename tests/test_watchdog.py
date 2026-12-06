"""Tests for BUG-08: self-monitoring watchdog and strictly opt-in Telegram reporter."""

from __future__ import annotations

import asyncio
import io
import logging
import time
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.main import app
from app.services.telegram_reporter import (
    TelegramReporter,
    build_log_bundle_zip,
    redact_secrets,
)
from app.services.watchdog import RingBufferLogHandler, WatchdogMonitor


def _make_fake_app(bg_tasks: dict | None = None, uptime_s: float = 600.0) -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(
            start_time=time.time() - uptime_s,
            bg_tasks=bg_tasks or {},
        )
    )


def test_telegram_reporter_default_disabled():
    assert settings.enable_telegram_reporter is False
    reporter = TelegramReporter()
    assert reporter.is_enabled() is False


def test_redact_secrets_scrubs_tokens_passwords_proxies_and_headers():
    raw = (
        "POST https://api.telegram.org/bot123456789:AAHsecretTokenValue1234567890/sendMessage\n"
        "Proxy: http://myuser:superpass@proxy.local:8080\n"
        "Authorization: Bearer topsecretjwt123\n"
        "X-Arac-Session-Key: sess-secret-abc\n"
        "IBB_DATA_API_KEY=ibb-key-9999\n"
    )
    cleaned = redact_secrets(raw, extra_secrets=["topsecretjwt123"])
    assert "AAHsecretTokenValue1234567890" not in cleaned
    assert "superpass" not in cleaned
    assert "myuser" not in cleaned
    assert "topsecretjwt123" not in cleaned
    assert "sess-secret-abc" not in cleaned
    assert "ibb-key-9999" not in cleaned
    assert "[REDACTED]" in cleaned


def test_build_log_bundle_zip_contains_redacted_logs_and_health():
    zbytes = build_log_bundle_zip(
        ["INFO ok", "ERROR proxy http://u:p@1.2.3.4 failed"],
        {"status": "degraded", "token_hint": "bot999999:ABCDEFGHIJKLMNOPQRSTUVWXYZ"},
        extra_secrets=["secret-val-123"],
    )
    with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
        names = set(zf.namelist())
        assert names == {"logs.txt", "health.json"}
        logs_txt = zf.read("logs.txt").decode("utf-8")
        health_txt = zf.read("health.json").decode("utf-8")
        assert "u:p@" not in logs_txt
        assert "ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in health_txt
        assert "[REDACTED]" in logs_txt
        assert "[REDACTED]" in health_txt


@pytest.mark.asyncio
async def test_watchdog_makes_zero_outbound_calls_when_disabled():
    handler = RingBufferLogHandler(maxlen=100)
    reporter = TelegramReporter()
    reporter.send_alert = AsyncMock(return_value=True)
    monitor = WatchdogMonitor(handler, reporter=reporter)

    crashed = asyncio.get_running_loop().create_future()
    crashed.set_exception(RuntimeError("boom"))
    fake_app = _make_fake_app(bg_tasks={"fleet_refresher": crashed})

    with (
        patch.object(settings, "enable_telegram_reporter", False),
        patch.object(settings, "telegram_bot_token", "123456:ABCDEFGHIJKLMNOPQRSTUVWX"),
        patch.object(settings, "telegram_chat_id", "99999"),
        patch("app.deps.get_fleet_updated_at", return_value=datetime.now(timezone.utc)),
    ):
        incidents = await monitor.check_once(fake_app)
        assert "task:fleet_refresher" in incidents
        reporter.send_alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_watchdog_detects_crash_stale_spike_cooldown_and_recovery():
    handler = RingBufferLogHandler(maxlen=100)
    reporter = TelegramReporter()
    reporter.send_alert = AsyncMock(return_value=True)
    monitor = WatchdogMonitor(handler, reporter=reporter)

    crashed = asyncio.get_running_loop().create_future()
    crashed.set_exception(RuntimeError("poller crashed"))
    running = asyncio.get_running_loop().create_future()
    fake_app = _make_fake_app(bg_tasks={"fleet_refresher": crashed, "cache_sweeper": running})

    # Emit error spike
    for i in range(5):
        rec = logging.LogRecord("test", logging.ERROR, __file__, 1, f"err {i}", (), None)
        handler.emit(rec)

    stale_time = datetime.now(timezone.utc) - timedelta(seconds=3600)
    now_m = time.monotonic()
    with (
        patch.object(settings, "enable_telegram_reporter", True),
        patch.object(settings, "telegram_bot_token", "123456:ABCDEFGHIJKLMNOPQRSTUVWX"),
        patch.object(settings, "telegram_chat_id", "99999"),
        patch.object(settings, "watchdog_error_spike_threshold", 5),
        patch.object(settings, "watchdog_alert_cooldown_seconds", 900),
        patch("app.deps.get_fleet_updated_at", return_value=stale_time),
    ):
        inc1 = await monitor.check_once(fake_app, now_mono=now_m)
        assert {"task:fleet_refresher", "fleet:stale", "errors:spike"} <= set(inc1.keys())
        assert reporter.send_alert.await_count == 3

        # Inside cooldown -> zero duplicate alerts
        await monitor.check_once(fake_app, now_mono=now_m + 60.0)
        assert reporter.send_alert.await_count == 3

        # After recovery -> sends recovered notices
        fake_app.state.bg_tasks["fleet_refresher"] = running
        with patch("app.deps.get_fleet_updated_at", return_value=datetime.now(timezone.utc)):
            await monitor.check_once(
                fake_app,
                now_mono=now_m + settings.watchdog_error_window_seconds + 10.0,
            )
        severities = [call.kwargs["severity"] for call in reporter.send_alert.await_args_list]
        assert severities.count("recovered") == 3


@pytest.mark.asyncio
async def test_telegram_reporter_handles_http_failure_gracefully():
    reporter = TelegramReporter()
    mock_resp = MagicMock()
    mock_resp.status = 500
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_resp)
    mock_cm.__aexit__ = AsyncMock(return_value=False)

    mock_session = MagicMock()
    mock_session.post = MagicMock(return_value=mock_cm)

    with (
        patch.object(settings, "enable_telegram_reporter", True),
        patch.object(settings, "telegram_bot_token", "123456:ABCDEFGHIJKLMNOPQRSTUVWX"),
        patch.object(settings, "telegram_chat_id", "99999"),
    ):
        ok = await reporter.send_alert(
            title="Test",
            body="Down",
            severity="critical",
            session=mock_session,
            log_lines=["line1"],
            health_snapshot={"ok": False},
        )
        assert ok is False


@pytest.mark.asyncio
async def test_health_endpoint_never_leaks_telegram_secrets():
    secret_token = "987654:SUPERSECRETTOKEN1234567890"
    secret_chat = "-100999888777"
    with (
        patch.object(settings, "enable_telegram_reporter", True),
        patch.object(settings, "telegram_bot_token", secret_token),
        patch.object(settings, "telegram_chat_id", secret_chat),
    ):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/health")
            assert resp.status_code == 200
            body_text = resp.text
            assert secret_token not in body_text
            assert secret_chat not in body_text
            data = resp.json()
            assert "watchdog" in data
            assert data["watchdog"]["enabled"] is True
