"""Tests for BUG-08: self-monitoring watchdog and strictly opt-in Telegram reporter."""

from __future__ import annotations

import asyncio
import io
import logging
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings, settings
from app.main import _on_request_end, _on_request_exception, _on_request_start, app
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


def test_settings_parses_empty_optional_telegram_env_vars(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_MESSAGE_THREAD_ID", "")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")
    monkeypatch.setenv("ENABLE_TELEGRAM_REPORTER", "false")
    cfg = cast(Any, Settings)(_env_file=None)
    assert cfg.enable_telegram_reporter is False
    assert cfg.telegram_message_thread_id is None

    # Ensure every watchdog/telegram line in .env.example parses cleanly without ValidationError
    env_example = Path(__file__).resolve().parent.parent / ".env.example"
    watchdog_lines = [
        line
        for line in env_example.read_text(encoding="utf-8").splitlines()
        if line.startswith(("ENABLE_TELEGRAM_", "TELEGRAM_", "WATCHDOG_"))
    ]
    assert len(watchdog_lines) >= 12
    subset_env = tmp_path / ".env.watchdog"
    subset_env.write_text("\n".join(watchdog_lines) + "\n", encoding="utf-8")
    cfg_from_example = cast(Any, Settings)(_env_file=str(subset_env))
    assert cfg_from_example.enable_telegram_reporter is False
    assert cfg_from_example.telegram_message_thread_id is None


def test_redact_secrets_handles_json_dicts_chat_id_bearer_and_padded_tokens():
    raw = (
        "POST https://api.telegram.org/bot123456789:AAHsecretTokenValue1234567890/sendMessage\n"
        "Bare token: 123456789:AAHbareSecretTokenValue1234567\n"
        "Proxy: http://myuser:superpass@proxy.local:8080\n"
        "Authorization: Bearer topsecretjwt123\n"
        "Basic dXNlcjpwYXNzMTIzNDU=\n"
        '{"Authorization": "Bearer jsonJwtToken987654", "api_key": "json-key-abc", "password": "pw-secret"}\n'
        "{'X-Arac-Session-Key': 'sess-dict-secret', 'token': 'dict-tok-123'}\n"
        "IBB_DATA_API_KEY=ibb-key-9999\n"
        "Chat: -100999888777 padded-secret-val\n"
    )
    with (
        patch.object(settings, "telegram_bot_token", "  999888:PADDEDTOKEN123456789012345  "),
        patch.object(settings, "telegram_chat_id", "  -100999888777  "),
        patch.object(settings, "soap_proxy_urls", "http://pxuser:pxsecret99@1.2.3.4:8080"),
    ):
        cleaned = redact_secrets(
            raw + " leak=999888:PADDEDTOKEN123456789012345 px=pxsecret99",
            extra_secrets=["  padded-secret-val  ", "-100999888777", "pxsecret99"],
        )
    for forbidden in (
        "AAHsecretTokenValue1234567890",
        "AAHbareSecretTokenValue1234567",
        "superpass",
        "myuser",
        "topsecretjwt123",
        "dXNlcjpwYXNzMTIzNDU=",
        "jsonJwtToken987654",
        "json-key-abc",
        "pw-secret",
        "sess-dict-secret",
        "dict-tok-123",
        "ibb-key-9999",
        "-100999888777",
        "padded-secret-val",
        "PADDEDTOKEN123456789012345",
        "pxsecret99",
    ):
        assert forbidden not in cleaned
    assert "[REDACTED]" in cleaned


def test_build_log_bundle_zip_contains_redacted_logs_and_health():
    zbytes = build_log_bundle_zip(
        ["INFO ok secret-val-123", "ERROR proxy http://u:p@1.2.3.4 failed"],
        {
            "status": "degraded",
            "token_hint": "bot999999:ABCDEFGHIJKLMNOPQRSTUVWXYZ",
            "extra_ref": "secret-val-123",
        },
        extra_secrets=["secret-val-123"],
    )
    with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
        names = set(zf.namelist())
        assert names == {"logs.txt", "health.json"}
        logs_txt = zf.read("logs.txt").decode("utf-8")
        health_txt = zf.read("health.json").decode("utf-8")
        assert "u:p@" not in logs_txt
        assert "secret-val-123" not in logs_txt
        assert "secret-val-123" not in health_txt
        assert "ABCDEFGHIJKLMNOPQRSTUVWXYZ" not in health_txt
        assert "[REDACTED]" in logs_txt
        assert "[REDACTED]" in health_txt


