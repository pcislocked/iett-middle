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
_cache_gen: int = 0
_key_gen: dict[str, int] = {}

# Track hit/miss stats per namespace (first segment of key before ":")
_hits: dict[str, int] = {}
_misses: dict[str, int] = {}

# Optional runtime/test override; when None, settings.cache_max_size (default 3000) is enforced.
MAX_CACHE_SIZE: int | None = None
MAX_STATS_SIZE = 1000
MAX_BG_REFRESH_TASKS = 16
MAX_CONCURRENT_BG_REFRESH = 8
_EXTERNAL_INFLIGHT_PREFIX = "\x00ext:"
_EPHEMERAL_EVICTION_PREFIXES = (
    "stops:arrivals:",
    "stops:nearby:",
    "stops:search:",
    "routes:buses:",
    "routes:search:",
)


_SENSITIVE_KEY_PREFIXES = ("stops:nearby:", "stops:search:", "routes:search:")


def _effective_max_cache_size() -> int:
    if MAX_CACHE_SIZE is not None:
        return max(1, int(MAX_CACHE_SIZE))
    return max(1, int(settings.cache_max_size))


def _current_request_surface() -> str:
    from app.services.ntcapi_client import request_surface  # noqa: PLC0415

    return request_surface.get()


def _inflight_key(key: str, surface: str) -> str:
    if surface == "pwa":
        return key
    return f"{_EXTERNAL_INFLIGHT_PREFIX}{key}"


def _base_inflight_key(ikey: str) -> str:
    if ikey.startswith(_EXTERNAL_INFLIGHT_PREFIX):
        return ikey[len(_EXTERNAL_INFLIGHT_PREFIX) :]
    return ikey


def _detach_inflight_for_key_locked(key: str) -> None:
    _inflight.pop(key, None)
    _inflight.pop(f"{_EXTERNAL_INFLIGHT_PREFIX}{key}", None)


def _prune_key_gen_locked() -> None:
    max_entries = max(_effective_max_cache_size() * 2, 1000)
    if len(_key_gen) <= max_entries:
        return
    active_inflight = {_base_inflight_key(ik) for ik in _inflight}
    stale_keys = [k for k in _key_gen if k not in _store and k not in active_inflight]
    for k in stale_keys:
        _key_gen.pop(k, None)
    if len(_key_gen) > max_entries:
        excess = len(_key_gen) - max_entries
        for k in list(_key_gen.keys())[:excess]:
            if k not in active_inflight:
                _key_gen.pop(k, None)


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


def _compute_ttls(ttl: int, stale_ttl: int, jitter: bool) -> tuple[float, float]:
    if ttl < 0 or stale_ttl < 0:
        raise ValueError("ttl must be >= 0")

    actual_ttl = float(ttl)
    actual_stale = float(stale_ttl)
    if jitter:
        import random

        factor = random.uniform(0.85, 1.15)
        actual_ttl = actual_ttl * factor
        actual_stale = actual_stale * factor
    return actual_ttl, actual_stale


