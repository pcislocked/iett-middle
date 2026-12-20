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
_dep_deadlines: contextvars.ContextVar[list[float | None] | None] = contextvars.ContextVar(
    "cache_dep_deadlines", default=None
)
_DYNAMIC_PREFIXES = ("stops:arrivals", "routes:announcements", "traffic", "arac:autodetail")


def _record_dep_deadline(fresh_exp: float, stale_exp: float) -> None:
    """Propagate minimum dependency expiration deadlines to an enclosing derived cache fetch."""
    bounds = _dep_deadlines.get()
    if bounds is None:
        return
    if bounds[0] is None or fresh_exp < bounds[0]:
        bounds[0] = fresh_exp
    if bounds[1] is None or stale_exp < bounds[1]:
        bounds[1] = stale_exp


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
_strict_inflight: dict[str, asyncio.Future[tuple[Any, float | None, bool]]] = {}

# Track hit/miss stats per namespace (first segment of key before ":")
_hits: dict[str, int] = {}
_misses: dict[str, int] = {}

MAX_CACHE_SIZE = 10000
MAX_STATS_SIZE = 1000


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
                _record_dep_deadline(fresh_exp, stale_exp)
                return (value, True)
            elif now < stale_exp:
                if len(_hits) < MAX_STATS_SIZE or ns in _hits:
                    _hits[ns] = _hits.get(ns, 0) + 1
                if key.startswith(_DYNAMIC_PREFIXES):
                    _set_cache_hit_time(created_at)
                _record_dep_deadline(fresh_exp, stale_exp)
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


async def cache_peek_unexpired(
    key: str,
    *,
    ignore_entry: object | None = None,
) -> tuple[Any, bool, tuple[Any, float, float, float]] | None:
    """Return (value, is_fresh, entry) if strictly unexpired and not ignored; evict expired."""
    ns = _namespace(key)
    async with _lock:
        entry = _store.get(key)
        if entry is not None:
            value, fresh_exp, stale_exp, created_at = entry
            now = time.monotonic()
            if now >= stale_exp:
                _store.pop(key, None)
            elif ignore_entry is not None and entry is ignore_entry:
                pass
            else:
                is_fresh = now < fresh_exp
                if len(_hits) < MAX_STATS_SIZE or ns in _hits:
                    _hits[ns] = _hits.get(ns, 0) + 1
                if key.startswith(_DYNAMIC_PREFIXES):
                    _set_cache_hit_time(created_at)
                _record_dep_deadline(fresh_exp, stale_exp)
                return (value, is_fresh, entry)
        if len(_misses) < MAX_STATS_SIZE or ns in _misses:
            _misses[ns] = _misses.get(ns, 0) + 1
        return None


async def cache_get_raw_entry(key: str) -> tuple[Any, float, float, float] | None:
    """Return the current raw store entry tuple under lock (for identity tracking)."""
    async with _lock:
        return _store.get(key)


def _release_inflight(
    inflight_map: dict[str, asyncio.Future[Any]],
    key: str,
    fut: asyncio.Future[Any],
) -> None:
    """Atomically cancel an unfinished inflight future and remove it if still registered."""
    if not fut.done():
        fut.cancel()
    if inflight_map.get(key) is fut:
        del inflight_map[key]


def should_retry_cancelled_future(fut: asyncio.Future[Any]) -> bool:
    """Return True only when the shared future was cancelled by its leader and the caller was not cancelled."""
    cur_task = asyncio.current_task()
    return fut.cancelled() and (cur_task is None or cur_task.cancelling() == 0)


def track_background_task(task: asyncio.Task[Any]) -> None:
    """Register a background refresh task so shutdown cancels and awaits it."""
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