def test_ring_buffer_truncates_long_lines_and_caps_maxlen():
    handler = RingBufferLogHandler(maxlen=999_999)
    assert handler._lines.maxlen == 5000

    huge = "X" * 10_000
    rec = logging.LogRecord("test", logging.ERROR, __file__, 1, huge, (), None)
    handler.emit(rec)
    lines = handler.snapshot_lines()
    assert len(lines) == 1
    assert len(lines[0]) < 4200
    assert "[truncated]" in lines[0]


@pytest.mark.asyncio
async def test_telegram_reporter_disabled_makes_zero_http_or_session_calls():
    reporter = TelegramReporter()
    with (
        patch.object(settings, "enable_telegram_reporter", False),
        patch.object(settings, "telegram_bot_token", "123456:ABCDEFGHIJKLMNOPQRSTUVWX"),
        patch.object(settings, "telegram_chat_id", "99999"),
        patch("app.services.telegram_reporter.aiohttp.ClientSession") as mock_session_cls,
    ):
        ok = await reporter.send_alert(
            title="Disabled",
            body="Must not send",
            severity="critical",
            log_lines=["line"],
            health_snapshot={"status": "degraded"},
        )
        assert ok is False
        mock_session_cls.assert_not_called()


@pytest.mark.asyncio
async def test_telegram_reporter_send_alert_sends_message_and_redacted_zip_on_critical():
    reporter = TelegramReporter()
    posts: list[tuple[str, dict]] = []

    def _fake_post(url: str, **kwargs):
        posts.append((url, kwargs))
        resp = MagicMock()
        resp.status = 200
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=resp)
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    mock_session = MagicMock()
    mock_session.post = MagicMock(side_effect=_fake_post)

    token = "123456:ABCDEFGHIJKLMNOPQRSTUVWX"
    chat = "-100123456789"
    with (
        patch.object(settings, "enable_telegram_reporter", True),
        patch.object(settings, "telegram_bot_token", token),
        patch.object(settings, "telegram_chat_id", chat),
        patch.object(settings, "telegram_message_thread_id", 42),
        patch.object(settings, "watchdog_attach_logs_on_critical", True),
    ):
        ok = await reporter.send_alert(
            title="Critical Failure",
            body="A" * 4500 + f" token={token} chat={chat}",
            severity="critical",
            session=mock_session,
            log_lines=[f"ERROR leaked {token} for chat {chat}"],
            health_snapshot={"status": "degraded", "chat": chat},
        )
    assert ok is True
    assert len(posts) == 2
    msg_url, msg_kwargs = posts[0]
    assert msg_url.endswith("/sendMessage")
    payload = msg_kwargs["json"]
    assert payload["chat_id"] == chat
    assert payload["message_thread_id"] == 42
    assert token not in payload["text"]
    assert "(truncated)" in payload["text"]

    doc_url, doc_kwargs = posts[1]
    assert doc_url.endswith("/sendDocument")
    form = doc_kwargs["data"]
    # Extract zip payload from FormData._fields
    zip_bytes = next(val for (_, _, val) in form._fields if isinstance(val, (bytes, bytearray)))
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        logs_txt = zf.read("logs.txt").decode("utf-8")
        health_txt = zf.read("health.json").decode("utf-8")
        assert token not in logs_txt
        assert chat not in logs_txt
        assert chat not in health_txt


