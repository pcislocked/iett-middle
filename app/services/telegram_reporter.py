"""Opt-in Telegram alert and redacted in-memory log bundle reporter.

Strictly disabled by default (`ENABLE_TELEGRAM_REPORTER=false`). When disabled or
unconfigured, makes zero outbound network calls.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import zipfile
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from app.config import settings

logger = logging.getLogger(__name__)

# All patterns are single-pass linear O(n) with disjoint classes (CodeQL ReDoS-safe).
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Telegram bot tokens in URLs or bare: bot123456:ABC... or 123456:ABC...
    (re.compile(r"(?i)\bbot\d{6,}:[A-Za-z0-9_-]{20,}"), "bot[REDACTED]"),
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b"), "[REDACTED]"),
    # Proxy / basic-auth URLs: scheme://user:pass@host
    (re.compile(r"(://)([^/\s:@]+):([^/\s@]+)@"), r"\1[REDACTED]:[REDACTED]@"),
    # Standalone Bearer / Basic auth tokens
    (re.compile(r"(?i)\b(Bearer|Basic)[ \t]+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [REDACTED]"),
    # JSON / Python dict quoted key-value secrets & auth headers
    (
        re.compile(
            r"""(?i)(["']?(?:authorization|x-arac-session-key|cookie|telegram_bot_token|telegram_chat_id|client_secret|ybs_password|ibb_data_api_key|api[_-]?key|password|token|secret)["']?[ \t]*[:=][ \t]*)(?:"[^"\r\n]*"|'[^'\r\n]*')"""
        ),
        r'\1"[REDACTED]"',
    ),
    # Unquoted authorization / session / cookie headers
    (
        re.compile(
            r"(?i)((?:authorization|x-arac-session-key|cookie)[ \t]*[:=][ \t]*)[^\r\n,;}\]]+"
        ),
        r"\1[REDACTED]",
    ),
    # Unquoted key/token/password assignments
    (
        re.compile(
            r"(?i)((?:telegram_bot_token|telegram_chat_id|client_secret|ybs_password|ibb_data_api_key|api[_-]?key|password|token|secret)[ \t]*[:=][ \t]*)[^\s,;}\]]+"
        ),
        r"\1[REDACTED]",
    ),
)

_MAX_MESSAGE_CHARS = 3900


def redact_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Scrub known secrets, tokens, passwords, chat IDs, and proxy credentials from text."""
    if not text:
        return ""
    scrubbed = text
    cleaned_extras = sorted(
        {s.strip() for s in extra_secrets if isinstance(s, str) and len(s.strip()) >= 4},
        key=len,
        reverse=True,
    )
    for secret in cleaned_extras:
        scrubbed = scrubbed.replace(secret, "[REDACTED]")
    for pattern, repl in _SECRET_PATTERNS:
        scrubbed = pattern.sub(repl, scrubbed)
    return scrubbed


def _collect_runtime_secrets() -> list[str]:
    candidates: list[str] = []
    for raw in (
        settings.telegram_bot_token,
        settings.telegram_chat_id,
        settings.ntcapi_client_secret,
        settings.ntcapi_ybs_password,
        settings.ibb_data_api_key,
    ):
        if isinstance(raw, str):
            stripped = raw.strip()
            if len(stripped) >= 4:
                candidates.append(stripped)
    for proxy_url in settings.effective_soap_proxy_urls:
        try:
            parsed = urlsplit(proxy_url)
        except ValueError:
            continue
        if parsed.password and len(parsed.password) >= 4:
            candidates.append(parsed.password)
        if parsed.username and parsed.password:
            candidates.append(f"{parsed.username}:{parsed.password}")
    return list(dict.fromkeys(candidates))


def build_log_bundle_zip(
    log_lines: Sequence[str],
    health_snapshot: dict[str, Any],
    extra_secrets: Sequence[str] = (),
) -> bytes:
    """Build a compact redacted in-memory .zip archive containing recent logs + health."""
    secrets = list(dict.fromkeys([*extra_secrets, *_collect_runtime_secrets()]))
    redacted_logs = "\n".join(redact_secrets(line, secrets) for line in log_lines)
    redacted_health = redact_secrets(
        json.dumps(health_snapshot, ensure_ascii=False, indent=2, default=str),
        secrets,
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("logs.txt", redacted_logs.encode("utf-8"))
        zf.writestr("health.json", redacted_health.encode("utf-8"))
    return buf.getvalue()


class TelegramReporter:
    """Opt-in Telegram Bot API alert sender."""

    def is_enabled(self) -> bool:
        return bool(
            settings.enable_telegram_reporter
            and settings.telegram_bot_token
            and settings.telegram_bot_token.strip()
            and settings.telegram_chat_id
            and settings.telegram_chat_id.strip()
        )

    def _base_url(self) -> str:
        base = (settings.telegram_api_base or "https://api.telegram.org").rstrip("/")
        token = (settings.telegram_bot_token or "").strip()
        return f"{base}/bot{token}"

    async def send_alert(
        self,
        *,
        title: str,
        body: str,
        severity: str = "warning",
        session: aiohttp.ClientSession | None = None,
        log_lines: Sequence[str] | None = None,
        health_snapshot: dict[str, Any] | None = None,
    ) -> bool:
        """Send an alert message (and optional redacted .zip log bundle on critical)."""
        if not self.is_enabled():
            return False

        secrets = _collect_runtime_secrets()
        icon = {"critical": "🚨", "warning": "⚠️", "recovered": "✅"}.get(severity, "ℹ️")
        text = redact_secrets(f"{icon} [iett-middle] {title}\n\n{body}", secrets)
        if len(text) > _MAX_MESSAGE_CHARS:
            text = text[:_MAX_MESSAGE_CHARS] + "\n… (truncated)"

        chat_id = (settings.telegram_chat_id or "").strip()
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if settings.telegram_message_thread_id is not None:
            payload["message_thread_id"] = settings.telegram_message_thread_id

        timeout = aiohttp.ClientTimeout(total=10)
        owns_session = session is None
        http = session or aiohttp.ClientSession(timeout=timeout)
        try:
            async with http.post(
                f"{self._base_url()}/sendMessage",
                json=payload,
                timeout=timeout,
            ) as resp:
                if resp.status >= 400:
                    logger.warning("Telegram sendMessage returned HTTP %s", resp.status)
                    return False

            if (
                severity == "critical"
                and settings.watchdog_attach_logs_on_critical
                and log_lines is not None
            ):
                try:
                    bundle = await asyncio.to_thread(
                        build_log_bundle_zip,
                        list(log_lines),
                        health_snapshot or {},
                        secrets,
                    )
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                    form = aiohttp.FormData()
                    form.add_field("chat_id", chat_id)
                    if settings.telegram_message_thread_id is not None:
                        form.add_field(
                            "message_thread_id", str(settings.telegram_message_thread_id)
                        )
                    form.add_field(
                        "caption",
                        redact_secrets(f"Logs for {title} ({stamp} UTC)", secrets)[:900],
                    )
                    form.add_field(
                        "document",
                        bundle,
                        filename=f"iett-middle-logs-{stamp}.zip",
                        content_type="application/zip",
                    )
                    async with http.post(
                        f"{self._base_url()}/sendDocument",
                        data=form,
                        timeout=timeout,
                    ) as doc_resp:
                        if doc_resp.status >= 400:
                            logger.warning(
                                "Telegram sendDocument returned HTTP %s", doc_resp.status
                            )
                except Exception as doc_exc:
                    # Text alert already delivered; isolate attachment failure without leaking URL/token
                    logger.warning("Telegram sendDocument failed (%s)", type(doc_exc).__name__)
            return True
        except Exception as exc:
            # Never log raw URL/token on failure
            logger.warning("Telegram reporter delivery failed (%s)", type(exc).__name__)
            return False
        finally:
            if owns_session:
                await http.close()
