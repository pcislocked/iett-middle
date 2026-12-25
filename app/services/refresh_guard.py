"""Strict global entity cooldown & per-IP hourly sliding window for cache force-refresh."""

from __future__ import annotations

import asyncio
import math
import time
from collections import OrderedDict, deque

from app.config import settings

_HOURLY_WINDOW_SECONDS = 3600.0
_MAX_TRACKED_ENTITIES = 10_000
_MAX_TRACKED_IPS = 4_096

_entity_cooldown_until: OrderedDict[str, float] = OrderedDict()
_ip_hourly_hits: OrderedDict[str, deque[float]] = OrderedDict()
_entity_locks: dict[tuple[int, str], asyncio.Lock] = {}


def get_entity_lock(entity_key: str) -> asyncio.Lock:
    """Return a per-entity asyncio.Lock bound to the currently running event loop."""
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    # Prune locks from closed/previous loops (e.g. pytest test isolation)
    stale_keys = [k for k in _entity_locks if k[0] != loop_id]
    for k in stale_keys:
        _entity_locks.pop(k, None)
    if len(_entity_locks) >= _MAX_TRACKED_ENTITIES and (loop_id, entity_key) not in _entity_locks:
        for k in list(_entity_locks.keys())[: _MAX_TRACKED_ENTITIES // 10]:
            if not _entity_locks[k].locked():
                _entity_locks.pop(k, None)
    lock_key = (loop_id, entity_key)
    lock = _entity_locks.get(lock_key)
    if lock is None:
        lock = asyncio.Lock()
        _entity_locks[lock_key] = lock
    return lock


def get_entity_cooldown_remaining(entity_key: str, *, now_mono: float | None = None) -> int:
    """Return remaining whole seconds on global per-entity force-refresh cooldown."""
    now = time.monotonic() if now_mono is None else now_mono
    until = _entity_cooldown_until.get(entity_key)
    if until is None:
        return 0
    remaining = until - now
    if remaining <= 0.0:
        _entity_cooldown_until.pop(entity_key, None)
        return 0
    return max(1, math.ceil(remaining))


def check_force_refresh_allowed(
    entity_key: str,
    client_ip: str,
    *,
    now_mono: float | None = None,
) -> tuple[bool, int, str]:
    """Verify entity global cooldown and shared per-IP hourly cap without mutating counters."""
    now = time.monotonic() if now_mono is None else now_mono

    entity_rem = get_entity_cooldown_remaining(entity_key, now_mono=now)
    if entity_rem > 0:
        return (
            False,
            entity_rem,
            "Bu kayıt yakın zamanda yenilendi; lütfen soğuma süresi dolunca tekrar deneyin.",
        )

    max_hourly = max(1, int(settings.cache_force_refresh_ip_hourly_max))
    hits = _ip_hourly_hits.get(client_ip)
    if hits is not None:
        cutoff = now - _HOURLY_WINDOW_SECONDS
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if not hits:
            _ip_hourly_hits.pop(client_ip, None)
        elif len(hits) >= max_hourly:
            retry_after = max(1, math.ceil(_HOURLY_WINDOW_SECONDS - (now - hits[0])))
            return (
                False,
                retry_after,
                "Saatlik zorla yenileme limitine ulaştınız; lütfen daha sonra tekrar deneyin.",
            )

    return True, 0, ""


def record_force_refresh_success(
    entity_key: str,
    client_ip: str,
    *,
    now_mono: float | None = None,
) -> None:
    """Record entity cooldown and IP hourly quota usage after a successful upstream refresh."""
    now = time.monotonic() if now_mono is None else now_mono
    cooldown_s = max(1, int(settings.cache_force_refresh_cooldown_seconds))

    if (
        len(_entity_cooldown_until) >= _MAX_TRACKED_ENTITIES
        and entity_key not in _entity_cooldown_until
    ):
        expired = [k for k, until in _entity_cooldown_until.items() if until <= now]
        for k in expired:
            _entity_cooldown_until.pop(k, None)
        if len(_entity_cooldown_until) >= _MAX_TRACKED_ENTITIES:
            _entity_cooldown_until.popitem(last=False)
    _entity_cooldown_until[entity_key] = now + cooldown_s
    _entity_cooldown_until.move_to_end(entity_key)

    hits = _ip_hourly_hits.get(client_ip)
    if hits is None:
        if len(_ip_hourly_hits) >= _MAX_TRACKED_IPS:
            _ip_hourly_hits.popitem(last=False)
        hits = deque()
        _ip_hourly_hits[client_ip] = hits
    else:
        cutoff = now - _HOURLY_WINDOW_SECONDS
        while hits and hits[0] <= cutoff:
            hits.popleft()
        _ip_hourly_hits.move_to_end(client_ip)
    hits.append(now)


def reset_force_refresh_state() -> None:
    """Clear all force-refresh cooldown and IP hourly quota trackers (for tests)."""
    _entity_cooldown_until.clear()
    _ip_hourly_hits.clear()
    _entity_locks.clear()