@pytest.mark.asyncio
async def test_outgoing_trace_never_leaks_telegram_bot_token(caplog):
    token = "123456789:AAHsuperSecretTraceToken99999"
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    ctx = SimpleNamespace()
    with caplog.at_level(logging.INFO, logger="iett.outgoing"):
        await _on_request_start(
            MagicMock(),
            ctx,
            SimpleNamespace(method="POST", url=url, headers={}),  # type: ignore[arg-type]
        )
        await _on_request_end(
            MagicMock(),
            ctx,
            SimpleNamespace(
                url=url,
                response=SimpleNamespace(status=200, content_length=128),
            ),  # type: ignore[arg-type]
        )
        await _on_request_exception(
            MagicMock(),
            ctx,
            SimpleNamespace(
                method="POST",
                url=url,
                exception=RuntimeError(f"failed {url}"),
            ),  # type: ignore[arg-type]
        )
    combined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert token not in combined
    assert "bot[REDACTED]" in combined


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
async def test_watchdog_retries_after_delivery_failure_grace_cooldown_and_cancelled_task():
    handler = RingBufferLogHandler(maxlen=100)
    reporter = TelegramReporter()
    reporter.send_alert = AsyncMock(side_effect=[False, True, True, True])
    monitor = WatchdogMonitor(handler, reporter=reporter)

    cancelled = asyncio.get_running_loop().create_future()
    cancelled.cancel()
    running = asyncio.get_running_loop().create_future()
    # Uptime inside startup grace period -> fleet:stale must NOT fire yet
    fake_app = _make_fake_app(bg_tasks={"fleet_refresher": cancelled}, uptime_s=30.0)
    now_m = time.monotonic()

    with (
        patch.object(settings, "enable_telegram_reporter", True),
        patch.object(settings, "telegram_bot_token", "123456:ABCDEFGHIJKLMNOPQRSTUVWX"),
        patch.object(settings, "telegram_chat_id", "99999"),
        patch.object(settings, "watchdog_startup_grace_seconds", 180),
        patch.object(settings, "watchdog_alert_cooldown_seconds", 900),
        patch("app.deps.get_fleet_updated_at", return_value=None),
    ):
        # Sweep 1: cancelled task triggers incident, fleet:stale suppressed during grace; delivery FAILS
        inc1 = await monitor.check_once(fake_app, now_mono=now_m)
        assert "task:fleet_refresher" in inc1
        assert "fleet:stale" not in inc1
        assert reporter.send_alert.await_count == 1

        # If incident recovers after failed delivery, NO phantom recovery alert is sent
        fake_app.state.bg_tasks["fleet_refresher"] = running
        await monitor.check_once(fake_app, now_mono=now_m + 30.0)
        assert reporter.send_alert.await_count == 1

        # Re-introduce cancelled task: delivery succeeds on sweep 3, re-alerts after cooldown expiry
        fake_app.state.bg_tasks["fleet_refresher"] = cancelled
        await monitor.check_once(fake_app, now_mono=now_m + 60.0)
        assert reporter.send_alert.await_count == 2

        # Inside cooldown -> suppressed
        await monitor.check_once(fake_app, now_mono=now_m + 120.0)
        assert reporter.send_alert.await_count == 2

        # Cooldown elapsed -> re-alerts
        await monitor.check_once(fake_app, now_mono=now_m + 961.0)
        assert reporter.send_alert.await_count == 3

        # Recovery after successful notification -> sends recovered notice
        fake_app.state.bg_tasks["fleet_refresher"] = running
        await monitor.check_once(fake_app, now_mono=now_m + 1000.0)
        assert reporter.send_alert.await_count == 4
        assert reporter.send_alert.await_args_list[-1].kwargs["severity"] == "recovered"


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

        await monitor.check_once(fake_app, now_mono=now_m + 60.0)
        assert reporter.send_alert.await_count == 3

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
async def test_health_endpoint_with_active_watchdog_never_leaks_telegram_secrets():
    secret_token = "987654:SUPERSECRETTOKEN1234567890"
    secret_chat = "-100999888777"
    monitor = WatchdogMonitor(RingBufferLogHandler(maxlen=100))
    prev_watchdog = getattr(app.state, "watchdog", None)
    app.state.watchdog = monitor
    try:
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
                assert data["watchdog"]["telegram_configured"] is True
    finally:
        app.state.watchdog = prev_watchdog
