"""Self-monitoring system health watchdog with bounded log ring buffer."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

from app.config import settings
from app.services.telegram_reporter import TelegramReporter

logger = logging.getLogger(__name__)


_MAX_BUFFER_LINES = 5000
_MAX_LINE_CHARS = 4096


class RingBufferLogHandler(logging.Handler):
    """Thread-safe bounded in-memory log buffer + rolling ERROR/CRITICAL timestamp tracker."""

    def __init__(self, maxlen: int = 500) -> None:
        super().__init__(level=logging.INFO)
        self._lock = threading.Lock()
        bounded = min(max(50, maxlen), _MAX_BUFFER_LINES)
        self._lines: deque[str] = deque(maxlen=bounded)
        self._error_times: deque[float] = deque(maxlen=2000)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            formatted = self.format(record)
            if len(formatted) > _MAX_LINE_CHARS:
                formatted = formatted[:_MAX_LINE_CHARS] + "… [truncated]"
            now_mono = time.monotonic()
            with self._lock:
                self._lines.append(formatted)
                if record.levelno >= logging.ERROR:
                    self._error_times.append(now_mono)
        except Exception:
            # Logging handlers must never raise into caller code
            pass

    def snapshot_lines(self) -> list[str]:
        with self._lock:
            return list(self._lines)

    def recent_error_count(self, window_seconds: float, now_mono: float | None = None) -> int:
        now = time.monotonic() if now_mono is None else now_mono
        cutoff = now - max(1.0, window_seconds)
        with self._lock:
            while self._error_times and self._error_times[0] < cutoff:
                self._error_times.popleft()
            return len(self._error_times)


class WatchdogMonitor:
    """Periodic health evaluator with cooldown-guarded incident & recovery alerts."""

    def __init__(
        self,
        log_handler: RingBufferLogHandler,
        reporter: TelegramReporter | None = None,
    ) -> None:
        self.log_handler = log_handler
        self.reporter = reporter or TelegramReporter()
        self._active_incidents: dict[str, str] = {}
        self._last_notified: dict[str, float] = {}
        self._last_logged: dict[str, float] = {}
        self._notified_incidents: set[str] = set()
        self._last_check_at: str | None = None

    @staticmethod
    def _emit_incident_log(
        *,
        state: str,
        inc_key: str,
        severity: str,
        detail: str,
        health_snapshot: dict[str, Any],
    ) -> None:
        """Emit a single-line structured JSON incident/recovery record to container stdout."""
        payload = {
            "event": "watchdog_incident",
            "state": state,
            "incident": inc_key,
            "severity": severity,
            "detail": detail,
            "fleet_age_seconds": health_snapshot.get("fleet_age_seconds"),
            "fleet_bus_count": health_snapshot.get("fleet_bus_count"),
        }
        serialized = json.dumps(payload, ensure_ascii=False)
        if state == "opened":
            logger.error("%s", serialized)
        else:
            logger.info("%s", serialized)

    def get_status(self) -> dict[str, Any]:
        """Return safe status metadata for /health (never exposes tokens or chat IDs)."""
        from app.services.ntcapi_client import get_governor_status  # noqa: PLC0415

        return {
            "enabled": bool(settings.enable_telegram_reporter),
            "telegram_configured": self.reporter.is_enabled(),
            "active_incidents": sorted(self._active_incidents.keys()),
            "recent_errors": self.log_handler.recent_error_count(
                settings.watchdog_error_window_seconds
            ),
            "ntcapi_governor": get_governor_status(),
            "last_check_at": self._last_check_at,
        }

    def collect_incidents(
        self,
        app: Any,
        *,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> tuple[dict[str, tuple[str, str]], dict[str, Any]]:
        """Inspect background tasks, fleet freshness, and error spike window."""
        from app.deps import get_fleet_snapshot, get_fleet_updated_at  # noqa: PLC0415
        from app.services.cache import get_cache_stats  # noqa: PLC0415

        now_w = time.time() if now_wall is None else now_wall
        now_m = time.monotonic() if now_mono is None else now_mono
        start_time = getattr(app.state, "start_time", now_w)
        uptime_s = max(0.0, now_w - start_time)

        bg_tasks: dict[str, asyncio.Task[Any]] = getattr(app.state, "bg_tasks", {})
        tasks_status: dict[str, str] = {}
        incidents: dict[str, tuple[str, str]] = {}

        for name, task in bg_tasks.items():
            if name == "watchdog":
                tasks_status[name] = "running"
                continue
            if task.cancelled():
                tasks_status[name] = "cancelled"
                incidents[f"task:{name}"] = (
                    "critical",
                    f"Background task '{name}' was cancelled unexpectedly.",
                )
            elif task.done():
                exc = task.exception()
                if exc is not None:
                    tasks_status[name] = "errored"
                    incidents[f"task:{name}"] = (
                        "critical",
                        f"Background task '{name}' crashed: {type(exc).__name__}: {exc}",
                    )
                else:
                    tasks_status[name] = "stopped"
                    incidents[f"task:{name}"] = (
                        "critical",
                        f"Background task '{name}' exited unexpectedly.",
                    )
            else:
                tasks_status[name] = "running"

        fleet_updated = get_fleet_updated_at()
        fleet_age_s: float | None = None
        if fleet_updated is not None:
            fleet_age_s = max(0.0, now_w - fleet_updated.timestamp())
        if uptime_s >= settings.watchdog_startup_grace_seconds:
            if fleet_age_s is None:
                incidents["fleet:stale"] = (
                    "critical",
                    f"Fleet snapshot has never updated after {int(uptime_s)}s uptime.",
                )
            elif fleet_age_s > settings.watchdog_fleet_stale_seconds:
                incidents["fleet:stale"] = (
                    "critical",
                    f"Fleet data is stale ({int(fleet_age_s)}s old > {settings.watchdog_fleet_stale_seconds}s threshold).",
                )

        recent_errors = self.log_handler.recent_error_count(
            settings.watchdog_error_window_seconds, now_mono=now_m
        )
        if recent_errors >= max(1, settings.watchdog_error_spike_threshold):
            incidents["errors:spike"] = (
                "critical",
                f"Detected {recent_errors} ERROR/CRITICAL logs within last {settings.watchdog_error_window_seconds}s.",
            )

        from app.services.ntcapi_client import get_governor_status  # noqa: PLC0415

        ntcapi_gov = get_governor_status(
            window_seconds=settings.watchdog_ntcapi_throttle_window_seconds,
            now_mono=now_m,
        )
        if ntcapi_gov["cooldown_active"]:
            incidents["ntcapi:cooldown"] = (
                "critical",
                (
                    f"Outbound ntcapi.iett.istanbul circuit breaker is active "
                    f"({ntcapi_gov['cooldown_reason'] or 'upstream block'}; "
                    f"{ntcapi_gov['cooldown_remaining_seconds']:.0f}s remaining)."
                ),
            )
        throttle_threshold = max(1, int(settings.watchdog_ntcapi_throttle_threshold))
        if ntcapi_gov["recent_throttles"] >= throttle_threshold:
            incidents["ntcapi:rate_limit"] = (
                "warning",
                (
                    f"Outbound ntcapi.iett.istanbul rate governor rejected "
                    f"{ntcapi_gov['recent_throttles']} requests within the last "
                    f"{ntcapi_gov['throttle_window_seconds']}s "
                    f"(cap: {ntcapi_gov['max_per_window']} req / {ntcapi_gov['window_seconds']:.0f}s)."
                ),
            )

        health_snapshot = {
            "checked_at": datetime.fromtimestamp(now_w, tz=timezone.utc).isoformat(),
            "uptime_seconds": int(uptime_s),
            "fleet_bus_count": len(get_fleet_snapshot()),
            "fleet_updated_at": fleet_updated.isoformat() if fleet_updated else None,
            "fleet_age_seconds": int(fleet_age_s) if fleet_age_s is not None else None,
            "background_tasks": tasks_status,
            "recent_errors": recent_errors,
            "ntcapi_governor": ntcapi_gov,
            "cache": get_cache_stats(),
        }
        return incidents, health_snapshot

    async def check_once(
        self,
        app: Any,
        *,
        session: Any = None,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> dict[str, tuple[str, str]]:
        """Run one health sweep, sending cooldown-guarded alerts and recovery notices."""
        now_w = time.time() if now_wall is None else now_wall
        now_m = time.monotonic() if now_mono is None else now_mono
        self._last_check_at = datetime.fromtimestamp(now_w, tz=timezone.utc).isoformat()

        incidents, health_snapshot = self.collect_incidents(app, now_wall=now_w, now_mono=now_m)
        cooldown = max(0, settings.watchdog_alert_cooldown_seconds)

        # Notify new or cooldown-elapsed active incidents
        for inc_key, (severity, message) in incidents.items():
            self._active_incidents[inc_key] = message
            last_logged = self._last_logged.get(inc_key)
            if last_logged is None or (now_m - last_logged) >= cooldown:
                self._emit_incident_log(
                    state="opened",
                    inc_key=inc_key,
                    severity=severity,
                    detail=message,
                    health_snapshot=health_snapshot,
                )
                self._last_logged[inc_key] = now_m

            last_sent = self._last_notified.get(inc_key)
            if last_sent is None or (now_m - last_sent) >= cooldown:
                if self.reporter.is_enabled():
                    delivered = await self.reporter.send_alert(
                        title=f"Incident: {inc_key}",
                        body=message,
                        severity=severity,
                        session=session,
                        log_lines=self.log_handler.snapshot_lines(),
                        health_snapshot=health_snapshot,
                    )
                    if delivered:
                        self._last_notified[inc_key] = now_m
                        self._notified_incidents.add(inc_key)
                else:
                    self._last_notified[inc_key] = now_m

        # Notify once for cleared incidents
        resolved_keys = [k for k in self._active_incidents if k not in incidents]
        for inc_key in resolved_keys:
            self._active_incidents.pop(inc_key, None)
            self._last_notified.pop(inc_key, None)
            self._last_logged.pop(inc_key, None)
            recovery_detail = f"Health condition '{inc_key}' has returned to normal."
            self._emit_incident_log(
                state="recovered",
                inc_key=inc_key,
                severity="recovered",
                detail=recovery_detail,
                health_snapshot=health_snapshot,
            )
            was_notified = inc_key in self._notified_incidents
            self._notified_incidents.discard(inc_key)
            if self.reporter.is_enabled() and was_notified:
                await self.reporter.send_alert(
                    title=f"Recovered: {inc_key}",
                    body=recovery_detail,
                    severity="recovered",
                    session=session,
                )

        return incidents


async def watchdog_loop(app: Any, monitor: WatchdogMonitor) -> None:
    """Periodic watchdog background loop with clean cancellation.

    Intentionally passes session=None so TelegramReporter uses an isolated untraced
    aiohttp.ClientSession and never sends bot tokens through iett.outgoing trace hooks.
    """
    interval = max(10, settings.watchdog_interval_seconds)
    while True:
        await asyncio.sleep(interval)
        try:
            await monitor.check_once(app, session=None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Watchdog sweep error: %s", exc)
