"""Simple async-safe in-memory TTL cache."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from typing import Any, Awaitable, Callable, TypeVar, Union

from app.config import settings
from app.utils.lock import LazyLock

logger = logging.getLogger(__name__)

cache_hit_time: contextvars.ContextVar[Union[dict, float, None]] = contextvars.ContextVar(
    "cache_hit_time", default=None
)
_DYNAMIC_PREFIXES = ("stops:arrivals", "routes:announcements", "traffic", "arac:autodetail")


def _set_cache_hit_time(val: float) -> None:
    container = cache_hit_time.get()
    if isinstance(container, dict):
        if container.get("hit_time") is None:
            container["hit_time"] = val
    elif container is None:
        cache_hit_time.set(val)


_store: dict[str, tuple[Any, float, float, float]] = {}
_lock = LazyLock()
_inflight: dict[str, asyncio.Future] = {}

# Track hit/miss stats per namespace (first segment of key before ":")
_hits: dict[str, int] = {}
_misses: dict[str, int] = {}

MAX_CACHE_SIZE = 10000
MAX_STATS_SIZE = 1000
MAX_BG_REFRESH_TASKS = 16
MAX_CONCURRENT_BG_REFRESH = 8
_EPHEMERAL_EVICTION_PREFIXES = (
    "stops:arrivals:",
    "stops:nearby:",
    "stops:search:",
    "routes:buses:",
    "routes:search:",
)


_SENSITIVE_KEY_PREFIXES = ("stops:nearby:", "stops:search:", "routes:search:")


def _safe_log_key(key: str) -> str:
    for prefix in _SENSITIVE_KEY_PREFIXES:
        if key.startswith(prefix):
            return f"{prefix}<redacted>"
    return key


def _namespace(key: str) -> str:
    return key.split(":")[0]


async def _cache_get_internal(key: str) -> tuple[Any, bool] | None:
    ns = _namespace(key)
    async with _lock:
        entry = _store.get(key)
        if entry is not None:
            value, fresh_exp, stale_exp, created_at = entry
            now = time.monotonic()
            if now < fresh_exp:
                if len(_hits) < MAX_STATS_SIZE or ns in _hits:
                    _hits[ns] = _hits.get(ns, 0) + 1
                if key.startswith(_DYNAMIC_PREFIXES):
                    _set_cache_hit_time(created_at)
                return (value, True)
            elif now < stale_exp:
                if len(_hits) < MAX_STATS_SIZE or ns in _hits:
                    _hits[ns] = _hits.get(ns, 0) + 1
                if key.startswith(_DYNAMIC_PREFIXES):
                    _set_cache_hit_time(created_at)
                return (value, False)
            # Expired: don't pop immediately so cache_get_or_fetch can fallback if upstream fails
        if len(_misses) < MAX_STATS_SIZE or ns in _misses:
            _misses[ns] = _misses.get(ns, 0) + 1
        return None


async def cache_get(key: str) -> Any | None:
    result = await _cache_get_internal(key)
    if result is not None:
        value, is_fresh = result
        if is_fresh:
            return value
    return None


async def cache_get_stale_ok(key: str) -> Any | None:
    """Return cached value if within TTL or stale_ttl window."""
    result = await _cache_get_internal(key)
    if result is not None:
        return result[0]
    return None


def cache_is_warm(key: str) -> bool:
    """Read-only synchronous check whether *key* is currently within fresh or stale TTL."""
    entry = _store.get(key)
    if entry is None:
        return False
    _, _, stale_exp, _ = entry
    return time.monotonic() < stale_exp


def cache_peek_fresh(key: str) -> Any | None:
    """Read-only synchronous peek of a cached value without mutating stats or hit_time."""
    entry = _store.get(key)
    if entry is None:
        return None
    value, _, stale_exp, _ = entry
    if time.monotonic() < stale_exp:
        return value
    return None


def cache_peek_created_at(key: str) -> float | None:
    """Read-only synchronous lookup of a cached entry's creation epoch (time.time())."""
    entry = _store.get(key)
    if entry is None:
        return None
    return entry[3]