def _store_put_locked(key: str, value: Any, actual_ttl: float, actual_stale: float) -> float:
    max_size = _effective_max_cache_size()
    if len(_store) >= max_size:
        # Sweep expired
        now = time.monotonic()
        expired = [k for k, (_, _, s_exp, _) in _store.items() if now >= s_exp]
        for k in expired:
            _store.pop(k, None)

        # If still too large, prefer evicting short-lived dynamic entries before long-TTL metadata
        if len(_store) >= max_size:
            import itertools

            evict_quota = max(1, max_size // 10)
            to_remove = list(
                itertools.islice(
                    (k for k in _store if k.startswith(_EPHEMERAL_EVICTION_PREFIXES)),
                    evict_quota,
                )
            )
            if len(to_remove) < evict_quota:
                already = set(to_remove)
                needed = evict_quota - len(to_remove)
                to_remove.extend(itertools.islice((k for k in _store if k not in already), needed))
            for k in to_remove:
                _store.pop(k, None)
        _prune_key_gen_locked()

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
    return now_time


async def _cache_set_if_gen_matches(
    key: str,
    value: Any,
    ttl: int,
    stale_ttl: int,
    jitter: bool,
    expected_gen: int,
    expected_key_gen: int,
) -> tuple[bool, float | None]:
    actual_ttl, actual_stale = _compute_ttls(ttl, stale_ttl, jitter)
    async with _lock:
        if _cache_gen != expected_gen or _key_gen.get(key, 0) != expected_key_gen:
            return (False, None)
        now_time = _store_put_locked(key, value, actual_ttl, actual_stale)
        return (True, now_time)


async def cache_set(
    key: str, value: Any, ttl: int, stale_ttl: int = 0, jitter: bool = False
) -> None:
    actual_ttl, actual_stale = _compute_ttls(ttl, stale_ttl, jitter)
    async with _lock:
        _store_put_locked(key, value, actual_ttl, actual_stale)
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
        surface = _current_request_surface()
        ikey = _inflight_key(key, surface)
        async with _lock:
            stale_entry = _store.get(key)
            stale_created_at = stale_entry[3] if stale_entry is not None else None
            if ikey in _inflight:
                # Already fetching in background for this surface
                return value
            if len(_bg_tasks) >= MAX_BG_REFRESH_TASKS:
                logger.debug(
                    "Skipping background SWR refresh for '%s': %d tasks already active",
                    _safe_log_key(key),
                    len(_bg_tasks),
                )
                return value
            captured_gen = _cache_gen
            captured_key_gen = _key_gen.get(key, 0)
            fut = asyncio.get_running_loop().create_future()
            fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            _inflight[ikey] = fut

        async def _revalidate() -> None:
            try:
                async with _get_bg_refresh_sem():
                    new_value = await fetcher()
                written, created_at = await _cache_set_if_gen_matches(
                    key,
                    new_value,
                    ttl,
                    effective_stale,
                    jitter,
                    captured_gen,
                    captured_key_gen,
                )
                if not fut.done():
                    fut.set_result((new_value, created_at if written else None))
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
                    if ikey in _inflight and _inflight[ikey] is fut:
                        if not fut.done():
                            fut.cancel()
                        del _inflight[ikey]

        # create_task copies request_surface. External callers stay on an isolated _inflight
        # key so ExternalNtcApiBudgetError never blocks or poisons concurrent PWA fetches.
        task = asyncio.create_task(_revalidate())
        _bg_tasks.add(task)

        def _cleanup_bg_task(done_task: asyncio.Task[Any]) -> None:
            _bg_tasks.discard(done_task)
            if _inflight.get(ikey) is fut:
                if not fut.done():
                    fut.cancel()
                del _inflight[ikey]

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
    surface = _current_request_surface()
    ikey = _inflight_key(key, surface)

    async with _lock:
        stored_entry = _store.get(key)
        # Another PWA follower may already have completed the retry without yielding.
        if _retried_external_budget and stored_entry is not None:
            value, fresh_exp, _, created_at = stored_entry
            if time.monotonic() < fresh_exp:
                if key.startswith(_DYNAMIC_PREFIXES):
                    _set_cache_hit_time(created_at)
                return value
        if ikey in _inflight:
            fut = _inflight[ikey]
            is_leader = False
            captured_gen = _cache_gen
            captured_key_gen = _key_gen.get(key, 0)
        else:
            captured_gen = _cache_gen
            captured_key_gen = _key_gen.get(key, 0)
            fut = asyncio.get_running_loop().create_future()
            fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            _inflight[ikey] = fut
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
        while _inflight.get(ikey) is fut:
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
        written, created_at = await _cache_set_if_gen_matches(
            key,
            val,
            ttl,
            effective_stale,
            jitter,
            captured_gen,
            captured_key_gen,
        )
        if not fut.done():
            fut.set_result((val, created_at if written else None))
        return val
    except SkipCache as e:
        if not fut.done():
            fut.set_result((e.value, None))
        return e.value
    except Exception as e:
        from app.services.ntcapi_client import ExternalNtcApiBudgetError  # noqa: PLC0415

        if isinstance(e, ExternalNtcApiBudgetError):
            if not fut.done():
                fut.set_exception(e)
            raise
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
                if (
                    _cache_gen == captured_gen
                    and _key_gen.get(key, 0) == captured_key_gen
                    and _store.get(key) is stored_entry
                ):
                    _store.pop(key, None)
        raise
    finally:
        async with _lock:
            if ikey in _inflight and _inflight[ikey] is fut:
                if not fut.done():
                    fut.cancel()
                del _inflight[ikey]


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
    """Atomically delete a single cache key, bump its generation, and detach in-flight fetches.

    Returns True only when the key existed and was still unexpired.
    """
    async with _lock:
        existed = False
        entry = _store.get(key)
        if entry is not None:
            _, _, stale_exp, _ = entry
            existed = time.monotonic() < stale_exp
        _store.pop(key, None)
        _key_gen[key] = _key_gen.get(key, 0) + 1
        _detach_inflight_for_key_locked(key)
        _prune_key_gen_locked()
        return existed


async def cache_delete_prefix(prefix: str) -> int:
    """Atomically delete all cache keys matching *prefix*, bump generations, and detach in-flight fetches.

    Returns the number of unexpired entries removed.
    """
    if not prefix:
        return 0
    async with _lock:
        now = time.monotonic()
        store_keys = [k for k in _store if k.startswith(prefix)]
        inflight_entries = [ik for ik in _inflight if _base_inflight_key(ik).startswith(prefix)]
        removed = 0
        bumped: set[str] = set()
        for k in store_keys:
            _, _, stale_exp, _ = _store[k]
            if now < stale_exp:
                removed += 1
            _store.pop(k, None)
            _key_gen[k] = _key_gen.get(k, 0) + 1
            bumped.add(k)
        for ik in inflight_entries:
            base_k = _base_inflight_key(ik)
            if base_k not in bumped:
                _key_gen[base_k] = _key_gen.get(base_k, 0) + 1
                bumped.add(base_k)
            _inflight.pop(ik, None)
        _prune_key_gen_locked()
        return removed


async def cache_invalidate_namespace(namespace: str) -> int:
    """Delete all cache keys in a namespace and return number removed.

    A namespace is the first segment before ':' in the key.
    """
    prefix = f"{namespace}:"
    async with _lock:
        now = time.monotonic()
        keys = [k for k in _store if k == namespace or k.startswith(prefix)]
        inflight_entries = [
            ik
            for ik in _inflight
            if (bk := _base_inflight_key(ik)) == namespace or bk.startswith(prefix)
        ]
        removed = 0
        bumped: set[str] = set()
        for k in keys:
            _, _, stale_exp, _ = _store[k]
            if now < stale_exp:
                removed += 1
            _store.pop(k, None)
            _key_gen[k] = _key_gen.get(k, 0) + 1
            bumped.add(k)
        for ik in inflight_entries:
            base_k = _base_inflight_key(ik)
            if base_k not in bumped:
                _key_gen[base_k] = _key_gen.get(base_k, 0) + 1
                bumped.add(base_k)
            _inflight.pop(ik, None)

        _hits.pop(namespace, None)
        _misses.pop(namespace, None)
        _prune_key_gen_locked()
        return removed


async def cache_clear() -> int:
    """Clear the full in-memory cache + stats, bump global generation, and detach in-flight entries."""
    global _cache_gen  # noqa: PLW0603
    async with _lock:
        removed = len(_store)
        _cache_gen += 1
        _store.clear()
        _key_gen.clear()
        _inflight.clear()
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
                _prune_key_gen_locked()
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
        "max_size": _effective_max_cache_size(),
        "hits": hits_copy,
        "misses": misses_copy,
    }