async def cache_set(
    key: str,
    value: Any,
    ttl: int,
    stale_ttl: int = 0,
    jitter: bool = False,
    *,
    max_fresh_exp: float | None = None,
    max_stale_exp: float | None = None,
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

            # If still too large, forcefully remove some elements in O(N) instead of O(N log N)
            if len(_store) >= MAX_CACHE_SIZE:
                import itertools

                to_remove = list(itertools.islice(_store.keys(), MAX_CACHE_SIZE // 10))
                for k in to_remove:
                    _store.pop(k, None)

        now = time.monotonic()
        now_time = time.time()
        fresh_exp = now + actual_ttl
        stale_exp = now + actual_ttl + actual_stale
        if max_fresh_exp is not None:
            fresh_exp = min(fresh_exp, max_fresh_exp)
        if max_stale_exp is not None:
            stale_exp = min(stale_exp, max_stale_exp)
        if stale_exp < fresh_exp:
            stale_exp = fresh_exp
        _store.pop(key, None)
        _store[key] = (
            value,
            fresh_exp,
            stale_exp,
            now_time,
        )
        _record_dep_deadline(fresh_exp, stale_exp)
        if key.startswith(_DYNAMIC_PREFIXES):
            _set_cache_hit_time(now_time)
    return None


class SkipCache(Exception):
    """Raise from a fetcher to return a value without caching it."""

    def __init__(self, value: Any):
        self.value = value


_bg_tasks: set[asyncio.Task] = set()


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
    *,
    allow_expired_fallback: bool = True,
    on_stale: Callable[[], None] | None = None,
) -> T:
    """Fetch a value from cache, or execute the fetcher if missing/expired.

    Prevents cache stampedes by ensuring only one concurrent fetcher runs per key.
    If data is stale but within stale_ttl, returns stale data and triggers a background fetch.
    When `allow_expired_fallback=False`, expired entries past `stale_exp` are evicted and never
    served as fallback on upstream errors.
    """
    effective_stale = stale_ttl if stale_ttl > 0 else settings.cache_stale_ttl

    cached = await _cache_get_internal(key)
    if cached is not None:
        value, is_fresh = cached
        if is_fresh:
            return value

        if on_stale is not None:
            on_stale()

        # It's stale. We should return value immediately, but kick off background fetch
        async with _lock:
            if key in _inflight:
                # Already fetching in background
                return value
            fut = asyncio.get_running_loop().create_future()
            fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            _inflight[key] = fut

        async def background_fetch() -> None:
            try:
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
                    key,
                    e,
                )
                if not fut.done():
                    fut.set_exception(e)
            finally:
                _release_inflight(_inflight, key, fut)

        try:
            task = asyncio.create_task(background_fetch())
        except BaseException:
            _release_inflight(_inflight, key, fut)
            raise
        task.add_done_callback(lambda _t: _release_inflight(_inflight, key, fut))
        track_background_task(task)
        return value

    return await _coalesced_fetch(
        key,
        ttl,
        fetcher,
        effective_stale,
        jitter,
        pop_on_error=True,
        allow_expired_fallback=allow_expired_fallback,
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
    allow_expired_fallback: bool = True,
    error_log_prefix: str,
) -> T:
    """Shared stampede-coalesced fetch carrying (value, created_at) from leader to followers."""
    async with _lock:
        stored_entry = _store.get(key)
        if key in _inflight:
            fut = _inflight[key]
            is_leader = False
        else:
            fut = asyncio.get_running_loop().create_future()
            fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            _inflight[key] = fut
            is_leader = True

    def _fallback_if_allowed(exc: Exception) -> tuple[bool, Any]:
        if stored_entry is not None and (
            allow_expired_fallback or time.monotonic() < stored_entry[2]
        ):
            value, _, _, created_at = stored_entry
            logger.warning(
                "%s for cache key '%s': %s. Serving cached fallback.",
                error_log_prefix,
                key,
                exc,
            )
            if key.startswith(_DYNAMIC_PREFIXES):
                _set_cache_hit_time(created_at)
            return (True, value)
        return (False, None)

    if not is_leader:
        try:
            res = await asyncio.shield(fut)
            val, created_at = res
            if key.startswith(_DYNAMIC_PREFIXES) and created_at is not None:
                _set_cache_hit_time(created_at)
            return val
        except asyncio.CancelledError:
            # Retry only if the leader cancelled the shared future while this follower itself was not cancelled.
            if should_retry_cancelled_future(fut):
                return await _coalesced_fetch(
                    key,
                    ttl,
                    fetcher,
                    effective_stale,
                    jitter,
                    pop_on_error=pop_on_error,
                    allow_expired_fallback=allow_expired_fallback,
                    error_log_prefix=error_log_prefix,
                )
            raise
        except Exception as e:
            ok, fallback_val = _fallback_if_allowed(e)
            if ok:
                return fallback_val
            raise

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
        if not fut.done():
            fut.set_exception(e)
        ok, fallback_val = _fallback_if_allowed(e)
        if ok:
            return fallback_val
        if pop_on_error:
            async with _lock:
                _store.pop(key, None)
        raise
    finally:
        _release_inflight(_inflight, key, fut)


async def cache_get_or_fetch_strict(
    key: str,
    ttl: int,
    fetcher: Callable[[], Awaitable[tuple[T, bool]]],
    stale_ttl: int = 0,
    jitter: bool = False,
) -> tuple[T, bool]:
    """Fetch with strict expiration (never serves expired fallback on error)
    and shared degradation metadata `(value, is_degraded)` across concurrent callers.
    """
    effective_stale = stale_ttl if stale_ttl > 0 else settings.cache_stale_ttl

    cached = await cache_peek_unexpired(key)
    if cached is not None:
        value, is_fresh, _entry = cached
        if is_fresh:
            return (value, False)

        # Stale but still within stale_ttl: return stale immediately and refresh in background
        async with _lock:
            if key in _strict_inflight:
                return (value, False)
            fut: asyncio.Future[tuple[Any, float | None, bool]] = (
                asyncio.get_running_loop().create_future()
            )
            fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            _strict_inflight[key] = fut

        async def _bg_refresh() -> None:
            try:
                dep_bounds: list[float | None] = [None, None]
                dep_token = _dep_deadlines.set(dep_bounds)
                try:
                    new_val, is_degraded = await fetcher()
                finally:
                    _dep_deadlines.reset(dep_token)
                now_mono = time.monotonic()
                dep_fresh_expired = dep_bounds[0] is not None and dep_bounds[0] <= now_mono
                if not is_degraded and not dep_fresh_expired:
                    await cache_set(
                        key,
                        new_val,
                        ttl,
                        effective_stale,
                        jitter,
                        max_fresh_exp=dep_bounds[0],
                        max_stale_exp=dep_bounds[1],
                    )
                    entry = _store.get(key)
                    created_at = entry[3] if entry is not None else None
                    if not fut.done():
                        fut.set_result((new_val, created_at, False))
                else:
                    if not fut.done():
                        fut.set_result((new_val, None, is_degraded))
            except SkipCache as e:
                if not fut.done():
                    fut.set_result((e.value, None, False))
            except Exception as exc:
                logger.warning(
                    "Strict background refresh failed for cache key '%s': %s.",
                    key,
                    exc,
                )
                if not fut.done():
                    fut.set_exception(exc)
            finally:
                _release_inflight(_strict_inflight, key, fut)

        try:
            task = asyncio.create_task(_bg_refresh())
        except BaseException:
            _release_inflight(_strict_inflight, key, fut)
            raise
        task.add_done_callback(lambda _t: _release_inflight(_strict_inflight, key, fut))
        track_background_task(task)
        return (value, False)

    return await _coalesced_strict_fetch(key, ttl, fetcher, effective_stale, jitter)


async def _coalesced_strict_fetch(
    key: str,
    ttl: int,
    fetcher: Callable[[], Awaitable[tuple[T, bool]]],
    effective_stale: int,
    jitter: bool,
) -> tuple[T, bool]:
    """Stampede-coalesced strict fetch that propagates (value, is_degraded) and never serves expired entries."""
    async with _lock:
        entry = _store.get(key)
        if entry is not None:
            value, _fresh_exp, stale_exp, created_at = entry
            if time.monotonic() < stale_exp:
                if key.startswith(_DYNAMIC_PREFIXES):
                    _set_cache_hit_time(created_at)
                return (value, False)
            _store.pop(key, None)

        if key in _strict_inflight:
            fut = _strict_inflight[key]
            is_leader = False
        else:
            fut = asyncio.get_running_loop().create_future()
            fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            _strict_inflight[key] = fut
            is_leader = True

    if not is_leader:
        try:
            val, created_at, is_degraded = await asyncio.shield(fut)
            if key.startswith(_DYNAMIC_PREFIXES) and created_at is not None:
                _set_cache_hit_time(created_at)
            return (val, is_degraded)
        except asyncio.CancelledError:
            if should_retry_cancelled_future(fut):
                return await _coalesced_strict_fetch(
                    key, ttl, fetcher, effective_stale, jitter
                )
            raise

    try:
        dep_bounds: list[float | None] = [None, None]
        dep_token = _dep_deadlines.set(dep_bounds)
        try:
            val, is_degraded = await fetcher()
        finally:
            _dep_deadlines.reset(dep_token)
        created_at_val: float | None = None
        now_mono = time.monotonic()
        dep_fresh_expired = dep_bounds[0] is not None and dep_bounds[0] <= now_mono
        if not is_degraded and not dep_fresh_expired:
            await cache_set(
                key,
                val,
                ttl,
                effective_stale,
                jitter,
                max_fresh_exp=dep_bounds[0],
                max_stale_exp=dep_bounds[1],
            )
            entry = _store.get(key)
            created_at_val = entry[3] if entry is not None else None
        if not fut.done():
            fut.set_result((val, created_at_val, is_degraded))
        return (val, is_degraded)
    except SkipCache as e:
        if not fut.done():
            fut.set_result((e.value, None, False))
        return (e.value, False)
    except Exception as exc:
        if not fut.done():
            fut.set_exception(exc)
        raise
    finally:
        _release_inflight(_strict_inflight, key, fut)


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