async def cache_set(
    key: str, value: Any, ttl: int, stale_ttl: int = 0, jitter: bool = False
) -> None:
    if ttl < 0 or stale_ttl < 0:
        raise ValueError("ttl must be >= 0")

    actual_ttl = float(ttl)
    actual_stale = float(stale_ttl)
    if jitter:
        import random

        factor = random.uniform(0.85, 1.15)
        actual_ttl = actual_ttl * factor
        actual_stale = actual_stale * factor

    async with _lock:
        if len(_store) >= MAX_CACHE_SIZE:
            # Sweep expired
            now = time.monotonic()
            expired = [k for k, (_, _, s_exp, _) in _store.items() if now >= s_exp]
            for k in expired:
                _store.pop(k, None)

            # If still too large, prefer evicting short-lived dynamic entries before long-TTL metadata
            if len(_store) >= MAX_CACHE_SIZE:
                import itertools

                evict_quota = max(1, MAX_CACHE_SIZE // 10)
                to_remove = list(
                    itertools.islice(
                        (k for k in _store if k.startswith(_EPHEMERAL_EVICTION_PREFIXES)),
                        evict_quota,
                    )
                )
                if len(to_remove) < evict_quota:
                    already = set(to_remove)
                    needed = evict_quota - len(to_remove)
                    to_remove.extend(
                        itertools.islice((k for k in _store if k not in already), needed)
                    )
                for k in to_remove:
                    _store.pop(k, None)

        now = time.monotonic()
        now_time = time.time()
        _store.pop(key, None)
        _store[key] = (
            value,
            now + actual_ttl,
            now + actual_ttl + actual_stale,
            now_time,
        )
        if key.startswith(_DYNAMIC_PREFIXES):
            _set_cache_hit_time(now_time)
    return None


class SkipCache(Exception):
    """Raise from a fetcher to return a value without caching it."""

    def __init__(self, value: Any):
        self.value = value


_bg_tasks: set[asyncio.Task] = set()
_bg_sem_loop: asyncio.AbstractEventLoop | None = None
_bg_sem: asyncio.Semaphore | None = None


def _get_bg_refresh_sem() -> asyncio.Semaphore:
    global _bg_sem, _bg_sem_loop  # noqa: PLW0603
    loop = asyncio.get_running_loop()
    if _bg_sem is None or _bg_sem_loop is not loop:
        _bg_sem = asyncio.Semaphore(MAX_CONCURRENT_BG_REFRESH)
        _bg_sem_loop = loop
    return _bg_sem


async def cancel_background_tasks() -> None:
    """Cancel and await any active background stale-while-revalidate refresh tasks."""
    tasks = list(_bg_tasks)
    if not tasks:
        return
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _bg_tasks.clear()


T = TypeVar("T")


async def cache_get_or_fetch(
    key: str,
    ttl: int,
    fetcher: Callable[[], Awaitable[T]],
    stale_ttl: int = 0,
    jitter: bool = False,
) -> T:
    """Fetch a value from cache, or execute the fetcher if missing/expired.

    Prevents cache stampedes by ensuring only one concurrent fetcher runs per key.
    If data is stale but within stale_ttl, returns stale data and triggers a background fetch.
    """
    effective_stale = stale_ttl if stale_ttl > 0 else settings.cache_stale_ttl

    cached = await _cache_get_internal(key)
    if cached is not None:
        value, is_fresh = cached
        if is_fresh:
            return value

        # It's stale. Return stale value immediately and kick off bounded background refresh
        async with _lock:
            stale_entry = _store.get(key)
            stale_created_at = stale_entry[3] if stale_entry is not None else None
            if key in _inflight:
                # Already fetching in background
                return value
            if len(_bg_tasks) >= MAX_BG_REFRESH_TASKS:
                logger.debug(
                    "Skipping background SWR refresh for '%s': %d tasks already active",
                    _safe_log_key(key),
                    len(_bg_tasks),
                )
                return value
            fut = asyncio.get_running_loop().create_future()
            fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            _inflight[key] = fut

        async def background_fetch() -> None:
            try:
                async with _get_bg_refresh_sem():
                    new_value = await fetcher()
                await cache_set(key, new_value, ttl, effective_stale, jitter)
                entry = _store.get(key)
                created_at = entry[3] if entry is not None else None
                if not fut.done():
                    fut.set_result((new_value, created_at))
            except SkipCache as e:
                if not fut.done():
                    fut.set_result((e.value, None))
            except Exception as e:
                logger.warning(
                    "Background refresh failed for cache key '%s': %s. Keeping stale fallback.",
                    _safe_log_key(key),
                    type(e).__name__,
                )
                if not fut.done():
                    fut.set_result((value, stale_created_at))
            finally:
                async with _lock:
                    if key in _inflight and _inflight[key] is fut:
                        if not fut.done():
                            fut.cancel()
                        del _inflight[key]

        # create_task copies request_surface. An external budget failure therefore
        # follows the same stale fallback above without spending PWA capacity.
        task = asyncio.create_task(background_fetch())
        _bg_tasks.add(task)

        def _cleanup_bg_task(done_task: asyncio.Task[Any]) -> None:
            _bg_tasks.discard(done_task)
            if _inflight.get(key) is fut:
                if not fut.done():
                    fut.cancel()
                del _inflight[key]

        task.add_done_callback(_cleanup_bg_task)
        return value

    return await _coalesced_fetch(
        key,
        ttl,
        fetcher,
        effective_stale,
        jitter,
        pop_on_error=True,
        error_log_prefix="Upstream error",
    )


async def _coalesced_fetch(
    key: str,
    ttl: int,
    fetcher: Callable[[], Awaitable[T]],
    effective_stale: int,
    jitter: bool,
    *,
    pop_on_error: bool,
    error_log_prefix: str,
    _retried_external_budget: bool = False,
) -> T:
    """Shared stampede-coalesced fetch carrying (value, created_at) from leader to followers."""
    async with _lock:
        stored_entry = _store.get(key)
        # Another PWA follower may already have completed the retry without yielding.
        if _retried_external_budget and stored_entry is not None:
            value, fresh_exp, _, created_at = stored_entry
            if time.monotonic() < fresh_exp:
                if key.startswith(_DYNAMIC_PREFIXES):
                    _set_cache_hit_time(created_at)
                return value
        if key in _inflight:
            fut = _inflight[key]
            is_leader = False
        else:
            fut = asyncio.get_running_loop().create_future()
            fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            _inflight[key] = fut
            is_leader = True

    if not is_leader:
        from app.services.ntcapi_client import ExternalNtcApiBudgetError, request_surface

        try:
            res = await asyncio.shield(fut)
            val, created_at = res
            if key.startswith(_DYNAMIC_PREFIXES) and created_at is not None:
                _set_cache_hit_time(created_at)
            return val
        except ExternalNtcApiBudgetError:
            if request_surface.get() != "pwa" or _retried_external_budget:
                raise
            _retried_external_budget = True
        except asyncio.CancelledError:
            if not fut.cancelled():
                raise

        # A failed leader may still be removing its entry. Never rejoin that future.
        while _inflight.get(key) is fut:
            await asyncio.sleep(0)
        return await _coalesced_fetch(
            key,
            ttl,
            fetcher,
            effective_stale,
            jitter,
            pop_on_error=pop_on_error,
            error_log_prefix=error_log_prefix,
            _retried_external_budget=_retried_external_budget,
        )

    try:
        val = await fetcher()
        await cache_set(key, val, ttl, effective_stale, jitter)
        entry = _store.get(key)
        created_at = entry[3] if entry is not None else None
        if not fut.done():
            fut.set_result((val, created_at))
        return val
    except SkipCache as e:
        if not fut.done():
            fut.set_result((e.value, None))
        return e.value
    except Exception as e:
        if stored_entry is not None:
            value, _, _, created_at = stored_entry
            logger.warning(
                "%s for cache key '%s': %s. Serving cached fallback.",
                error_log_prefix,
                _safe_log_key(key),
                type(e).__name__,
            )
            if key.startswith(_DYNAMIC_PREFIXES):
                _set_cache_hit_time(created_at)
            if not fut.done():
                fut.set_result((value, created_at))
            return value
        if not fut.done():
            fut.set_exception(e)
        if pop_on_error:
            async with _lock:
                _store.pop(key, None)
        raise
    finally:
        async with _lock:
            if key in _inflight and _inflight[key] is fut:
                if not fut.done():
                    fut.cancel()
                del _inflight[key]


async def cache_force_refresh(
    key: str,
    ttl: int,
    fetcher: Callable[[], Awaitable[T]],
    stale_ttl: int = 0,
    jitter: bool = False,
) -> T:
    """Bypass fresh cache to fetch fresh upstream data with stampede protection.

    Preserves existing cached value as fallback if the upstream fetch fails.
    """
    effective_stale = stale_ttl if stale_ttl > 0 else settings.cache_stale_ttl
    return await _coalesced_fetch(
        key,
        ttl,
        fetcher,
        effective_stale,
        jitter,
        pop_on_error=False,
        error_log_prefix="Force refresh failed",
    )


async def cache_delete(key: str) -> bool:
    """Delete a single cache key.

    Returns True only when the key existed and was still unexpired.
    """
    async with _lock:
        existed = False
        entry = _store.get(key)
        if entry is not None:
            _, _, stale_exp, _ = entry
            existed = time.monotonic() < stale_exp
        _store.pop(key, None)
        return existed


async def cache_invalidate_namespace(namespace: str) -> int:
    """Delete all cache keys in a namespace and return number removed.

    A namespace is the first segment before ':' in the key.
    """
    prefix = f"{namespace}:"
    async with _lock:
        now = time.monotonic()
        keys = [k for k in _store if k == namespace or k.startswith(prefix)]
        removed = 0
        for k in keys:
            _, _, stale_exp, _ = _store[k]
            if now < stale_exp:
                removed += 1
            _store.pop(k, None)

        _hits.pop(namespace, None)
        _misses.pop(namespace, None)
        return removed


async def cache_clear() -> int:
    """Clear the full in-memory cache + stats and return removed key count."""
    async with _lock:
        removed = len(_store)
        _store.clear()
        _hits.clear()
        _misses.clear()
        return removed


async def sweep_forever(interval: float = 60.0) -> None:
    """Periodically clean up expired cache entries in the background."""
    while True:
        await asyncio.sleep(interval)
        try:
            async with _lock:
                now = time.monotonic()
                expired = [k for k, (_, _, s_exp, _) in _store.items() if now >= s_exp]
                for k in expired:
                    _store.pop(k, None)
        except Exception:
            import logging

            logging.getLogger(__name__).exception("Error in sweep_forever")


def get_cache_stats() -> dict[str, Any]:
    now = time.monotonic()
    store_items: list[tuple[Any, ...]] = []
    hits_copy: dict[str, int] = {}
    misses_copy: dict[str, int] = {}
    for _ in range(3):
        try:
            store_items = list(_store.values())
            hits_copy = dict(_hits)
            misses_copy = dict(_misses)
            break
        except RuntimeError:
            continue

    active = sum(1 for entry in store_items if len(entry) >= 3 and now < entry[2])
    return {
        "active_keys": active,
        "total_keys": len(store_items),
        "hits": hits_copy,
        "misses": misses_copy,
    }
