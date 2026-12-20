"""Shared FastAPI dependencies and in-memory stores.

Import from here, never from main.py, to avoid circular imports.
"""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import logging
import math
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

try:
    _ISTANBUL_TZ: Any = ZoneInfo("Europe/Istanbul")
except Exception:  # noqa: BLE001
    _ISTANBUL_TZ = timezone(timedelta(hours=3))

import aiohttp

if TYPE_CHECKING:
    from app.models.bus import BusPosition
from fastapi import Request
from slowapi import Limiter

from app.config import settings
from app.models.stop import NearbyStop
from app.services.normalizers.plate import normalize_plate
from app.services.vehicle_cache import PlateClearOp
from app.utils.search_normalize import compact_key, extract_search_keys, score_match, tokenize

logger = logging.getLogger(__name__)

_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _is_trusted_proxy_peer(host: str | None) -> bool:
    """Return True when the direct TCP peer is a trusted local/Docker/Tailscale proxy."""
    if not host:
        return True
    cleaned = host.strip().lower()
    if cleaned in {"testclient", "localhost"}:
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return any(addr in net for net in _TRUSTED_PROXY_NETS)


def get_real_ip(request: Request) -> str:
    """Extract real client IP from proxy headers only when received from a trusted proxy peer."""
    peer_host = request.client.host if request.client else None
    if _is_trusted_proxy_peer(peer_host):
        if cf_ip := request.headers.get("CF-Connecting-IP"):
            return cf_ip.split(",")[0].strip()
        if xfwd := request.headers.get("X-Forwarded-For"):
            return xfwd.split(",")[0].strip()
    return peer_host or "127.0.0.1"


# key_style="endpoint" ensures parameterized endpoints like /v1/routes/{hat_kodu}/buses
# share ONE rate-limit bucket per IP instead of spawning 811 separate per-URL buckets.
limiter = Limiter(key_func=get_real_ip, default_limits=["240/minute"], key_style="endpoint")

# ---------------------------------------------------------------------------
# Per-IP distinct-route cardinality guard for /v1/routes/{hat_kodu}/buses
# ---------------------------------------------------------------------------
_MAX_TRACKED_CARDINALITY_IPS = 4096
_route_buses_cardinality: dict[str, dict[str, float]] = {}


def reset_route_cardinality_tracker() -> None:
    """Reset per-IP distinct-route tracking state (for tests)."""
    _route_buses_cardinality.clear()


def check_route_buses_cardinality(client_ip: str, hat_kodu: str) -> bool:
    """Return False if *client_ip* exceeds distinct route limit within the sliding window."""
    limit = int(settings.route_buses_distinct_limit)
    window = float(settings.route_buses_distinct_window_seconds)
    if limit <= 0 or window <= 0:
        return True

    now = time.monotonic()
    seen = _route_buses_cardinality.get(client_ip)
    if seen is not None:
        expired = [code for code, ts in seen.items() if (now - ts) >= window]
        for code in expired:
            del seen[code]
        if hat_kodu in seen:
            seen[hat_kodu] = now
            return True
        if len(seen) >= limit:
            return False
        seen[hat_kodu] = now
        return True

    if len(_route_buses_cardinality) >= _MAX_TRACKED_CARDINALITY_IPS:
        # Evict expired buckets first; if still full, drop the oldest key
        stale_ips = [
            ip
            for ip, routes_map in _route_buses_cardinality.items()
            if not routes_map or max(routes_map.values()) <= (now - window)
        ]
        for ip in stale_ips:
            _route_buses_cardinality.pop(ip, None)
        if len(_route_buses_cardinality) >= _MAX_TRACKED_CARDINALITY_IPS:
            oldest_ip = next(iter(_route_buses_cardinality))
            _route_buses_cardinality.pop(oldest_ip, None)

    _route_buses_cardinality[client_ip] = {hat_kodu: now}
    return True


# ---------------------------------------------------------------------------
# HTTP session
# ---------------------------------------------------------------------------

_session: aiohttp.ClientSession | None = None


def get_session() -> aiohttp.ClientSession:
    if _session is None:
        raise RuntimeError("HTTP session not initialised")
    return _session


def set_session(s: aiohttp.ClientSession) -> None:
    global _session  # noqa: PLW0603
    _session = s


async def close_session() -> None:
    global _session  # noqa: PLW0603
    if _session is not None:
        await _session.close()
        _session = None


# ---------------------------------------------------------------------------
# Fleet in-memory store
# ---------------------------------------------------------------------------
# kapino → latest BusPosition (as dict for JSON-serialisability)
_fleet: dict[str, dict[str, Any]] = {}
# Normalized clean kapino / plate -> latest BusPosition (O(1) dash/space agnostic lookup)
_clean_fleet: dict[str, dict[str, Any]] = {}
_plate_fleet: dict[str, dict[str, Any]] = {}
# kapino → deque of TrailPoint dicts  {lat, lon, ts}
_trail: dict[str, deque[dict[str, Any]]] = {}
_fleet_updated_at: datetime | None = None
_fleet_updated_at_mono: float | None = None
_fleet_refresh_task: asyncio.Task | None = None
# kapino (upper) → last known route_code (survives when bus parks / goes offline)
_kapino_last_route: dict[str, str] = {}
_kapino_updated_at: dict[str, float] = {}
_kapino_obs_mono: dict[str, float] = {}
_kapino_pos_obs_ts: dict[str, str] = {}
_fleet_update_gen: int = 0
_full_snapshot_gen: int = 0
_kapino_update_gen: dict[str, int] = {}

_CLEAN_ID_RE = re.compile(r"[^A-Z0-9]")

_known_plate_mappings: dict[str, str] = {}
_known_plate_mappings_gen: dict[str, int] = {}
_known_plate_obs_ts: dict[str, str] = {}
_known_plate_obs_mono: dict[str, float] = {}
_known_plate_rev: dict[str, int] = {}
# clean_kapino -> (plate_rev, fleet_gen, last_obs_ts, obs_mono) retained across displacement
_vehicle_plate_floor: dict[str, tuple[int, int, str | None, float]] = {}
_known_plate_is_historical: set[str] = set()
_historical_plate_owners: dict[str, set[str]] = {}
_historical_mapping_rev: int = 0
_historical_plate_rev: dict[str, int] = {}
_plate_invalidated_clean_ks: dict[str, None] = {}
# Ordered sets of inactive eviction candidates for O(1) mixed-workload capacity reconciliation
_inactive_known_hist_ks: dict[str, None] = {}
_inactive_known_live_ks: dict[str, None] = {}
_inactive_persisted_ks: dict[str, None] = {}
# clean_plate -> (plate_rev, fleet_gen, last_obs_ts, obs_mono, last_owner_clean_k)
_plate_last_displacement: dict[str, tuple[int, int, str | None, float, str | None]] = {}
# clean_plate -> last vehicle clean_kapino that authoritatively claimed clean_plate (live or ARAC)
_plate_last_claimant: dict[str, str] = {}
# clean_plate -> (live_plate_rev, historical_rev) of the latest authoritative claim
_plate_claimant_rev: dict[str, tuple[int, int]] = {}
_live_plate_owner: dict[str, str] = {}
_plate_mapping_rev: int = 0
_persisted_plate_mappings: dict[str, str] = {}
_persisted_plate_owner: dict[str, str] = {}
_persisted_plate_seq: dict[str, int] = {}
_plate_displaced_seq_by_kapino: dict[str, int] = {}
_plate_displaced_seq_by_plate: dict[str, int] = {}
# clean_kapino -> (door_number, plate_or_none, hash_value_or_none, seq)
_pending_plate_writes: dict[str, tuple[str, str | None, str | None, int]] = {}
_pending_plate_owner: dict[str, str] = {}
# PlateClearOp -> monotonic sequence order
_pending_plate_clears: dict[PlateClearOp, int] = {}
_deferred_plate_clears: dict[PlateClearOp, int] = {}
_plate_clear_retry_counts: dict[PlateClearOp, int] = {}
# Strict worst-case O(1) secondary indexes over (_pending_plate_clears ∪ _deferred_plate_clears)
_door_clears_active: set[str] = set()
_targeted_clears_active: set[tuple[str, str]] = set()
_wildcard_clears_active: set[str] = set()
_displace_other_by_plate: dict[str, set[str]] = {}
_door_not_plate_by_kapino: dict[str, set[str]] = {}
_plate_persist_consecutive_failures: int = 0
_plate_persist_retry_timer: asyncio.TimerHandle | None = None
_MAX_PLATE_CLEAR_RETRIES = 20
_PLATE_CLEAR_RETRY_BASE_DELAY = 0.25
_plate_persist_seq: int = 0
_plate_persist_task: asyncio.Task[None] | None = None
_active_plate_worker_fut: asyncio.Future[None] | None = None
_active_vehicle_read_futs: set[asyncio.Future[Any]] = set()
_plate_persist_closed: bool = False
_plate_persist_shutting_down: bool = False
_plate_store_epoch: int = 0


async def run_tracked_vehicle_read(fn: Any, *args: Any) -> Any:
    """Run a blocking vehicle_cache read on the executor while tracking it for clean shutdown."""
    if _plate_persist_closed:
        raise RuntimeError("Vehicle SQLite cache is closed")
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[Any] = loop.run_in_executor(None, fn, *args)
    _active_vehicle_read_futs.add(fut)
    fut.add_done_callback(_active_vehicle_read_futs.discard)
    return await asyncio.shield(fut)


def get_fleet_generation() -> int:
    """Return the current monotonic fleet update generation counter."""
    return _fleet_update_gen


def get_plate_mapping_revision() -> int:
    """Return the current monotonic plate-mapping revision counter."""
    return _plate_mapping_rev


def get_historical_plate_revision() -> int:
    """Return the current monotonic historical/ARAC plate replacement revision counter."""
    return _historical_mapping_rev


def reopen_plate_writes() -> None:
    """Allow serialized SQLite plate writes after app startup / test reset."""
    global _plate_persist_closed, _plate_persist_shutting_down  # noqa: PLW0603
    _plate_persist_closed = False
    _plate_persist_shutting_down = False


def clear_fleet_store() -> None:
    """Clear all in-memory fleet state (used for test teardown)."""
    global _fleet_updated_at, _fleet_updated_at_mono, _fleet_update_gen, _full_snapshot_gen
    global _plate_persist_seq, _plate_persist_task, _active_plate_worker_fut
    global _plate_persist_closed, _plate_persist_shutting_down, _plate_store_epoch
    global _plate_mapping_rev, _historical_mapping_rev
    global _plate_persist_consecutive_failures, _plate_persist_retry_timer
    _fleet_updated_at = _fleet_updated_at_mono = None
    _fleet_update_gen = 0
    _full_snapshot_gen = 0
    _plate_mapping_rev = 0
    _historical_mapping_rev = 0
    _plate_persist_seq = 0
    _plate_persist_closed = False
    _plate_persist_shutting_down = False
    _plate_persist_consecutive_failures = 0
    _plate_store_epoch += 1
    if _plate_persist_retry_timer is not None:
        _plate_persist_retry_timer.cancel()
        _plate_persist_retry_timer = None
    task = _plate_persist_task
    _plate_persist_task = None
    _active_plate_worker_fut = None
    if task is not None and not task.done():
        task.cancel()
    _fleet.clear()
    _clean_fleet.clear()
    _plate_fleet.clear()
    _trail.clear()
    _kapino_last_route.clear()
    _kapino_updated_at.clear()
    _kapino_obs_mono.clear()
    _kapino_pos_obs_ts.clear()
    _kapino_update_gen.clear()
    _known_plate_mappings.clear()
    _known_plate_mappings_gen.clear()
    _known_plate_obs_ts.clear()
    _known_plate_obs_mono.clear()
    _known_plate_rev.clear()
    _vehicle_plate_floor.clear()
    _known_plate_is_historical.clear()
    _historical_plate_owners.clear()
    _historical_plate_rev.clear()
    _plate_invalidated_clean_ks.clear()
    _inactive_known_hist_ks.clear()
    _inactive_known_live_ks.clear()
    _inactive_persisted_ks.clear()
    _plate_last_displacement.clear()
    _plate_last_claimant.clear()
    _plate_claimant_rev.clear()
    _live_plate_owner.clear()
    _persisted_plate_mappings.clear()
    _persisted_plate_owner.clear()
    _persisted_plate_seq.clear()
    _plate_displaced_seq_by_kapino.clear()
    _plate_displaced_seq_by_plate.clear()
    _pending_plate_writes.clear()
    _pending_plate_owner.clear()
    _clear_all_plate_clears()


def _sync_known_inactive_index(clean_k: str) -> None:
    """Keep inactive known-plate eviction pools synchronized in O(1)."""
    if not clean_k:
        return
    _inactive_known_hist_ks.pop(clean_k, None)
    _inactive_known_live_ks.pop(clean_k, None)
    if clean_k in _known_plate_mappings and clean_k not in _clean_fleet:
        if clean_k in _known_plate_is_historical:
            _inactive_known_hist_ks[clean_k] = None
        else:
            _inactive_known_live_ks[clean_k] = None


def _sync_persisted_inactive_index(clean_k: str) -> None:
    """Keep inactive persisted write-suppression eviction pool synchronized in O(1)."""
    if not clean_k:
        return
    _inactive_persisted_ks.pop(clean_k, None)
    if (
        clean_k in _persisted_plate_mappings
        and clean_k not in _clean_fleet
        and clean_k not in _pending_plate_writes
    ):
        _inactive_persisted_ks[clean_k] = None


def _add_historical_plate_owner(clean_k: str, clean_p: str) -> None:
    if not clean_k or not clean_p:
        return
    _known_plate_is_historical.add(clean_k)
    _historical_plate_owners.setdefault(clean_p, set()).add(clean_k)


def _discard_historical_plate_owner(clean_k: str, old_plate: Any = None) -> None:
    if not clean_k:
        return
    _known_plate_is_historical.discard(clean_k)
    ref_plate = (
        old_plate
        if isinstance(old_plate, str) and old_plate
        else _known_plate_mappings.get(clean_k)
    )
    if isinstance(ref_plate, str) and ref_plate:
        old_clean_p = _CLEAN_ID_RE.sub("", ref_plate.upper())
        if old_clean_p:
            owners = _historical_plate_owners.get(old_clean_p)
            if owners is not None:
                owners.discard(clean_k)
                if not owners:
                    _historical_plate_owners.pop(old_clean_p, None)


def _trim_bounded_dict(d: dict[Any, Any], max_size: int) -> None:
    if len(d) < max_size:
        return
    drop_count = max(1, max_size // 10)
    for key in list(d.keys())[:drop_count]:
        d.pop(key, None)


def _record_plate_displacement(
    clean_p: str,
    *,
    plate_rev: int,
    fleet_gen: int,
    obs_ts: Any,
    obs_mono: float,
    owner_clean_k: str | None,
) -> None:
    """Retain bounded per-plate displacement revision and timestamp after ownership transitions."""
    if not clean_p:
        return
    cand_ts = (
        obs_ts.strip()
        if isinstance(obs_ts, str) and _parse_observation_ts(obs_ts) is not None
        else None
    )
    prev = _plate_last_displacement.pop(clean_p, None)
    if prev is not None:
        prev_rev, prev_gen, prev_ts, prev_mono, _ = prev
        next_rev = max(prev_rev, plate_rev)
        next_gen = max(prev_gen, fleet_gen)
        if prev_ts is not None and cand_ts is not None:
            prev_elapsed = max(0.0, obs_mono - prev_mono)
            if _is_strictly_older_observation(cand_ts, prev_ts, elapsed_seconds=prev_elapsed):
                best_ts, best_mono = prev_ts, prev_mono
            else:
                best_ts, best_mono = cand_ts, obs_mono
        elif cand_ts is not None:
            best_ts, best_mono = cand_ts, obs_mono
        elif prev_ts is not None:
            best_ts, best_mono = prev_ts, prev_mono
        else:
            best_ts, best_mono = None, obs_mono
        _plate_last_displacement[clean_p] = (next_rev, next_gen, best_ts, best_mono, owner_clean_k)
        return

    _trim_bounded_dict(_plate_last_displacement, _MAX_KNOWN_PLATE_MAPPINGS)
    _plate_last_displacement[clean_p] = (plate_rev, fleet_gen, cand_ts, obs_mono, owner_clean_k)


def _record_plate_claimant(
    clean_p: str,
    owner_clean_k: str,
    *,
    plate_rev: int | None = None,
    hist_rev: int | None = None,
) -> None:
    if not clean_p or not owner_clean_k:
        return
    if clean_p in _plate_last_claimant:
        _plate_last_claimant.pop(clean_p, None)
    else:
        _trim_bounded_dict(_plate_last_claimant, _MAX_KNOWN_PLATE_MAPPINGS)
    _plate_last_claimant[clean_p] = owner_clean_k
    if plate_rev is not None or hist_rev is not None:
        prev_pr, prev_hr = _plate_claimant_rev.pop(clean_p, (0, 0))
        if prev_pr == 0 and prev_hr == 0:
            _trim_bounded_dict(_plate_claimant_rev, _MAX_KNOWN_PLATE_MAPPINGS)
        _plate_claimant_rev[clean_p] = (
            max(prev_pr, plate_rev) if plate_rev is not None else prev_pr,
            max(prev_hr, hist_rev) if hist_rev is not None else prev_hr,
        )


def _set_historical_plate_rev(clean_k: str, rev: int) -> None:
    if not clean_k:
        return
    if clean_k in _historical_plate_rev:
        _historical_plate_rev.pop(clean_k, None)
    else:
        _trim_bounded_dict(_historical_plate_rev, _MAX_KNOWN_PLATE_MAPPINGS)
    _historical_plate_rev[clean_k] = rev


def _record_vehicle_plate_floor(
    clean_k: str,
    *,
    plate_rev: int,
    fleet_gen: int,
    obs_ts: Any,
    obs_mono: float,
) -> None:
    """Retain bounded per-vehicle plate revision and observation timestamp across displacements."""
    if not clean_k:
        return
    cand_ts = (
        obs_ts.strip()
        if isinstance(obs_ts, str) and _parse_observation_ts(obs_ts) is not None
        else None
    )
    prev = _vehicle_plate_floor.pop(clean_k, None)
    if prev is not None:
        prev_rev, prev_gen, prev_ts, prev_mono = prev
        next_rev = max(prev_rev, plate_rev)
        next_gen = max(prev_gen, fleet_gen)
        if prev_ts is not None and cand_ts is not None:
            prev_elapsed = max(0.0, obs_mono - prev_mono)
            if _is_strictly_older_observation(cand_ts, prev_ts, elapsed_seconds=prev_elapsed):
                best_ts, best_mono = prev_ts, prev_mono
            else:
                best_ts, best_mono = cand_ts, obs_mono
        elif cand_ts is not None:
            best_ts, best_mono = cand_ts, obs_mono
        elif prev_ts is not None:
            best_ts, best_mono = prev_ts, prev_mono
        else:
            best_ts, best_mono = None, obs_mono
        _vehicle_plate_floor[clean_k] = (next_rev, next_gen, best_ts, best_mono)
        return

    _trim_bounded_dict(_vehicle_plate_floor, _MAX_KNOWN_PLATE_MAPPINGS)
    _vehicle_plate_floor[clean_k] = (plate_rev, fleet_gen, cand_ts, obs_mono)


def _record_plate_displaced_seq(clean_k: str, seq: int) -> None:
    if not clean_k or seq <= 0:
        return
    prev = _plate_displaced_seq_by_kapino.pop(clean_k, 0)
    if prev == 0:
        _trim_bounded_dict(_plate_displaced_seq_by_kapino, _MAX_KNOWN_PLATE_MAPPINGS)
    _plate_displaced_seq_by_kapino[clean_k] = max(prev, seq)


def _record_plate_displaced_plate_seq(clean_p: str, seq: int) -> None:
    if not clean_p or seq <= 0:
        return
    prev = _plate_displaced_seq_by_plate.pop(clean_p, 0)
    if prev == 0:
        _trim_bounded_dict(_plate_displaced_seq_by_plate, _MAX_KNOWN_PLATE_MAPPINGS)
    _plate_displaced_seq_by_plate[clean_p] = max(prev, seq)


def _mark_vehicle_plate_invalidated(clean_k: str) -> None:
    """Record a door-level invalidation revision independently of existing RAM mappings."""
    global _historical_mapping_rev  # noqa: PLW0603
    if not clean_k:
        return
    _historical_mapping_rev += 1
    _set_historical_plate_rev(clean_k, _historical_mapping_rev)
    if clean_k in _plate_invalidated_clean_ks:
        _plate_invalidated_clean_ks.pop(clean_k, None)
    else:
        _trim_bounded_dict(_plate_invalidated_clean_ks, _MAX_KNOWN_PLATE_MAPPINGS)
    _plate_invalidated_clean_ks[clean_k] = None


def _evict_persisted_plate_entry(clean_k: str, expected_clean_p: str = "") -> None:
    """Invalidate write-suppression maps for *clean_k* (or for *expected_clean_p* only)."""
    persisted = _persisted_plate_mappings.get(clean_k)
    if isinstance(persisted, str) and persisted:
        pers_cp = _CLEAN_ID_RE.sub("", persisted.upper())
        if not expected_clean_p or pers_cp == expected_clean_p:
            _persisted_plate_mappings.pop(clean_k, None)
            _persisted_plate_seq.pop(clean_k, None)
            _sync_persisted_inactive_index(clean_k)
            if pers_cp and _persisted_plate_owner.get(pers_cp) == clean_k:
                _persisted_plate_owner.pop(pers_cp, None)
    if expected_clean_p and _persisted_plate_owner.get(expected_clean_p) == clean_k:
        _persisted_plate_owner.pop(expected_clean_p, None)


def _index_clear_op(op: PlateClearOp) -> None:
    if op.scope == "door" and op.kapino:
        _door_clears_active.add(op.kapino)
    elif op.scope == "targeted" and op.kapino and op.plate:
        _targeted_clears_active.add((op.kapino, op.plate))
    elif op.scope == "wildcard" and op.plate:
        _wildcard_clears_active.add(op.plate)
    elif op.scope == "displace_other" and op.kapino and op.plate:
        _displace_other_by_plate.setdefault(op.plate, set()).add(op.kapino)
    elif op.scope == "door_not_plate" and op.kapino and op.plate:
        _door_not_plate_by_kapino.setdefault(op.kapino, set()).add(op.plate)


def _unindex_clear_op_if_absent(op: PlateClearOp) -> None:
    if op in _pending_plate_clears or op in _deferred_plate_clears:
        return
    if op.scope == "door" and op.kapino:
        _door_clears_active.discard(op.kapino)
    elif op.scope == "targeted" and op.kapino and op.plate:
        _targeted_clears_active.discard((op.kapino, op.plate))
    elif op.scope == "wildcard" and op.plate:
        _wildcard_clears_active.discard(op.plate)
    elif op.scope == "displace_other" and op.kapino and op.plate:
        bucket = _displace_other_by_plate.get(op.plate)
        if bucket is not None:
            bucket.discard(op.kapino)
            if not bucket:
                _displace_other_by_plate.pop(op.plate, None)
    elif op.scope == "door_not_plate" and op.kapino and op.plate:
        bucket = _door_not_plate_by_kapino.get(op.kapino)
        if bucket is not None:
            bucket.discard(op.plate)
            if not bucket:
                _door_not_plate_by_kapino.pop(op.kapino, None)


def _trim_clear_store(store: dict[PlateClearOp, int], max_size: int) -> None:
    if len(store) < max_size:
        return
    drop_count = max(1, max_size // 10)
    for key in list(store.keys())[:drop_count]:
        store.pop(key, None)
        _unindex_clear_op_if_absent(key)


def _set_clear_op(store: dict[PlateClearOp, int], op: PlateClearOp, seq: int) -> None:
    prev = store.get(op, 0)
    if op not in store:
        _trim_clear_store(store, _MAX_KNOWN_PLATE_MAPPINGS * 2)
    store[op] = max(prev, seq)
    _index_clear_op(op)


def _pop_clear_op(store: dict[PlateClearOp, int], op: PlateClearOp) -> int | None:
    val = store.pop(op, None)
    if val is not None:
        _unindex_clear_op_if_absent(op)
    return val


def _clear_all_plate_clears() -> None:
    _pending_plate_clears.clear()
    _deferred_plate_clears.clear()
    _plate_clear_retry_counts.clear()
    _door_clears_active.clear()
    _targeted_clears_active.clear()
    _wildcard_clears_active.clear()
    _displace_other_by_plate.clear()
    _door_not_plate_by_kapino.clear()


def _has_outstanding_plate_clear(clean_k: str, clean_p: str) -> bool:
    """Return True in strict worst-case O(1) if any pending or deferred SQLite clear affects (clean_k, clean_p)."""
    if clean_k:
        if clean_k in _door_clears_active:
            return True
        if clean_p and (clean_k, clean_p) in _targeted_clears_active:
            return True
        kept = _door_not_plate_by_kapino.get(clean_k)
        if kept and (not clean_p or len(kept) > 1 or clean_p not in kept):
            return True
    if clean_p:
        if clean_p in _wildcard_clears_active:
            return True
        excl = _displace_other_by_plate.get(clean_p)
        if excl and (len(excl) > 1 or clean_k not in excl):
            return True
    return False


def _should_persist_plate_write(clean_k: str, norm_p: str) -> bool:
    """Centralized write-suppression policy: never suppress when pending writes or clears exist."""
    if not clean_k or not norm_p:
        return False
    clean_p = _CLEAN_ID_RE.sub("", norm_p.upper())
    return (
        _persisted_plate_mappings.get(clean_k) != norm_p
        or clean_k in _pending_plate_writes
        or _has_outstanding_plate_clear(clean_k, clean_p)
    )


def _queue_plate_clear_op(op: PlateClearOp, *, seq: int | None = None) -> int:
    """Record a typed transactional SQLite plate-clear independent of coalesced upserts.

    Immediately updates O(1) outstanding-clear indexes and invalidates affected persisted
    write-suppression entries so subsequent valid reclaims before the writer drains are
    never falsely suppressed.
    """
    global _plate_persist_seq  # noqa: PLW0603
    if _plate_persist_closed:
        return 0
    if op.scope == "door" and not op.kapino:
        return 0
    if op.scope in ("targeted", "displace_other", "door_not_plate") and (
        not op.kapino or not op.plate
    ):
        return 0
    if op.scope == "wildcard" and not op.plate:
        return 0

    if seq is None or seq <= 0:
        _plate_persist_seq += 1
        eff_seq = _plate_persist_seq
    else:
        eff_seq = seq

    _set_clear_op(_pending_plate_clears, op, eff_seq)

    if op.scope == "door":
        _evict_persisted_plate_entry(op.kapino)
        _mark_vehicle_plate_invalidated(op.kapino)
        _record_plate_displaced_seq(op.kapino, eff_seq)
    elif op.scope == "targeted":
        _evict_persisted_plate_entry(op.kapino, op.plate)
        _record_plate_displaced_seq(op.kapino, eff_seq)
        _record_plate_displaced_plate_seq(op.plate, eff_seq)
    elif op.scope == "wildcard":
        owner_k = _persisted_plate_owner.get(op.plate)
        if owner_k:
            _evict_persisted_plate_entry(owner_k, op.plate)
        _record_plate_displaced_plate_seq(op.plate, eff_seq)
    elif op.scope == "displace_other":
        owner_k = _persisted_plate_owner.get(op.plate)
        if owner_k and owner_k != op.kapino and _persisted_plate_seq.get(owner_k, 0) <= eff_seq:
            _evict_persisted_plate_entry(owner_k, op.plate)
        _record_plate_displaced_plate_seq(op.plate, eff_seq)
    elif op.scope == "door_not_plate":
        pers_p = _persisted_plate_mappings.get(op.kapino)
        if (
            isinstance(pers_p, str)
            and pers_p
            and _CLEAN_ID_RE.sub("", pers_p.upper()) != op.plate
            and _persisted_plate_seq.get(op.kapino, 0) <= eff_seq
        ):
            _evict_persisted_plate_entry(op.kapino)
    return eff_seq


def _queue_plate_clear(target_clean_k: str, clean_p: str) -> int:
    """Compatibility helper mapping legacy (target_clean_k, clean_p) pairs to typed PlateClearOp."""
    if not target_clean_k and not clean_p:
        return 0
    if target_clean_k.startswith("!") and clean_p:
        return _queue_plate_clear_op(PlateClearOp("displace_other", target_clean_k[1:], clean_p))
    if target_clean_k and clean_p:
        return _queue_plate_clear_op(PlateClearOp("targeted", target_clean_k, clean_p))
    if target_clean_k:
        return _queue_plate_clear_op(PlateClearOp("door", target_clean_k, ""))
    return _queue_plate_clear_op(PlateClearOp("wildcard", "", clean_p))


def _clear_vehicle_plate_in_ram(
    clean_k: str,
    expected_clean_p: str = "",
    *,
    mark_invalidated: bool = True,
) -> set[str]:
    """Clear a displaced or expired plate assignment for *clean_k* across all RAM indexes.

    Set ``mark_invalidated=False`` for ordinary RAM TTL expiration so valid SQLite
    historical fallback survives while still advancing per-vehicle revision guards.
    Returns the set of normalized plates cleared from *clean_k*.
    """
    global _historical_mapping_rev  # noqa: PLW0603
    cleared_plates: set[str] = set()
    prev_known = _known_plate_mappings.get(clean_k)
    prev_known_clean = (
        _CLEAN_ID_RE.sub("", prev_known.upper()) if isinstance(prev_known, str) else ""
    )
    if prev_known is not None and (not expected_clean_p or prev_known_clean == expected_clean_p):
        if prev_known_clean:
            cleared_plates.add(prev_known_clean)
        _discard_historical_plate_owner(clean_k, prev_known)
        _release_live_plate_owner(prev_known, clean_k)
        _known_plate_mappings.pop(clean_k, None)
        _known_plate_mappings_gen.pop(clean_k, None)
        _known_plate_obs_ts.pop(clean_k, None)
        _known_plate_obs_mono.pop(clean_k, None)
        _known_plate_rev.pop(clean_k, None)
        _sync_known_inactive_index(clean_k)
    bus = _clean_fleet.get(clean_k)
    if bus is not None:
        bus_pl = bus.get("plate")
        bus_clean_p = (
            _CLEAN_ID_RE.sub("", str(bus_pl).upper()) if isinstance(bus_pl, str) and bus_pl else ""
        )
        if bus_clean_p and (not expected_clean_p or bus_clean_p == expected_clean_p):
            cleared_plates.add(bus_clean_p)
            _release_live_plate_owner(bus_pl, clean_k)
            bus["plate"] = None
            indexed = _plate_fleet.get(bus_clean_p)
            if indexed is not None:
                idx_k = _CLEAN_ID_RE.sub("", str(indexed.get("kapino") or "").upper())
                if idx_k == clean_k:
                    _plate_fleet.pop(bus_clean_p, None)
    if expected_clean_p:
        if _live_plate_owner.get(expected_clean_p) == clean_k:
            cleared_plates.add(expected_clean_p)
            _live_plate_owner.pop(expected_clean_p, None)
        indexed2 = _plate_fleet.get(expected_clean_p)
        if indexed2 is not None:
            idx_k2 = _CLEAN_ID_RE.sub("", str(indexed2.get("kapino") or "").upper())
            if idx_k2 == clean_k:
                cleared_plates.add(expected_clean_p)
                _plate_fleet.pop(expected_clean_p, None)
    if clean_k and (cleared_plates or not expected_clean_p):
        if mark_invalidated:
            _mark_vehicle_plate_invalidated(clean_k)
        else:
            _historical_mapping_rev += 1
            _set_historical_plate_rev(clean_k, _historical_mapping_rev)
    return cleared_plates


def _can_record_persisted_plate(clean_k: str, clean_p: str, write_seq: int) -> bool:
    """Return True only when *write_seq* has not been superseded by a newer clear or write."""
    if write_seq > 0:
        if write_seq < _persisted_plate_seq.get(clean_k, 0):
            return False
        if write_seq < _plate_displaced_seq_by_kapino.get(clean_k, 0):
            return False
        if clean_p and write_seq < _plate_displaced_seq_by_plate.get(clean_p, 0):
            return False
    return True


def _reconcile_completed_plate_clear(op: PlateClearOp, clear_seq: int) -> None:
    """Reconcile write-suppression maps when a typed SQLite plate clear commits in order."""
    if op.scope == "displace_other":
        owner_k = _persisted_plate_owner.get(op.plate)
        if owner_k and owner_k != op.kapino and _persisted_plate_seq.get(owner_k, 0) <= clear_seq:
            _persisted_plate_owner.pop(op.plate, None)
            owner_p = _persisted_plate_mappings.get(owner_k)
            if isinstance(owner_p, str) and _CLEAN_ID_RE.sub("", owner_p.upper()) == op.plate:
                _persisted_plate_mappings.pop(owner_k, None)
                _persisted_plate_seq.pop(owner_k, None)
                _sync_persisted_inactive_index(owner_k)
    elif op.scope == "door_not_plate":
        if _persisted_plate_seq.get(op.kapino, 0) <= clear_seq:
            pers_p = _persisted_plate_mappings.get(op.kapino)
            if isinstance(pers_p, str) and pers_p:
                pers_cp = _CLEAN_ID_RE.sub("", pers_p.upper())
                if pers_cp != op.plate:
                    _persisted_plate_mappings.pop(op.kapino, None)
                    _persisted_plate_seq.pop(op.kapino, None)
                    _sync_persisted_inactive_index(op.kapino)
                    if pers_cp and _persisted_plate_owner.get(pers_cp) == op.kapino:
                        _persisted_plate_owner.pop(pers_cp, None)
    elif op.scope == "targeted":
        pers_p = _persisted_plate_mappings.get(op.kapino)
        if (
            isinstance(pers_p, str)
            and _CLEAN_ID_RE.sub("", pers_p.upper()) == op.plate
            and _persisted_plate_seq.get(op.kapino, 0) <= clear_seq
        ):
            _persisted_plate_mappings.pop(op.kapino, None)
            _persisted_plate_seq.pop(op.kapino, None)
            _sync_persisted_inactive_index(op.kapino)
            if _persisted_plate_owner.get(op.plate) == op.kapino:
                _persisted_plate_owner.pop(op.plate, None)
    elif op.scope == "door":
        if _persisted_plate_seq.get(op.kapino, 0) <= clear_seq:
            pers_p = _persisted_plate_mappings.pop(op.kapino, None)
            _persisted_plate_seq.pop(op.kapino, None)
            _sync_persisted_inactive_index(op.kapino)
            if isinstance(pers_p, str) and pers_p:
                pers_cp = _CLEAN_ID_RE.sub("", pers_p.upper())
                if pers_cp and _persisted_plate_owner.get(pers_cp) == op.kapino:
                    _persisted_plate_owner.pop(pers_cp, None)
    elif op.scope == "wildcard":
        owner_k = _persisted_plate_owner.get(op.plate)
        if owner_k and _persisted_plate_seq.get(owner_k, 0) <= clear_seq:
            _persisted_plate_owner.pop(op.plate, None)
            owner_p = _persisted_plate_mappings.get(owner_k)
            if isinstance(owner_p, str) and _CLEAN_ID_RE.sub("", owner_p.upper()) == op.plate:
                _persisted_plate_mappings.pop(owner_k, None)
                _persisted_plate_seq.pop(owner_k, None)
                _sync_persisted_inactive_index(owner_k)


def _record_persisted_plate_owner(clean_k: str, plate: str, seq: int = 0) -> None:
    """Track unique SQLite plate ownership while enforcing bounded capacity."""
    clean_p = _CLEAN_ID_RE.sub("", plate.upper())
    if not _can_record_persisted_plate(clean_k, clean_p, seq):
        return
    _evict_persisted_plate_mappings_if_full(clean_k)
    prev_plate = _persisted_plate_mappings.get(clean_k)
    if isinstance(prev_plate, str) and prev_plate:
        prev_cp = _CLEAN_ID_RE.sub("", prev_plate.upper())
        if prev_cp and prev_cp != clean_p and _persisted_plate_owner.get(prev_cp) == clean_k:
            _persisted_plate_owner.pop(prev_cp, None)
    if clean_p:
        prev_owner = _persisted_plate_owner.get(clean_p)
        if prev_owner and prev_owner != clean_k:
            prev_owner_plate = _persisted_plate_mappings.get(prev_owner)
            if (
                isinstance(prev_owner_plate, str)
                and _CLEAN_ID_RE.sub("", prev_owner_plate.upper()) == clean_p
            ):
                _persisted_plate_mappings.pop(prev_owner, None)
                _persisted_plate_seq.pop(prev_owner, None)
                _sync_persisted_inactive_index(prev_owner)
        _persisted_plate_owner[clean_p] = clean_k
    _persisted_plate_mappings[clean_k] = plate
    if seq > 0:
        _persisted_plate_seq[clean_k] = max(seq, _persisted_plate_seq.get(clean_k, 0))
    _sync_persisted_inactive_index(clean_k)


def _evict_persisted_and_pending_plate(clean_k: str, expected_clean_p: str = "") -> None:
    """Strip displaced plate writes from pending queue and persisted write-suppression maps.

    Whenever an explicit pending plate assignment is stripped (via collision eviction,
    displacement, or conversion to a hash-only write), preserves its original-sequence
    SQLite displacement intent so cold SQLite owners cannot survive the eviction.
    """
    pending = _pending_plate_writes.get(clean_k)
    if pending is not None:
        door, pend_plate, hash_val, seq = pending
        if pend_plate is not None:
            pend_cp = _CLEAN_ID_RE.sub("", pend_plate.upper())
            if not expected_clean_p or pend_cp == expected_clean_p:
                if pend_cp and _pending_plate_owner.get(pend_cp) == clean_k:
                    _pending_plate_owner.pop(pend_cp, None)
                if hash_val is not None:
                    _pending_plate_writes[clean_k] = (door, None, hash_val, seq)
                else:
                    _pending_plate_writes.pop(clean_k, None)
                if pend_cp:
                    _queue_plate_clear_op(
                        PlateClearOp("displace_other", clean_k, pend_cp),
                        seq=seq,
                    )
    persisted = _persisted_plate_mappings.get(clean_k)
    if isinstance(persisted, str) and persisted:
        pers_cp = _CLEAN_ID_RE.sub("", persisted.upper())
        if not expected_clean_p or pers_cp == expected_clean_p:
            _persisted_plate_mappings.pop(clean_k, None)
            _persisted_plate_seq.pop(clean_k, None)
            if pers_cp and _persisted_plate_owner.get(pers_cp) == clean_k:
                _persisted_plate_owner.pop(pers_cp, None)
    if expected_clean_p:
        if _persisted_plate_owner.get(expected_clean_p) == clean_k:
            _persisted_plate_owner.pop(expected_clean_p, None)
        if _pending_plate_owner.get(expected_clean_p) == clean_k:
            _pending_plate_owner.pop(expected_clean_p, None)
    _sync_persisted_inactive_index(clean_k)


def _has_conflicting_live_plate_owner(clean_p: str, clean_k: str) -> bool:
    """Return True if *clean_p* is currently owned by a different live (non-historical) vehicle."""
    if not clean_p:
        return False
    owner_k = _live_plate_owner.get(clean_p)
    if owner_k and owner_k != clean_k:
        return True
    indexed = _plate_fleet.get(clean_p)
    if indexed is not None:
        idx_k = _CLEAN_ID_RE.sub("", str(indexed.get("kapino") or "").upper())
        if idx_k and idx_k != clean_k and idx_k not in _known_plate_is_historical:
            return True
    return False


def has_conflicting_live_plate_owner(clean_p: str, clean_k: str) -> bool:
    """Public check: return True if *clean_p* is owned by a different live vehicle."""
    return _has_conflicting_live_plate_owner(clean_p, clean_k)


def is_vehicle_plate_invalidated(clean_k: str) -> bool:
    """Public check: return True if *clean_k*'s plate ownership was invalidated without a replacement."""
    return bool(clean_k and clean_k in _plate_invalidated_clean_ks)


def has_any_plate_owner(clean_p: str) -> bool:
    """Public check: return True if *clean_p* has any known live, historical, claimed, or displaced owner."""
    if not clean_p:
        return False
    if (
        clean_p in _live_plate_owner
        or clean_p in _plate_fleet
        or clean_p in _plate_last_claimant
        or clean_p in _plate_last_displacement
    ):
        return True
    owners = _historical_plate_owners.get(clean_p)
    return bool(owners)


def is_plate_owner_valid_for_lookup(
    clean_p: str,
    clean_k: str,
    *,
    bus: dict[str, Any] | None = None,
) -> bool:
    """Centralized invalidation-aware ownership validator across forward, reverse, and ARAC lookups."""
    if not clean_p or not clean_k:
        return False
    if (
        _has_conflicting_live_plate_owner(clean_p, clean_k)
        or _has_conflicting_historical_plate_owner(clean_p, clean_k)
        or _has_conflicting_plate_claimant(clean_p, clean_k)
    ):
        return False
    active_plate: Any = bus.get("plate") if bus is not None else None
    if not isinstance(active_plate, str) or not active_plate.strip():
        active_plate = get_in_memory_plate_by_kapino(clean_k)
    if isinstance(active_plate, str) and active_plate.strip():
        active_clean_p = _CLEAN_ID_RE.sub("", active_plate.upper())
        if active_clean_p and active_clean_p != clean_p:
            return False
        if active_clean_p == clean_p:
            return True
    # No authoritative RAM plate for clean_k: reject invalidated doors or un-persisted clears
    if clean_k in _plate_invalidated_clean_ks:
        return False
    if _has_outstanding_plate_clear(clean_k, clean_p):
        return False
    return True


def _has_conflicting_historical_plate_owner(clean_p: str, clean_k: str) -> bool:
    """Return True if *clean_p* is currently owned in historical RAM by a different vehicle."""
    if not clean_p:
        return False
    owners = _historical_plate_owners.get(clean_p)
    return bool(owners and any(o != clean_k for o in owners))


def _has_conflicting_plate_claimant(clean_p: str, clean_k: str) -> bool:
    """Return True if another vehicle has authoritatively claimed *clean_p* in this process."""
    if not clean_p:
        return False
    claimant = _plate_last_claimant.get(clean_p)
    return bool(claimant and claimant != clean_k)


def _release_live_plate_owner(old_plate: Any, clean_k: str, new_clean_p: str = "") -> None:
    """Release reverse live ownership for *old_plate* if it still belongs to *clean_k*."""
    if not isinstance(old_plate, str) or not old_plate:
        return
    old_clean_p = _CLEAN_ID_RE.sub("", old_plate.upper())
    if old_clean_p and old_clean_p != new_clean_p and _live_plate_owner.get(old_clean_p) == clean_k:
        _live_plate_owner.pop(old_clean_p, None)


def _claim_live_plate_ownership(
    clean_p: str,
    live_clean_k: str,
    *,
    fleet_gen: int | None = None,
    now: float | None = None,
) -> None:
    """Assign live plate ownership in O(1), evicting any displaced live, historical, or queued owners."""
    global _plate_mapping_rev  # noqa: PLW0603
    if not clean_p or not live_clean_k:
        return
    fg = _fleet_update_gen if fleet_gen is None else fleet_gen
    now_m = time.monotonic() if now is None else now
    displaced_any = False
    prev_live_owner = _live_plate_owner.get(clean_p)
    if prev_live_owner and prev_live_owner != live_clean_k:
        displaced_any = True
        prev_ts = _known_plate_obs_ts.get(prev_live_owner)
        prev_mono = _known_plate_obs_mono.get(prev_live_owner, now_m)
        _plate_mapping_rev += 1
        _record_vehicle_plate_floor(
            prev_live_owner,
            plate_rev=_plate_mapping_rev,
            fleet_gen=fg,
            obs_ts=prev_ts,
            obs_mono=prev_mono,
        )
        _clear_vehicle_plate_in_ram(prev_live_owner, clean_p)
        _evict_persisted_and_pending_plate(prev_live_owner, clean_p)
        _queue_plate_clear_op(PlateClearOp("targeted", prev_live_owner, clean_p))
        if get_in_memory_plate_by_kapino(prev_live_owner) is None:
            _queue_plate_clear_op(PlateClearOp("door", prev_live_owner))
    hist_owners = _historical_plate_owners.pop(clean_p, None)
    if hist_owners:
        for hist_k in hist_owners:
            if hist_k == live_clean_k:
                continue
            displaced_any = True
            _clear_vehicle_plate_in_ram(hist_k, clean_p)
            _evict_persisted_and_pending_plate(hist_k, clean_p)
            _queue_plate_clear_op(PlateClearOp("targeted", hist_k, clean_p))
            if get_in_memory_plate_by_kapino(hist_k) is None:
                _queue_plate_clear_op(PlateClearOp("door", hist_k))
    pers_owner = _persisted_plate_owner.get(clean_p)
    if pers_owner and pers_owner != live_clean_k:
        displaced_any = True
        _evict_persisted_and_pending_plate(pers_owner, clean_p)
        _queue_plate_clear_op(PlateClearOp("targeted", pers_owner, clean_p))
    pend_owner = _pending_plate_owner.get(clean_p)
    if pend_owner and pend_owner != live_clean_k:
        displaced_any = True
        pend_had_live = pend_owner not in _known_plate_is_historical
        prev_pend_ts = _known_plate_obs_ts.get(pend_owner)
        prev_pend_mono = _known_plate_obs_mono.get(pend_owner, now_m)
        _evict_persisted_and_pending_plate(pend_owner, clean_p)
        _queue_plate_clear_op(PlateClearOp("targeted", pend_owner, clean_p))
        if get_in_memory_plate_by_kapino(pend_owner) is None:
            _queue_plate_clear_op(PlateClearOp("door", pend_owner))
            if pend_had_live and prev_pend_ts is not None:
                _plate_mapping_rev += 1
                _record_vehicle_plate_floor(
                    pend_owner,
                    plate_rev=_plate_mapping_rev,
                    fleet_gen=fg,
                    obs_ts=prev_pend_ts,
                    obs_mono=prev_pend_mono,
                )
    if displaced_any:
        _queue_plate_clear_op(PlateClearOp("wildcard", "", clean_p))
    _live_plate_owner[clean_p] = live_clean_k
    _record_plate_claimant(clean_p, live_clean_k)


def _commit_live_plate_observation(
    clean_k: str,
    norm_p: str,
    *,
    obs_ts: Any,
    fleet_gen: int,
    now: float,
    prev_bus_plate: Any = None,
) -> None:
    """Centralized live plate commitment maintaining ownership, timestamps, revisions, and capacity."""
    global _plate_mapping_rev  # noqa: PLW0603
    from app.services.iett_parser import is_utf8_encodable  # noqa: PLC0415

    clean_p = _CLEAN_ID_RE.sub("", norm_p.upper())
    if not clean_k or not clean_p:
        return

    _evict_known_plate_mappings_if_full(clean_k)

    prev_known = _known_plate_mappings.get(clean_k)
    prev_known_clean = (
        _CLEAN_ID_RE.sub("", prev_known.upper()) if isinstance(prev_known, str) else ""
    )
    was_historical = clean_k in _known_plate_is_historical
    plate_elapsed = _get_plate_elapsed_seconds(clean_k, now)
    prev_ts = _known_plate_obs_ts.get(clean_k)
    prev_mono = _known_plate_obs_mono.get(clean_k, now)

    obs_ts_clean = (
        obs_ts.strip()
        if isinstance(obs_ts, str)
        and obs_ts.strip()
        and is_utf8_encodable(obs_ts)
        and _parse_observation_ts(obs_ts) is not None
        else None
    )

    _discard_historical_plate_owner(clean_k, prev_known)
    _release_live_plate_owner(prev_known, clean_k, clean_p)
    _release_live_plate_owner(prev_bus_plate, clean_k, clean_p)
    _claim_live_plate_ownership(clean_p, clean_k, fleet_gen=fleet_gen, now=now)
    _plate_invalidated_clean_ks.pop(clean_k, None)
    _known_plate_mappings[clean_k] = norm_p
    _sync_known_inactive_index(clean_k)

    ts_advanced = False
    if obs_ts_clean is not None:
        if prev_ts is None or not _is_strictly_older_observation(
            obs_ts_clean, prev_ts, elapsed_seconds=plate_elapsed
        ):
            if prev_ts != obs_ts_clean:
                ts_advanced = True
                _known_plate_obs_ts[clean_k] = obs_ts_clean
                _known_plate_obs_mono[clean_k] = now
            elif prev_known != norm_p or was_historical:
                _known_plate_obs_ts[clean_k] = obs_ts_clean
                if clean_k not in _known_plate_obs_mono:
                    _known_plate_obs_mono[clean_k] = now
    elif prev_known != norm_p:
        _known_plate_obs_ts.pop(clean_k, None)
        _known_plate_obs_mono.pop(clean_k, None)

    if prev_known != norm_p or was_historical or ts_advanced or clean_k not in _known_plate_rev:
        _plate_mapping_rev += 1
        _known_plate_rev[clean_k] = _plate_mapping_rev
    _known_plate_mappings_gen[clean_k] = fleet_gen

    cur_rev = _known_plate_rev.get(clean_k, _plate_mapping_rev)
    _record_vehicle_plate_floor(
        clean_k,
        plate_rev=cur_rev,
        fleet_gen=fleet_gen,
        obs_ts=_known_plate_obs_ts.get(clean_k),
        obs_mono=_known_plate_obs_mono.get(clean_k, now),
    )
    if prev_known_clean and prev_known_clean != clean_p:
        # Preserve displacement history on the released plate so delayed observations
        # from before the transition cannot resurrect ownership after release.
        _record_plate_displacement(
            prev_known_clean,
            plate_rev=cur_rev,
            fleet_gen=fleet_gen,
            obs_ts=obs_ts_clean or prev_ts,
            obs_mono=now if obs_ts_clean is not None else prev_mono,
            owner_clean_k=clean_k,
        )
    _record_plate_claimant(clean_p, clean_k, plate_rev=cur_rev)
    _record_plate_displacement(
        clean_p,
        plate_rev=cur_rev,
        fleet_gen=fleet_gen,
        obs_ts=_known_plate_obs_ts.get(clean_k),
        obs_mono=_known_plate_obs_mono.get(clean_k, now),
        owner_clean_k=clean_k,
    )


def resolve_valid_plate_for_response(
    kapino: str | None,
    cached_plate: str | None = None,
    memo_plate: str | None = None,
    *,
    memo_hist_rev: int | None = None,
    memo_plate_rev: int | None = None,
) -> str | None:
    """Validate and resolve the current plate for *kapino*, stripping displaced/invalidated aliases."""
    from app.services.iett_parser import is_utf8_encodable  # noqa: PLC0415

    if not isinstance(kapino, str) or not kapino.strip():
        return None
    clean_k = _CLEAN_ID_RE.sub("", kapino.upper())
    if not clean_k:
        return None

    live_pl = get_in_memory_plate_by_kapino(kapino)
    if live_pl and is_utf8_encodable(live_pl):
        return live_pl

    # Never resurrect any cached or memoized plate for a vehicle whose ownership was invalidated
    if clean_k in _plate_invalidated_clean_ks:
        return None

    memo_valid = memo_plate
    if memo_valid is not None:
        if memo_hist_rev is not None and _historical_plate_rev.get(clean_k, 0) > memo_hist_rev:
            memo_valid = None
        elif memo_plate_rev is not None and (
            _known_plate_rev.get(clean_k, 0) > memo_plate_rev
            or _vehicle_plate_floor.get(clean_k, (0, 0, None, 0.0))[0] > memo_plate_rev
        ):
            memo_valid = None

    for cand in (cached_plate, memo_valid):
        if isinstance(cand, str) and cand.strip() and is_utf8_encodable(cand):
            clean_p = _CLEAN_ID_RE.sub("", cand.upper())
            if clean_p and is_plate_owner_valid_for_lookup(clean_p, clean_k):
                return cand
    return None


def _get_position_elapsed_seconds(k: str, now: float) -> float | None:
    obs_mono = _kapino_obs_mono.get(k)
    upd_mono = _kapino_updated_at.get(k)
    if obs_mono is not None and upd_mono is not None:
        ref = min(obs_mono, upd_mono)
    elif obs_mono is not None:
        ref = obs_mono
    elif upd_mono is not None:
        ref = upd_mono
    else:
        return None
    return max(0.0, now - ref)


def _get_plate_elapsed_seconds(clean_k: str, now: float) -> float | None:
    obs_mono = _known_plate_obs_mono.get(clean_k)
    if obs_mono is not None:
        return max(0.0, now - obs_mono)
    bus = _clean_fleet.get(clean_k)
    if bus is not None:
        k = str(bus.get("kapino") or "")
        if k:
            return _get_position_elapsed_seconds(k, now)
    return None


def get_fleet_snapshot() -> list[dict[str, Any]]:
    """Return current fleet as a list of dicts (thread-safe read)."""
    return list(_fleet.values())


def _sqlite_fallback_alias_valid(clean_q: str, canonical_clean: str, bus: dict[str, Any]) -> bool:
    """Reject stale or invalidated SQLite plate aliases while preserving direct door matching."""
    if clean_q == canonical_clean:
        return True
    return is_plate_owner_valid_for_lookup(clean_q, canonical_clean, bus=bus)


def find_bus_in_fleet(
    query: str,
    snapshot: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Find bus in active fleet by door number or plate in O(1) time.

    Returns (bus_dict, canonical_kapino) or (None, None).
    """
    clean_q = re.sub(r"[^A-Z0-9]", "", query.upper())
    if not clean_q:
        return None, None

    # If caller provided an explicit snapshot (e.g. test mocks), scan it
    if snapshot is not None:
        for b in snapshot:
            k = str(b.get("kapino") or "")
            pl = str(b.get("plate") or "")
            if re.sub(r"[^A-Z0-9]", "", k.upper()) == clean_q or (
                pl and re.sub(r"[^A-Z0-9]", "", pl.upper()) == clean_q
            ):
                return b, b.get("kapino")

        # Check persistent cache for alternate plate or door code mapping
        try:
            from app.services import vehicle_cache

            veh = vehicle_cache.get_vehicle(clean_q)
            if veh:
                canonical_clean = veh.get("clean_kapino")
                if canonical_clean:
                    for b in snapshot:
                        k = str(b.get("kapino") or "")
                        if re.sub(r"[^A-Z0-9]", "", k.upper()) == canonical_clean:
                            if _sqlite_fallback_alias_valid(clean_q, canonical_clean, b):
                                return b, b.get("kapino")
        except Exception:
            pass

        return None, None

    # O(1) fast path: check clean kapino and plate stores
    bus = _clean_fleet.get(clean_q) or _plate_fleet.get(clean_q)
    if bus:
        return bus, bus.get("kapino")

    # Check persistent cache for alternate plate or door code mapping
    try:
        from app.services import vehicle_cache

        veh = vehicle_cache.get_vehicle(clean_q)
        if veh:
            canonical_clean = veh.get("clean_kapino")
            if canonical_clean:
                bus = _clean_fleet.get(canonical_clean)
                if bus and _sqlite_fallback_alias_valid(clean_q, canonical_clean, bus):
                    return bus, bus.get("kapino")
    except Exception:
        pass

    return None, None


async def find_bus_in_fleet_async(
    query: str, snapshot: list[dict[str, Any]] | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """Non-blocking variant of find_bus_in_fleet that offloads SQLite cache misses via asyncio.to_thread."""
    clean_q = re.sub(r"[^A-Z0-9]", "", query.upper())
    if not clean_q:
        return None, None

    if snapshot is not None:
        for b in snapshot:
            k = str(b.get("kapino") or "")
            pl = str(b.get("plate") or "")
            if re.sub(r"[^A-Z0-9]", "", k.upper()) == clean_q or (
                pl and re.sub(r"[^A-Z0-9]", "", pl.upper()) == clean_q
            ):
                return b, b.get("kapino")
        try:
            from app.services import vehicle_cache

            hist_rev_before = _historical_mapping_rev
            plate_rev_before = _plate_mapping_rev
            veh = await run_tracked_vehicle_read(vehicle_cache.get_vehicle, clean_q)
            if veh:
                canonical_clean = veh.get("clean_kapino")
                if canonical_clean:
                    for b in snapshot:
                        k = str(b.get("kapino") or "")
                        if re.sub(r"[^A-Z0-9]", "", k.upper()) == canonical_clean:
                            if clean_q == canonical_clean:
                                return b, b.get("kapino")
                            ram_pl = get_in_memory_plate_by_kapino(canonical_clean)
                            ram_clean_p = _CLEAN_ID_RE.sub("", ram_pl.upper()) if ram_pl else ""
                            if ram_clean_p != clean_q and (
                                _historical_plate_rev.get(canonical_clean, 0) > hist_rev_before
                                or _vehicle_plate_floor.get(canonical_clean, (0, 0, None, 0.0))[0]
                                > plate_rev_before
                            ):
                                continue
                            if _sqlite_fallback_alias_valid(clean_q, canonical_clean, b):
                                return b, b.get("kapino")
        except Exception:
            pass
        return None, None

    bus = _clean_fleet.get(clean_q) or _plate_fleet.get(clean_q)
    if bus:
        return bus, bus.get("kapino")

    try:
        from app.services import vehicle_cache

        hist_rev_before = _historical_mapping_rev
        plate_rev_before = _plate_mapping_rev
        veh = await run_tracked_vehicle_read(vehicle_cache.get_vehicle, clean_q)
        if veh:
            canonical_clean = veh.get("clean_kapino")
            if canonical_clean:
                bus = _clean_fleet.get(canonical_clean)
                if bus:
                    if clean_q == canonical_clean:
                        return bus, bus.get("kapino")
                    ram_pl = get_in_memory_plate_by_kapino(canonical_clean)
                    ram_clean_p = _CLEAN_ID_RE.sub("", ram_pl.upper()) if ram_pl else ""
                    if ram_clean_p == clean_q or (
                        _historical_plate_rev.get(canonical_clean, 0) <= hist_rev_before
                        and _vehicle_plate_floor.get(canonical_clean, (0, 0, None, 0.0))[0]
                        <= plate_rev_before
                    ):
                        if _sqlite_fallback_alias_valid(clean_q, canonical_clean, bus):
                            return bus, bus.get("kapino")
    except Exception:
        pass

    return None, None


def get_trail(kapino: str) -> list[dict[str, Any]]:
    return list(_trail.get(kapino, deque()))


def get_fleet_updated_at() -> datetime | None:
    return _fleet_updated_at


def _route_code_matches(bus_route_code: Any, requested_route: str) -> bool:
    """Return True if bus_route_code matches requested_route (exact or supported variant suffix)."""
    rc = str(bus_route_code or "").upper().strip()
    upper = requested_route.upper().strip()
    if not rc or not upper:
        return False
    return rc == upper or rc.startswith(upper + "_") or rc.startswith(upper + " ")


def get_buses_by_route(hat_kodu: str) -> list[dict[str, Any]]:
    """Return all fleet buses whose route_code matches hat_kodu (case-insensitive, prefix-tolerant)."""
    return [b for b in get_fleet_snapshot() if _route_code_matches(b.get("route_code"), hat_kodu)]


def get_buses_near_stop(dcode: str) -> list[dict[str, Any]]:
    """Return all fleet buses currently with nearest_stop == dcode."""
    return [b for b in get_fleet_snapshot() if b.get("nearest_stop") == dcode]


async def ensure_fleet_fresh(max_age_seconds: int = 30) -> asyncio.Task[None] | None:
    """Trigger a background fleet refresh if data is absent or older than max_age_seconds.

    Returns the shared task immediately, or None when already fresh.
    Request handlers can keep serving the current (possibly stale) snapshot.
    Concurrent calls are deduplicated: at most one refresh task runs at a time.
    """
    global _fleet_refresh_task  # noqa: PLW0603

    if _fleet_updated_at_mono is not None:
        age = time.monotonic() - _fleet_updated_at_mono
        if age < max_age_seconds:
            return  # fresh enough

    # Debounce: don't start a second refresh while one is already in flight
    if _fleet_refresh_task is not None and not _fleet_refresh_task.done():
        return _fleet_refresh_task

    from app.services.fleet_poller import refresh_fleet_once  # noqa: PLC0415

    _fleet_refresh_task = asyncio.create_task(refresh_fleet_once())
    return _fleet_refresh_task


async def cancel_fleet_refresh_task() -> None:
    """Cancel and await the in-flight refresh task, if one exists."""
    global _fleet_refresh_task  # noqa: PLW0603

    task = _fleet_refresh_task
    if task is None:
        return
    if task.done():
        _fleet_refresh_task = None
        return

    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    finally:
        _fleet_refresh_task = None


def get_plate_by_kapino(kapino: str) -> str | None:
    """Look up the plate for a given kapino from in-memory fleet store or persistent cache."""
    if not kapino:
        return None
    ram_p = get_in_memory_plate_by_kapino(kapino)
    if ram_p:
        return ram_p

    clean_k = re.sub(r"[^A-Z0-9]", "", kapino.upper())
    if clean_k:
        if clean_k in _plate_invalidated_clean_ks:
            return None
        from app.services import vehicle_cache  # noqa: PLC0415

        veh = vehicle_cache.get_vehicle(clean_k)
        if veh and veh.get("plate"):
            veh_plate = str(veh["plate"])
            clean_p = _CLEAN_ID_RE.sub("", veh_plate.upper())
            if clean_p and is_plate_owner_valid_for_lookup(clean_p, clean_k):
                return veh_plate

    return None


async def get_plate_by_kapino_async(kapino: str) -> str | None:
    """Non-blocking variant of get_plate_by_kapino that offloads SQLite cache misses via asyncio.to_thread."""
    if not kapino:
        return None
    ram_p = get_in_memory_plate_by_kapino(kapino)
    if ram_p:
        return ram_p

    clean_k = re.sub(r"[^A-Z0-9]", "", kapino.upper())
    if clean_k:
        if clean_k in _plate_invalidated_clean_ks:
            return None
        from app.services import vehicle_cache  # noqa: PLC0415

        hist_rev_before = _historical_mapping_rev
        plate_rev_before = _plate_mapping_rev
        veh = await run_tracked_vehicle_read(vehicle_cache.get_vehicle, clean_k)
        ram_after = get_in_memory_plate_by_kapino(kapino)
        if ram_after:
            return ram_after
        if (
            _historical_plate_rev.get(clean_k, 0) > hist_rev_before
            or _known_plate_rev.get(clean_k, 0) > plate_rev_before
            or _vehicle_plate_floor.get(clean_k, (0, 0, None, 0.0))[0] > plate_rev_before
            or clean_k in _plate_invalidated_clean_ks
        ):
            return None
        if veh and veh.get("plate"):
            veh_plate = str(veh["plate"])
            clean_p = _CLEAN_ID_RE.sub("", veh_plate.upper())
            if clean_p and is_plate_owner_valid_for_lookup(clean_p, clean_k):
                return veh_plate

    return None


def get_in_memory_plate_by_kapino(kapino: str) -> str | None:
    """Fast synchronous lookup of the currently accepted plate in RAM only (zero SQLite I/O)."""
    if not kapino:
        return None
    clean_k = _CLEAN_ID_RE.sub("", kapino.upper())
    if not clean_k:
        return None
    p = _fleet.get(kapino, {}).get("plate")
    if not p:
        bus = _clean_fleet.get(clean_k)
        p = bus.get("plate") if bus is not None else None
    if not p:
        p = _known_plate_mappings.get(clean_k)
    if not isinstance(p, str) or not p:
        return None
    clean_p = _CLEAN_ID_RE.sub("", p.upper())
    if clean_p and _has_conflicting_live_plate_owner(clean_p, clean_k):
        return None
    return p


def get_in_memory_kapino_by_plate(plate: str) -> str | None:
    """Fast synchronous lookup of the currently accepted live owner door in RAM only (zero SQLite I/O)."""
    if not plate:
        return None
    clean_p = _CLEAN_ID_RE.sub("", plate.upper())
    if not clean_p:
        return None
    bus = _plate_fleet.get(clean_p)
    if bus is not None:
        kap = bus.get("kapino")
        if isinstance(kap, str) and kap.strip():
            clean_k = _CLEAN_ID_RE.sub("", kap.upper())
            if clean_k and is_plate_owner_valid_for_lookup(clean_p, clean_k):
                return kap.strip()
    live_ck = _live_plate_owner.get(clean_p)
    if live_ck and is_plate_owner_valid_for_lookup(clean_p, live_ck):
        b = _clean_fleet.get(live_ck)
        if b is not None and isinstance(b.get("kapino"), str) and b["kapino"].strip():
            return b["kapino"].strip()
        pend = _pending_plate_writes.get(live_ck)
        if pend is not None and pend[0].strip():
            return pend[0].strip()
    return None


async def get_plates_by_kapinos_async(kapinos: list[str]) -> dict[str, str | None]:
    """Resolve plates for multiple kapinos, batching SQLite cache misses into a single worker query.

    Rechecks live and ARAC/historical RAM after the worker completes so newer snapshots or
    ARAC plate replacements committed during SQLite I/O always supersede older persisted rows.
    """
    result: dict[str, str | None] = {}
    ram_hit_keys: list[tuple[str, str]] = []
    missing_clean_to_keys: dict[str, list[str]] = {}

    for k in dict.fromkeys(kapinos):
        if not k:
            continue
        live_p = get_in_memory_plate_by_kapino(k)
        if live_p:
            result[k] = live_p
            ram_hit_keys.append((k, live_p))
            continue
        clean_k = re.sub(r"[^A-Z0-9]", "", k.upper())
        if not clean_k:
            result[k] = None
            continue
        result[k] = None
        missing_clean_to_keys.setdefault(clean_k, []).append(k)

    if missing_clean_to_keys:
        from app.services import vehicle_cache  # noqa: PLC0415

        hist_rev_before = _historical_mapping_rev
        plate_rev_before = _plate_mapping_rev
        try:
            rows = await run_tracked_vehicle_read(
                vehicle_cache.get_vehicles_by_clean_kapinos,
                list(missing_clean_to_keys.keys()),
            )
            # Revalidate initially RAM-hit keys in case ARAC or live updates landed during SQLite I/O
            for orig_k, initial_p in ram_hit_keys:
                result[orig_k] = resolve_valid_plate_for_response(orig_k, initial_p)
            for clean_k, orig_keys in missing_clean_to_keys.items():
                # Recheck authoritative RAM first (live OR ARAC historical replacement)
                ram_after = get_in_memory_plate_by_kapino(orig_keys[0])
                if ram_after:
                    for orig_k in orig_keys:
                        result[orig_k] = ram_after
                    continue
                if (
                    _historical_plate_rev.get(clean_k, 0) > hist_rev_before
                    or _known_plate_rev.get(clean_k, 0) > plate_rev_before
                    or _vehicle_plate_floor.get(clean_k, (0, 0, None, 0.0))[0] > plate_rev_before
                    or clean_k in _plate_invalidated_clean_ks
                ):
                    continue
                veh = rows.get(clean_k)
                hist_plate = veh.get("plate") if veh else None
                if isinstance(hist_plate, str) and hist_plate:
                    hist_clean_p = _CLEAN_ID_RE.sub("", hist_plate.upper())
                    if not hist_clean_p or not is_plate_owner_valid_for_lookup(
                        hist_clean_p, clean_k
                    ):
                        hist_plate = None
                if hist_plate:
                    for orig_k in orig_keys:
                        result[orig_k] = hist_plate
        except Exception as exc:
            logger.debug("Batch SQLite plate lookup failed: %s", exc)
            for orig_k, initial_p in ram_hit_keys:
                result[orig_k] = resolve_valid_plate_for_response(orig_k, initial_p)

    return result


_MAX_KNOWN_PLATE_MAPPINGS = 20_000


def _build_vehicle_upsert_payload(
    batch: list[tuple[str, tuple[str, str | None, str | None, int]]],
) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for _, (door, plate, hash_val, _) in batch:
        item: dict[str, Any] = {"door_number": door}
        if plate is not None:
            item["plate"] = plate
        if hash_val is not None:
            item["hash_value"] = hash_val
        payload.append(item)
    return payload


def _reconcile_plate_mapping_capacity(
    protected_clean_k: str | None = None,
    *,
    reserve_slot: bool = False,
) -> None:
    """Reconcile RAM plate mapping tables to bounded capacity while exempting active fleet owners.

    Uses O(1) inactive eviction pools to avoid rescanning protected active fleet entries under
    mixed active + ARAC workloads, with a defensive fallback scan only if pools under-supply.
    """
    active_floor = max(_MAX_KNOWN_PLATE_MAPPINGS, len(_clean_fleet))
    limit = (
        active_floor - 1
        if (reserve_slot and len(_clean_fleet) < _MAX_KNOWN_PLATE_MAPPINGS)
        else active_floor
    )
    if len(_known_plate_mappings) <= limit:
        return
    overflow = len(_known_plate_mappings) - limit
    target_drop = (
        max(overflow, max(1, _MAX_KNOWN_PLATE_MAPPINGS // 10)) if reserve_slot else overflow
    )

    to_evict: list[str] = []
    for pool in (_inactive_known_hist_ks, _inactive_known_live_ks):
        while pool and len(to_evict) < target_drop:
            cand_k = next(iter(pool))
            if cand_k == protected_clean_k:
                if len(pool) == 1:
                    break
                pool.pop(cand_k, None)
                pool[cand_k] = None
                continue
            pool.pop(cand_k, None)
            if cand_k in _known_plate_mappings and cand_k not in _clean_fleet:
                to_evict.append(cand_k)

    # Defensive fallback only when external/test direct dict mutations bypassed inactive pools
    if len(to_evict) < overflow:
        needed = target_drop - len(to_evict)
        evict_set = set(to_evict)
        hist_inactive: list[str] = []
        other_inactive: list[str] = []
        for k in _known_plate_mappings:
            if k == protected_clean_k or k in _clean_fleet or k in evict_set:
                continue
            if k in _known_plate_is_historical:
                hist_inactive.append(k)
                if len(hist_inactive) >= needed:
                    break
            elif len(hist_inactive) + len(other_inactive) < needed:
                other_inactive.append(k)
        to_evict.extend((hist_inactive + other_inactive)[:needed])

    for old_k in to_evict:
        evicted_pl = _known_plate_mappings.pop(old_k, None)
        _discard_historical_plate_owner(old_k, evicted_pl)
        _release_live_plate_owner(evicted_pl, old_k)
        _known_plate_mappings_gen.pop(old_k, None)
        _known_plate_obs_ts.pop(old_k, None)
        _known_plate_obs_mono.pop(old_k, None)
        _known_plate_rev.pop(old_k, None)
        _sync_known_inactive_index(old_k)
        if old_k not in _pending_plate_writes:
            _evict_persisted_plate_entry(old_k)


def _evict_known_plate_mappings_if_full(clean_k: str) -> None:
    """Keep RAM plate mapping tables bounded before inserting *clean_k*."""
    if clean_k in _known_plate_mappings:
        return
    _reconcile_plate_mapping_capacity(protected_clean_k=clean_k, reserve_slot=True)


def _reconcile_persisted_plate_capacity(
    protected_clean_k: str | None = None,
    *,
    reserve_slot: bool = False,
) -> None:
    """Reconcile persisted write-suppression maps via O(1) inactive pool, exempting active/pending."""
    protected_count = len(_clean_fleet) + len(_pending_plate_writes)
    active_floor = max(_MAX_KNOWN_PLATE_MAPPINGS, protected_count)
    limit = (
        active_floor - 1
        if (reserve_slot and protected_count < _MAX_KNOWN_PLATE_MAPPINGS)
        else active_floor
    )
    if len(_persisted_plate_mappings) <= limit:
        return
    overflow = len(_persisted_plate_mappings) - limit
    target_drop = (
        max(overflow, max(1, _MAX_KNOWN_PLATE_MAPPINGS // 10)) if reserve_slot else overflow
    )

    evict_candidates: list[str] = []
    while _inactive_persisted_ks and len(evict_candidates) < target_drop:
        cand_k = next(iter(_inactive_persisted_ks))
        if cand_k == protected_clean_k:
            if len(_inactive_persisted_ks) == 1:
                break
            _inactive_persisted_ks.pop(cand_k, None)
            _inactive_persisted_ks[cand_k] = None
            continue
        _inactive_persisted_ks.pop(cand_k, None)
        if (
            cand_k in _persisted_plate_mappings
            and cand_k not in _clean_fleet
            and cand_k not in _pending_plate_writes
        ):
            evict_candidates.append(cand_k)

    if len(evict_candidates) < overflow:
        evict_set = set(evict_candidates)
        for k in _persisted_plate_mappings:
            if (
                k == protected_clean_k
                or k in _clean_fleet
                or k in _pending_plate_writes
                or k in evict_set
            ):
                continue
            evict_candidates.append(k)
            if len(evict_candidates) >= target_drop:
                break

    for old_k in evict_candidates:
        _evict_persisted_plate_entry(old_k)


def _evict_persisted_plate_mappings_if_full(clean_k: str) -> None:
    """Keep persisted write-suppression maps bounded before recording *clean_k*."""
    if clean_k in _persisted_plate_mappings:
        return
    _reconcile_persisted_plate_capacity(protected_clean_k=clean_k, reserve_slot=True)


def _pop_pending_if_seq(ck: str, plate: str | None, seq: int) -> None:
    cur = _pending_plate_writes.get(ck)
    if cur is not None and cur[3] == seq:
        _pending_plate_writes.pop(ck, None)
        if plate is not None:
            cp = _CLEAN_ID_RE.sub("", plate.upper())
            if cp and _pending_plate_owner.get(cp) == ck:
                _pending_plate_owner.pop(cp, None)
        _sync_persisted_inactive_index(ck)


def _pop_pending_clear_if_seq(op: PlateClearOp, seq: int) -> None:
    if _pending_plate_clears.get(op) == seq:
        _pop_clear_op(_pending_plate_clears, op)


def _merge_deferred_plate_clears() -> bool:
    """Fold retained failed displacement/recovery clears back into `_pending_plate_clears`."""
    global _plate_persist_retry_timer  # noqa: PLW0603
    if _plate_persist_retry_timer is not None:
        _plate_persist_retry_timer.cancel()
        _plate_persist_retry_timer = None
    if not _deferred_plate_clears:
        return False
    merged = False
    for op, seq in list(_deferred_plate_clears.items()):
        _pop_clear_op(_deferred_plate_clears, op)
        prev_pending_seq = _pending_plate_clears.get(op, 0)
        if seq > prev_pending_seq:
            _set_clear_op(_pending_plate_clears, op, seq)
        merged = True
    return merged


def _schedule_deferred_plate_clear_retry() -> None:
    """Schedule a bounded exponential-backoff retry for retained failed displacement clears."""
    global _plate_persist_retry_timer  # noqa: PLW0603
    if (
        _plate_persist_closed
        or _plate_persist_shutting_down
        or not _deferred_plate_clears
        or _plate_persist_retry_timer is not None
    ):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    exp = min(max(0, _plate_persist_consecutive_failures - 1), 7)
    delay = min(30.0, _PLATE_CLEAR_RETRY_BASE_DELAY * (2**exp))

    def _fire_retry() -> None:
        global _plate_persist_retry_timer  # noqa: PLW0603
        _plate_persist_retry_timer = None
        if _plate_persist_closed or _plate_persist_shutting_down or not _deferred_plate_clears:
            return
        _merge_deferred_plate_clears()
        _schedule_plate_persist()

    _plate_persist_retry_timer = loop.call_later(delay, _fire_retry)


def _snapshot_pending_plate_batch() -> tuple[
    list[tuple[str, tuple[str, str | None, str | None, int]]],
    list[tuple[PlateClearOp, int]],
]:
    """Snapshot pending writes and typed clears in monotonic sequence order, dropping superseded clears."""
    batch = sorted(_pending_plate_writes.items(), key=lambda kv: kv[1][3])
    clears_batch: list[tuple[PlateClearOp, int]] = []
    for op, clear_seq in sorted(_pending_plate_clears.items(), key=lambda kv: kv[1]):
        superseded = False
        if op.scope in ("displace_other", "wildcard"):
            # Displace-others / wildcard clear is superseded once a newer owner committed this
            # plate (its SQLite displace_params already cleared every other owner in that tx).
            owner_k = _persisted_plate_owner.get(op.plate)
            superseded = bool(owner_k and _persisted_plate_seq.get(owner_k, 0) > clear_seq)
        elif op.scope in ("door", "targeted", "door_not_plate"):
            # Door-scoped clear is superseded once a newer plate write committed for this vehicle.
            superseded = _persisted_plate_seq.get(op.kapino, 0) > clear_seq
        if superseded:
            _pop_pending_clear_if_seq(op, clear_seq)
            _plate_clear_retry_counts.pop(op, None)
            continue
        clears_batch.append((op, clear_seq))
    return batch, clears_batch


def _apply_plate_transaction_success(
    batch: list[tuple[str, tuple[str, str | None, str | None, int]]],
    clears_batch: list[tuple[PlateClearOp, int]],
) -> None:
    """Centralized persistence acknowledgement applying clears before upserts in transaction order."""
    global _plate_persist_consecutive_failures  # noqa: PLW0603
    _plate_persist_consecutive_failures = 0
    for op, clear_seq in clears_batch:
        _reconcile_completed_plate_clear(op, clear_seq)
        _pop_pending_clear_if_seq(op, clear_seq)
        _plate_clear_retry_counts.pop(op, None)
    for ck, (_, plate, _, write_seq) in batch:
        if plate is not None:
            _record_persisted_plate_owner(ck, plate, write_seq)
        _pop_pending_if_seq(ck, plate, write_seq)
    _reconcile_persisted_plate_capacity()


def _record_failed_plate_batch(
    batch: list[tuple[str, tuple[str, str | None, str | None, int]]],
    clears_batch: list[tuple[PlateClearOp, int]],
    exc: Exception,
    *,
    schedule_backoff: bool,
) -> None:
    """Handle SQLite persistence failure with bounded warnings and durable clear/recovery retention."""
    global _plate_persist_consecutive_failures  # noqa: PLW0603
    _plate_persist_consecutive_failures += 1
    displacement_count = sum(
        1 for op, _ in clears_batch if op.scope in ("door", "targeted", "wildcard")
    )
    recovery_count = len(clears_batch) - displacement_count
    if _plate_persist_consecutive_failures <= 3 or _plate_persist_consecutive_failures % 10 == 0:
        logger.warning(
            "SQLite plate persistence failed (consecutive=%d, writes=%d, "
            "displacement_clears=%d, recovery_clears=%d): %s",
            _plate_persist_consecutive_failures,
            len(batch),
            displacement_count,
            recovery_count,
            exc,
        )
    # Retain failed displacement and assignment-recovery clears in _deferred_plate_clears
    # for bounded backoff retry and atomic execution on the next observation or shutdown.
    retained_any = False

    def _retain_clear(op: PlateClearOp, seq: int) -> None:
        nonlocal retained_any
        attempts = _plate_clear_retry_counts.get(op, 0) + 1
        if attempts <= _MAX_PLATE_CLEAR_RETRIES:
            if op not in _plate_clear_retry_counts:
                _trim_bounded_dict(_plate_clear_retry_counts, _MAX_KNOWN_PLATE_MAPPINGS * 2)
            _plate_clear_retry_counts[op] = attempts
            _set_clear_op(_deferred_plate_clears, op, seq)
            retained_any = True
        else:
            _plate_clear_retry_counts.pop(op, None)
            logger.warning(
                "Dropping SQLite plate clear %r after %d consecutive failures",
                op,
                attempts,
            )

    for op, seq in clears_batch:
        _pop_pending_clear_if_seq(op, seq)
        _retain_clear(op, seq)

    # Drop failed write sequences so _persisted_plate_mappings remains un-updated and
    # subsequent observations retry naturally, while retaining BOTH:
    # - `displace_other(ck, clean_p)` to clear cold owners of `clean_p`, AND
    # - `door_not_plate(ck, clean_p)` to clear any obsolete prior plate on `ck` itself
    #   even if shutdown completes without another observation (preserving hashes & newer writes).
    for ck, (_, plate, _, seq) in batch:
        _pop_pending_if_seq(ck, plate, seq)
        if plate is not None:
            clean_p = _CLEAN_ID_RE.sub("", plate.upper())
            if clean_p:
                if _deferred_plate_clears.get(PlateClearOp("wildcard", "", clean_p), 0) < seq:
                    _retain_clear(PlateClearOp("displace_other", ck, clean_p), seq)
                if _deferred_plate_clears.get(PlateClearOp("door", ck, ""), 0) < seq:
                    _retain_clear(PlateClearOp("door_not_plate", ck, clean_p), seq)

    if (
        retained_any
        and schedule_backoff
        and not _plate_persist_closed
        and not _plate_persist_shutting_down
    ):
        _schedule_deferred_plate_clear_retry()


def _schedule_plate_persist() -> None:
    global _plate_persist_task  # noqa: PLW0603
    if _plate_persist_closed or (not _pending_plate_writes and not _pending_plate_clears):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _flush_pending_plate_writes_sync()
        return

    if _plate_persist_task is None or _plate_persist_task.done():
        _plate_persist_task = loop.create_task(_drain_plate_writes())


def _flush_pending_plate_writes_sync() -> None:
    """Synchronously flush queued vehicle/plate writes and clears in FIFO observation order."""
    from app.services import vehicle_cache  # noqa: PLC0415

    if _plate_persist_closed or (not _pending_plate_writes and not _pending_plate_clears):
        return
    batch, clears_batch = _snapshot_pending_plate_batch()
    if not batch and not clears_batch:
        return
    payload = _build_vehicle_upsert_payload(batch)
    plate_clears = [op for op, _ in clears_batch]
    try:
        if plate_clears:
            vehicle_cache.upsert_vehicles_batch(payload, plate_clears=plate_clears)
        else:
            vehicle_cache.upsert_vehicles_batch(payload)
    except Exception as exc:
        _record_failed_plate_batch(batch, clears_batch, exc, schedule_backoff=False)
        return

    _apply_plate_transaction_success(batch, clears_batch)


async def _drain_plate_writes() -> None:
    """Single-flight serialized worker draining accepted vehicle/plate writes and clears in order."""
    global _plate_persist_task, _active_plate_worker_fut  # noqa: PLW0603
    from app.services import vehicle_cache  # noqa: PLC0415

    try:
        while (_pending_plate_writes or _pending_plate_clears) and not _plate_persist_closed:
            epoch = _plate_store_epoch
            # When newer pending writes are already queued behind a failed batch, fold retained
            # deferred clears into this transaction so clears execute atomically BEFORE upserts.
            if _pending_plate_writes and _deferred_plate_clears:
                _merge_deferred_plate_clears()
            batch, clears_batch = _snapshot_pending_plate_batch()
            if not batch and not clears_batch:
                break
            payload = _build_vehicle_upsert_payload(batch)
            plate_clears = [op for op, _ in clears_batch]

            def _run_upsert(
                p: list[dict[str, Any]] = payload,
                c: list[PlateClearOp] = plate_clears,
            ) -> None:
                if c:
                    vehicle_cache.upsert_vehicles_batch(p, plate_clears=c)
                else:
                    vehicle_cache.upsert_vehicles_batch(p)

            worker_fut = asyncio.get_running_loop().run_in_executor(None, _run_upsert)
            _active_plate_worker_fut = worker_fut
            try:
                await asyncio.shield(worker_fut)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if epoch != _plate_store_epoch:
                    return
                _record_failed_plate_batch(batch, clears_batch, exc, schedule_backoff=True)
                continue
            finally:
                if _active_plate_worker_fut is worker_fut and worker_fut.done():
                    _active_plate_worker_fut = None

            if epoch != _plate_store_epoch:
                return
            _apply_plate_transaction_success(batch, clears_batch)
    finally:
        if _plate_persist_task is asyncio.current_task():
            _plate_persist_task = None


def _enqueue_vehicle_persist(entries: list[tuple[str, str | None, str | None]]) -> None:
    """Queue accepted (door_number, plate_or_none, hash_or_none) tuples for ordered SQLite persistence."""
    global _plate_persist_seq  # noqa: PLW0603

    if _plate_persist_closed:
        return

    requeued_deferred = _merge_deferred_plate_clears()
    queued_any = requeued_deferred
    for door_number, norm_p, hash_val in entries:
        clean_k = re.sub(r"[^A-Z0-9]", "", door_number.upper())
        if not clean_k or (norm_p is None and hash_val is None):
            continue
        prev_pending = _pending_plate_writes.get(clean_k)
        # Preserve pending plate or hash when coalescing consecutive writes for the same vehicle
        merged_plate = norm_p if norm_p is not None else (prev_pending[1] if prev_pending else None)
        merged_hash = (
            hash_val if hash_val is not None else (prev_pending[2] if prev_pending else None)
        )
        if (
            merged_hash is None
            and merged_plate is not None
            and prev_pending is None
            and not _should_persist_plate_write(clean_k, merged_plate)
        ):
            continue
        if prev_pending is not None and prev_pending[1] is not None:
            old_cp = _CLEAN_ID_RE.sub("", prev_pending[1].upper())
            new_cp = _CLEAN_ID_RE.sub("", merged_plate.upper()) if merged_plate is not None else ""
            if old_cp and old_cp != new_cp:
                if _pending_plate_owner.get(old_cp) == clean_k:
                    _pending_plate_owner.pop(old_cp, None)
                # Preserve durable SQLite displacement for old_cp at its original sequence order
                # when this vehicle switches to new_cp before old_cp flushed to SQLite.
                _queue_plate_clear_op(
                    PlateClearOp("displace_other", clean_k, old_cp),
                    seq=prev_pending[3],
                )
        if merged_plate is not None:
            clean_p = _CLEAN_ID_RE.sub("", merged_plate.upper())
            if clean_p:
                prev_pend_owner = _pending_plate_owner.get(clean_p)
                if prev_pend_owner and prev_pend_owner != clean_k:
                    _evict_persisted_and_pending_plate(prev_pend_owner, clean_p)
                    _queue_plate_clear_op(PlateClearOp("targeted", prev_pend_owner, clean_p))
                    if get_in_memory_plate_by_kapino(prev_pend_owner) is None:
                        _queue_plate_clear_op(PlateClearOp("door", prev_pend_owner))
                _pending_plate_owner[clean_p] = clean_k
        _plate_persist_seq += 1
        _pending_plate_writes[clean_k] = (
            door_number,
            merged_plate,
            merged_hash,
            _plate_persist_seq,
        )
        _sync_persisted_inactive_index(clean_k)
        queued_any = True

    if queued_any or _pending_plate_clears:
        _schedule_plate_persist()


def _enqueue_plate_persist(pairs: list[tuple[str, str]]) -> None:
    """Queue accepted (door_number, norm_plate) pairs for ordered SQLite persistence."""
    _enqueue_vehicle_persist([(door, plate, None) for door, plate in pairs])


@dataclass(frozen=True, slots=True)
class AracBatchResolution:
    """Shared pre-batch ARAC ownership resolution consumed by persistence, hash lookup, and suggestions."""

    accepted_plate_by_door: dict[str, str]
    ambiguous_plates: frozenset[str]
    self_conflicting_doors: frozenset[str]
    rejected_doors: frozenset[str]


_EMPTY_ARAC_BATCH_RESOLUTION = AracBatchResolution(
    accepted_plate_by_door={},
    ambiguous_plates=frozenset(),
    self_conflicting_doors=frozenset(),
    rejected_doors=frozenset(),
)


def _resolve_arac_batch_candidates(
    items: list[dict[str, Any]],
    *,
    expected_plate_rev: int | None = None,
    expected_hist_rev: int | None = None,
) -> tuple[
    list[tuple[str, str | None, str | None]],
    dict[str, tuple[str, str, str, str | None]],
    AracBatchResolution,
]:
    """Pure pre-batch ARAC resolution evaluated against pre-batch ownership state only.

    Guarantees response-order independence:
    - Reassignments within the same batch (e.g. C-467 -> P and C-466 -> Q) are evaluated
      against pre-batch revisions so earlier rows never invalidate later rows in the same batch.
    - Competing eligible claims for the same normalized plate within one ARAC batch are
      rejected as ambiguous regardless of hash availability or warm historical RAM mappings
      (while preserving authoritative live-owner exclusions and hash persistence).
    Returns `(non_hist_entries, accepted_hist_by_kapino, AracBatchResolution)`.
    """
    from app.services.iett_parser import is_utf8_encodable  # noqa: PLC0415

    # Stage 1: Parse & coalesce per clean_k (if one door claims conflicting plates in one batch, mark ambiguous)
    parsed_by_k: dict[str, tuple[str, str | None, str, str | None, bool]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_door = item.get("doorNumber") or item.get("door_number") or item.get("kapino")
        if not isinstance(raw_door, str) or not raw_door.strip() or not is_utf8_encodable(raw_door):
            continue
        door = raw_door.strip()
        clean_k = re.sub(r"[^A-Z0-9]", "", door.upper())
        if not clean_k:
            continue

        raw_hash = item.get("value") or item.get("hash_value")
        hash_val = (
            str(raw_hash).strip()
            if isinstance(raw_hash, str) and raw_hash.strip() and is_utf8_encodable(raw_hash)
            else None
        )

        raw_plate = item.get("plate") or item.get("numberPlate")
        arac_plate: str | None = None
        arac_clean_p = ""
        if isinstance(raw_plate, str) and raw_plate.strip() and is_utf8_encodable(raw_plate):
            norm_p = normalize_plate(raw_plate) or raw_plate.strip()
            if norm_p and is_utf8_encodable(norm_p):
                cp = _CLEAN_ID_RE.sub("", norm_p.upper())
                if cp:
                    arac_plate = norm_p
                    arac_clean_p = cp

        prev = parsed_by_k.get(clean_k)
        if prev is None:
            parsed_by_k[clean_k] = (door, arac_plate, arac_clean_p, hash_val, False)
        else:
            prev_door, prev_plate, prev_cp, prev_hash, prev_conflict = prev
            merged_hash = hash_val if hash_val is not None else prev_hash
            if prev_conflict:
                parsed_by_k[clean_k] = (prev_door, None, "", merged_hash, True)
            elif prev_cp and arac_clean_p and prev_cp != arac_clean_p:
                parsed_by_k[clean_k] = (prev_door, None, "", merged_hash, True)
            else:
                merged_plate = arac_plate if arac_plate is not None else prev_plate
                merged_cp = arac_clean_p if arac_clean_p else prev_cp
                parsed_by_k[clean_k] = (prev_door, merged_plate, merged_cp, merged_hash, False)

    # Stage 2: Pure pre-batch eligibility check against authoritative RAM state & pre-request revisions
    non_hist_entries: list[tuple[str, str | None, str | None]] = []
    eligible_hist: dict[str, tuple[str, str, str, str | None]] = {}
    plate_claimants: dict[str, set[str]] = {}
    self_conflicting_doors: set[str] = set()
    rejected_doors: set[str] = set()

    for clean_k, (door, arac_plate, arac_clean_p, hash_val, self_conflict) in parsed_by_k.items():
        if self_conflict:
            self_conflicting_doors.add(clean_k)
        # Authoritative live RAM plate takes precedence over ARAC's potentially stale plate,
        # but historical SQLite fallback mappings must never override fresher ARAC plate data.
        live_plate = (
            None
            if clean_k in _known_plate_is_historical
            else (_clean_fleet.get(clean_k, {}).get("plate") or _known_plate_mappings.get(clean_k))
        )
        if isinstance(live_plate, str) and live_plate:
            live_cp = _CLEAN_ID_RE.sub("", live_plate.upper())
            if live_cp and _has_conflicting_live_plate_owner(live_cp, clean_k):
                live_plate = None

        if isinstance(live_plate, str) and live_plate:
            plate_to_write = (
                live_plate if _should_persist_plate_write(clean_k, live_plate) else None
            )
            if plate_to_write is not None or hash_val is not None:
                non_hist_entries.append((door, plate_to_write, hash_val))
            continue

        if self_conflict or arac_plate is None or not arac_clean_p:
            if hash_val is not None:
                non_hist_entries.append((door, None, hash_val))
            continue

        stale_or_conflicting = _has_conflicting_live_plate_owner(arac_clean_p, clean_k)
        if not stale_or_conflicting and expected_plate_rev is not None:
            disp = _plate_last_displacement.get(arac_clean_p)
            c_rev = _plate_claimant_rev.get(arac_clean_p)
            floor = _vehicle_plate_floor.get(clean_k)
            if (
                _known_plate_rev.get(clean_k, 0) > expected_plate_rev
                or (floor is not None and floor[0] > expected_plate_rev)
                or (disp is not None and disp[0] > expected_plate_rev)
                or (c_rev is not None and c_rev[0] > expected_plate_rev)
            ):
                stale_or_conflicting = True
        if not stale_or_conflicting and expected_hist_rev is not None:
            c_rev = _plate_claimant_rev.get(arac_clean_p)
            other_hist = _historical_plate_owners.get(arac_clean_p)
            if (
                _historical_plate_rev.get(clean_k, 0) > expected_hist_rev
                or (c_rev is not None and c_rev[1] > expected_hist_rev)
                or (
                    other_hist is not None
                    and any(
                        ok != clean_k and _historical_plate_rev.get(ok, 0) > expected_hist_rev
                        for ok in other_hist
                    )
                )
            ):
                stale_or_conflicting = True
        if not stale_or_conflicting:
            c_rev = _plate_claimant_rev.get(arac_clean_p)
            if (clean_k in _plate_invalidated_clean_ks and clean_k in _vehicle_plate_floor) or (
                _has_conflicting_plate_claimant(arac_clean_p, clean_k)
                and c_rev is not None
                and c_rev[0] > 0
            ):
                stale_or_conflicting = True

        if stale_or_conflicting:
            rejected_doors.add(clean_k)
            if hash_val is not None:
                non_hist_entries.append((door, None, hash_val))
            continue

        eligible_hist[clean_k] = (door, arac_plate, arac_clean_p, hash_val)
        plate_claimants.setdefault(arac_clean_p, set()).add(clean_k)

    # Stage 3: Reject ambiguous plates claimed by multiple distinct eligible doors in the same batch
    ambiguous_plates = {cp for cp, claimants in plate_claimants.items() if len(claimants) > 1}
    accepted_hist: dict[str, tuple[str, str, str, str | None]] = {}
    accepted_plate_by_door: dict[str, str] = {}
    for clean_k, (door, arac_plate, arac_clean_p, hash_val) in eligible_hist.items():
        if arac_clean_p in ambiguous_plates:
            rejected_doors.add(clean_k)
            if hash_val is not None:
                non_hist_entries.append((door, None, hash_val))
        else:
            accepted_hist[clean_k] = (door, arac_plate, arac_clean_p, hash_val)
            accepted_plate_by_door[clean_k] = arac_clean_p

    resolution = AracBatchResolution(
        accepted_plate_by_door=accepted_plate_by_door,
        ambiguous_plates=frozenset(ambiguous_plates),
        self_conflicting_doors=frozenset(self_conflicting_doors),
        rejected_doors=frozenset(rejected_doors),
    )
    return non_hist_entries, accepted_hist, resolution


def record_arac_vehicles_batch(
    items: list[dict[str, Any]],
    *,
    expected_plate_rev: int | None = None,
    expected_hist_rev: int | None = None,
) -> AracBatchResolution:
    """Coordinate ARAC vehicle/hash persistence with authoritative fleet plate ordering.

    Evaluates external revision guards and intra-batch ambiguity purely against pre-batch
    state BEFORE mutating ownership so response ordering never drops valid reassignments or
    selects an arbitrary owner for ambiguous duplicate plates.
    """
    global _historical_mapping_rev  # noqa: PLW0603

    if not items or _plate_persist_closed:
        return _EMPTY_ARAC_BATCH_RESOLUTION

    entries, accepted_hist, resolution = _resolve_arac_batch_candidates(
        items,
        expected_plate_rev=expected_plate_rev,
        expected_hist_rev=expected_hist_rev,
    )

    if accepted_hist:
        _historical_mapping_rev += 1
        batch_rev = _historical_mapping_rev

        # Phase 2a: Apply all prior-owner evictions first in deterministic order
        for clean_k, (_, _, arac_clean_p, _) in accepted_hist.items():
            displaced_other = False
            other_hist_owners = _historical_plate_owners.pop(arac_clean_p, None)
            if other_hist_owners:
                for other_k in other_hist_owners:
                    if other_k == clean_k:
                        continue
                    displaced_other = True
                    being_reassigned = other_k in accepted_hist
                    _clear_vehicle_plate_in_ram(
                        other_k,
                        arac_clean_p,
                        mark_invalidated=not being_reassigned,
                    )
                    _evict_persisted_and_pending_plate(other_k, arac_clean_p)
                    _queue_plate_clear_op(PlateClearOp("targeted", other_k, arac_clean_p))
                    if not being_reassigned and get_in_memory_plate_by_kapino(other_k) is None:
                        _queue_plate_clear_op(PlateClearOp("door", other_k))
                    _set_historical_plate_rev(other_k, batch_rev)
            pers_owner = _persisted_plate_owner.get(arac_clean_p)
            if pers_owner and pers_owner != clean_k:
                displaced_other = True
                _evict_persisted_and_pending_plate(pers_owner, arac_clean_p)
                _queue_plate_clear_op(PlateClearOp("targeted", pers_owner, arac_clean_p))
                _set_historical_plate_rev(pers_owner, batch_rev)
            pend_owner = _pending_plate_owner.get(arac_clean_p)
            if pend_owner and pend_owner != clean_k:
                displaced_other = True
                being_reassigned = pend_owner in accepted_hist
                _evict_persisted_and_pending_plate(pend_owner, arac_clean_p)
                _queue_plate_clear_op(PlateClearOp("targeted", pend_owner, arac_clean_p))
                if not being_reassigned and get_in_memory_plate_by_kapino(pend_owner) is None:
                    _queue_plate_clear_op(PlateClearOp("door", pend_owner))
                _set_historical_plate_rev(pend_owner, batch_rev)
            if displaced_other:
                _queue_plate_clear_op(PlateClearOp("displace_other", clean_k, arac_clean_p))

        # Phase 2b: Install all accepted assignments cleanly after evictions
        for clean_k, (door, arac_plate, arac_clean_p, hash_val) in accepted_hist.items():
            old_hist = _known_plate_mappings.get(clean_k)
            if old_hist != arac_plate:
                _clear_vehicle_plate_in_ram(clean_k, mark_invalidated=False)
                _evict_known_plate_mappings_if_full(clean_k)
            _set_historical_plate_rev(clean_k, batch_rev)
            _record_plate_claimant(arac_clean_p, clean_k, hist_rev=batch_rev)
            _plate_invalidated_clean_ks.pop(clean_k, None)
            _known_plate_mappings[clean_k] = arac_plate
            _add_historical_plate_owner(clean_k, arac_clean_p)
            _sync_known_inactive_index(clean_k)
            hist_bus = _clean_fleet.get(clean_k)
            if hist_bus is not None:
                hist_bus["plate"] = arac_plate
                _plate_fleet[arac_clean_p] = hist_bus
            entries.append((door, arac_plate, hash_val))

    if entries:
        _enqueue_vehicle_persist(entries)
    elif _pending_plate_clears or _deferred_plate_clears:
        _merge_deferred_plate_clears()
        _schedule_plate_persist()
    return resolution


async def persist_arac_vehicles_batch(
    items: list[dict[str, Any]],
    timeout: float = 5.0,
    *,
    expected_plate_rev: int | None = None,
    expected_hist_rev: int | None = None,
) -> AracBatchResolution:
    """Coordinate ARAC persistence and wait for the serialized writer to flush."""
    resolution = record_arac_vehicles_batch(
        items,
        expected_plate_rev=expected_plate_rev,
        expected_hist_rev=expected_hist_rev,
    )
    await flush_plate_writes(timeout=timeout)
    return resolution


async def flush_plate_writes(timeout: float = 5.0) -> None:
    """Await pending accepted SQLite plate writes and clears up to *timeout* seconds.

    Preserves caller cancellation by re-raising asyncio.CancelledError while keeping
    the shared background persistence worker shielded.
    """
    global _plate_persist_task  # noqa: PLW0603

    deadline = time.monotonic() + max(0.05, timeout)
    while (
        _pending_plate_writes
        or _pending_plate_clears
        or (_plate_persist_task is not None and not _plate_persist_task.done())
    ):
        if _plate_persist_closed:
            break
        if _plate_persist_task is None or _plate_persist_task.done():
            if not _pending_plate_writes and not _pending_plate_clears:
                break
            _plate_persist_task = asyncio.get_running_loop().create_task(_drain_plate_writes())
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning("Timed out waiting for pending SQLite plate writes to flush")
            break
        try:
            await asyncio.wait_for(asyncio.shield(_plate_persist_task), timeout=remaining)
        except asyncio.TimeoutError:
            logger.warning("Timed out waiting for pending SQLite plate writes to flush")
            break


async def shutdown_plate_writes(timeout: float = 5.0) -> None:
    """Stop accepting writes, drain cleanly up to timeout with exclusive retry control for newly
    failed clears, and ensure no SQLite worker remains active before connections close.

    Guarantees no queued batch can reopen SQLite after database connections are closed.
    """
    global _plate_persist_closed, _plate_persist_shutting_down  # noqa: PLW0603
    global _plate_persist_task, _active_plate_worker_fut  # noqa: PLW0603
    global _plate_persist_retry_timer  # noqa: PLW0603

    _plate_persist_shutting_down = True
    try:
        if _plate_persist_retry_timer is not None:
            _plate_persist_retry_timer.cancel()
            _plate_persist_retry_timer = None

        deadline = time.monotonic() + max(0.05, timeout)

        try:
            while not _plate_persist_closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if _deferred_plate_clears:
                    _merge_deferred_plate_clears()
                if (
                    _pending_plate_writes
                    or _pending_plate_clears
                    or (_plate_persist_task is not None and not _plate_persist_task.done())
                    or (
                        _active_plate_worker_fut is not None and not _active_plate_worker_fut.done()
                    )
                ):
                    await flush_plate_writes(timeout=remaining)
                has_pending_work = bool(
                    _pending_plate_writes
                    or _pending_plate_clears
                    or _deferred_plate_clears
                    or (_plate_persist_task is not None and not _plate_persist_task.done())
                    or (
                        _active_plate_worker_fut is not None and not _active_plate_worker_fut.done()
                    )
                )
                if not has_pending_work:
                    break
                if _pending_plate_writes or _pending_plate_clears:
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                exp = min(max(0, _plate_persist_consecutive_failures - 1), 4)
                backoff = min(remaining, min(0.5, _PLATE_CLEAR_RETRY_BASE_DELAY * (2**exp)))
                if backoff > 0:
                    await asyncio.sleep(backoff)
        except asyncio.CancelledError:
            pass

        all_unresolved = list(_pending_plate_clears.keys()) + list(_deferred_plate_clears.keys())
        if all_unresolved:
            unresolved_disp = sum(
                1 for op in all_unresolved if op.scope in ("door", "targeted", "wildcard")
            )
            unresolved_rec = len(all_unresolved) - unresolved_disp
            logger.warning(
                "Shutting down with %d unresolved SQLite plate displacement clear(s) remaining "
                "(displacement=%d, recovery=%d)",
                len(all_unresolved),
                unresolved_disp,
                unresolved_rec,
            )

        _plate_persist_closed = True
        if _plate_persist_retry_timer is not None:
            _plate_persist_retry_timer.cancel()
            _plate_persist_retry_timer = None
        cleared_pending = list(_pending_plate_writes.keys())
        _pending_plate_writes.clear()
        for ck in cleared_pending:
            _sync_persisted_inactive_index(ck)
        _pending_plate_owner.clear()
        _clear_all_plate_clears()

        # Wait for any in-flight executor worker call to finish BEFORE closing SQLite connections
        worker_fut = _active_plate_worker_fut
        if worker_fut is not None and not worker_fut.done():
            try:
                await worker_fut
            except Exception:
                pass

        task = _plate_persist_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        _plate_persist_task = None
        _active_plate_worker_fut = None

        # Await all tracked background vehicle_cache executor reads BEFORE SQLite closes
        pending_reads = list(_active_vehicle_read_futs)
        if pending_reads:
            await asyncio.gather(*pending_reads, return_exceptions=True)
    finally:
        _plate_persist_shutting_down = False


def _can_live_claim_plate_from_owner(
    clean_k: str,
    cand_clean_p: str,
    *,
    candidate_ts: Any,
    expected_gen: int | None,
    expected_plate_rev: int | None,
    now_mono: float,
) -> bool:
    """Return False if another live owner or recent displacement supersedes this live claim."""
    if not cand_clean_p:
        return True
    cur_owner = _live_plate_owner.get(cand_clean_p)
    if cur_owner == clean_k:
        return True

    if cur_owner:
        owner_ts = _known_plate_obs_ts.get(cur_owner)
        owner_elapsed = _get_plate_elapsed_seconds(cur_owner, now_mono)
        if owner_ts is not None and candidate_ts is not None:
            if _is_strictly_older_observation(
                candidate_ts, owner_ts, elapsed_seconds=owner_elapsed
            ):
                return False

        concurrent_owner_update = False
        if expected_plate_rev is not None:
            concurrent_owner_update = _known_plate_rev.get(cur_owner, 0) > expected_plate_rev
        elif expected_gen is not None:
            concurrent_owner_update = _known_plate_mappings_gen.get(cur_owner, 0) > expected_gen

        if concurrent_owner_update:
            cand_parsed = _parse_observation_ts(candidate_ts)
            owner_parsed = _parse_observation_ts(owner_ts)
            if cand_parsed is None or owner_parsed is None:
                return False
            if not _is_strictly_newer_observation(
                candidate_ts, owner_ts, elapsed_seconds=owner_elapsed
            ):
                return False

    # Always enforce bounded per-plate displacement history floor (even when cur_owner
    # lacks a parseable observation timestamp after a timestamp-less transfer).
    disp = _plate_last_displacement.get(cand_clean_p)
    if disp is None:
        return True
    disp_rev, disp_gen, disp_ts, disp_mono, _ = disp
    disp_elapsed = max(0.0, now_mono - disp_mono)
    if disp_ts is not None and candidate_ts is not None:
        if _is_strictly_older_observation(candidate_ts, disp_ts, elapsed_seconds=disp_elapsed):
            return False

    concurrent_disp = False
    if expected_plate_rev is not None:
        concurrent_disp = disp_rev > expected_plate_rev
    elif expected_gen is not None:
        concurrent_disp = disp_gen > expected_gen

    if concurrent_disp:
        cand_parsed = _parse_observation_ts(candidate_ts)
        disp_parsed = _parse_observation_ts(disp_ts)
        if cand_parsed is None or disp_parsed is None:
            return False
        if not _is_strictly_newer_observation(candidate_ts, disp_ts, elapsed_seconds=disp_elapsed):
            return False

    return True


def _resolve_accepted_plate(
    clean_k: str,
    candidate_plate: str | None,
    *,
    candidate_ts: Any,
    expected_gen: int | None = None,
    expected_plate_rev: int | None = None,
    existing_bus: dict[str, Any] | None = None,
    candidate_is_historical: bool = False,
    now: float | None = None,
) -> tuple[str | None, bool]:
    """Unified plate acceptance policy shared across fleet and arrival producers.

    Returns (effective_plate, accept_candidate).
    Enforces cross-vehicle live observation ordering against the current owner of
    *candidate_plate* before accepting reassignment, while ensuring historical SQLite
    fallback plates never overwrite live or conflicting historical owners.
    """
    current_plate_raw = (
        existing_bus.get("plate") if existing_bus is not None else None
    ) or _known_plate_mappings.get(clean_k)
    current_plate = (
        str(current_plate_raw) if isinstance(current_plate_raw, str) and current_plate_raw else None
    )
    if current_plate is not None:
        cur_clean_p = _CLEAN_ID_RE.sub("", current_plate.upper())
        if cur_clean_p and _has_conflicting_live_plate_owner(cur_clean_p, clean_k):
            current_plate = None

    if not candidate_plate:
        return (current_plate, False)

    cand_clean_p = _CLEAN_ID_RE.sub("", candidate_plate.upper())
    if candidate_is_historical and (
        _has_conflicting_live_plate_owner(cand_clean_p, clean_k)
        or _has_conflicting_historical_plate_owner(cand_clean_p, clean_k)
    ):
        return (current_plate, False)

    now_mono = time.monotonic() if now is None else now
    if not candidate_is_historical and not _can_live_claim_plate_from_owner(
        clean_k,
        cand_clean_p,
        candidate_ts=candidate_ts,
        expected_gen=expected_gen,
        expected_plate_rev=expected_plate_rev,
        now_mono=now_mono,
    ):
        return (current_plate, False)

    if not candidate_is_historical:
        v_floor = _vehicle_plate_floor.get(clean_k)
        if v_floor is not None:
            f_rev, f_gen, f_ts, f_mono = v_floor
            f_elapsed = max(0.0, now_mono - f_mono)
            if f_ts is not None and candidate_ts is not None:
                if _is_strictly_older_observation(candidate_ts, f_ts, elapsed_seconds=f_elapsed):
                    return (current_plate, False)
            concurrent_v_floor = False
            if expected_plate_rev is not None:
                concurrent_v_floor = f_rev > expected_plate_rev
            elif expected_gen is not None:
                concurrent_v_floor = f_gen > expected_gen
            if concurrent_v_floor:
                cand_parsed = _parse_observation_ts(candidate_ts)
                f_parsed = _parse_observation_ts(f_ts)
                if cand_parsed is None or f_parsed is None:
                    return (current_plate, False)
                if not _is_strictly_newer_observation(
                    candidate_ts, f_ts, elapsed_seconds=f_elapsed
                ):
                    return (current_plate, False)

    if current_plate is None:
        return (candidate_plate, True)

    if candidate_is_historical:
        # Historical SQLite fallback never replaces an already-known plate
        return (current_plate, False)

    if clean_k in _known_plate_is_historical:
        # Any genuine live plate observation supersedes a historical fallback plate
        return (candidate_plate, True)

    plate_elapsed = _get_plate_elapsed_seconds(clean_k, now_mono)
    cur_obs_ts = _known_plate_obs_ts.get(clean_k)
    if cur_obs_ts is not None and candidate_ts is not None:
        if _is_strictly_older_observation(candidate_ts, cur_obs_ts, elapsed_seconds=plate_elapsed):
            return (current_plate, False)

    concurrent_plate_update = False
    if expected_plate_rev is not None:
        concurrent_plate_update = _known_plate_rev.get(clean_k, 0) > expected_plate_rev
    elif expected_gen is not None:
        concurrent_plate_update = _known_plate_mappings_gen.get(clean_k, 0) > expected_gen

    if concurrent_plate_update:
        cand_parsed = _parse_observation_ts(candidate_ts)
        cur_parsed = _parse_observation_ts(cur_obs_ts)
        # Without a strictly newer parseable timestamp, a concurrent request started
        # before the newer plate revision must never overwrite the accepted plate.
        if cand_parsed is None or cur_parsed is None:
            return (current_plate, False)
        if not _is_strictly_newer_observation(
            candidate_ts, cur_obs_ts, elapsed_seconds=plate_elapsed
        ):
            return (current_plate, False)

    return (candidate_plate, True)


def _evict_stale_plate_alias(old_plate: Any, clean_k: str, new_clean_p: str) -> None:
    """Remove obsolete plate alias from _plate_fleet if it still points to the same vehicle."""
    if not isinstance(old_plate, str) or not old_plate:
        return
    old_clean_p = _CLEAN_ID_RE.sub("", old_plate.upper())
    if not old_clean_p or old_clean_p == new_clean_p:
        return
    indexed = _plate_fleet.get(old_clean_p)
    if indexed is not None:
        idx_k = _CLEAN_ID_RE.sub("", str(indexed.get("kapino") or "").upper())
        if idx_k == clean_k:
            _plate_fleet.pop(old_clean_p, None)


def record_plate_mapping(
    kapino: str,
    plate: str,
    *,
    expected_gen: int | None = None,
    expected_plate_rev: int | None = None,
    expected_hist_rev: int | None = None,
    observation_ts: Any = None,
    is_historical: bool = False,
) -> str | None:
    """Validate and record a known kapino <-> plate pair into in-memory fleet and persistent cache.

    Enforces independent plate acceptance ordering via `_resolve_accepted_plate()`, preferring
    authoritative live plate ownership over historical fallbacks while preserving removed-bus guards.
    """
    global _plate_mapping_rev  # noqa: PLW0603
    from app.services.iett_parser import is_utf8_encodable  # noqa: PLC0415

    if not isinstance(kapino, str) or not isinstance(plate, str):
        return None
    if not kapino or not plate or not is_utf8_encodable(kapino) or not is_utf8_encodable(plate):
        return None
    norm_p = normalize_plate(plate)
    if not norm_p or not is_utf8_encodable(norm_p):
        return None
    clean_k = _CLEAN_ID_RE.sub("", kapino.upper())
    clean_p = _CLEAN_ID_RE.sub("", norm_p.upper())
    if not clean_k or not clean_p:
        return None

    existing_bus = _fleet.get(kapino) or _clean_fleet.get(clean_k)
    canonical_k = str(existing_bus.get("kapino") or kapino) if existing_bus is not None else kapino

    if expected_gen is not None and existing_bus is None and _full_snapshot_gen > expected_gen:
        return None

    if is_historical:
        if (
            expected_hist_rev is not None
            and _historical_plate_rev.get(clean_k, 0) > expected_hist_rev
        ):
            return get_in_memory_plate_by_kapino(kapino)
        if expected_plate_rev is not None and (
            _vehicle_plate_floor.get(clean_k, (0, 0, None, 0.0))[0] > expected_plate_rev
            or _known_plate_rev.get(clean_k, 0) > expected_plate_rev
        ):
            return get_in_memory_plate_by_kapino(kapino)
        if clean_k in _plate_invalidated_clean_ks:
            return get_in_memory_plate_by_kapino(kapino)
        if _has_conflicting_live_plate_owner(
            clean_p, clean_k
        ) or _has_conflicting_historical_plate_owner(clean_p, clean_k):
            return None

    now = time.monotonic()
    effective_plate, accept_candidate = _resolve_accepted_plate(
        clean_k,
        norm_p,
        candidate_ts=observation_ts,
        expected_gen=expected_gen,
        expected_plate_rev=expected_plate_rev,
        existing_bus=existing_bus,
        candidate_is_historical=is_historical,
        now=now,
    )
    if not accept_candidate:
        return effective_plate

    _evict_known_plate_mappings_if_full(clean_k)

    prev_known_plate = _known_plate_mappings.get(clean_k)
    prev_bus_plate = existing_bus.get("plate") if existing_bus is not None else None
    _evict_stale_plate_alias(prev_known_plate, clean_k, clean_p)
    _evict_stale_plate_alias(prev_bus_plate, clean_k, clean_p)

    if is_historical:
        # Mark historical fallback provenance without advancing authoritative live plate revision
        # or writing back to SQLite, so any live poll/arrival immediately supersedes it.
        _discard_historical_plate_owner(clean_k, prev_known_plate)
        _known_plate_mappings[clean_k] = norm_p
        _add_historical_plate_owner(clean_k, clean_p)
        _sync_known_inactive_index(clean_k)
    else:
        _commit_live_plate_observation(
            clean_k,
            norm_p,
            obs_ts=observation_ts,
            fleet_gen=_fleet_update_gen,
            now=now,
            prev_bus_plate=prev_bus_plate,
        )

    # Only mutate in-memory fleet dicts if the bus is already present with valid coordinates;
    # never insert coordinate-less partial dicts into _fleet (which would break BusPosition validation).
    if existing_bus is not None:
        existing_bus["plate"] = norm_p
        _clean_fleet[clean_k] = existing_bus
        _inactive_known_hist_ks.pop(clean_k, None)
        _inactive_known_live_ks.pop(clean_k, None)
        _inactive_persisted_ks.pop(clean_k, None)
        if not is_historical or not _has_conflicting_live_plate_owner(clean_p, clean_k):
            _plate_fleet[clean_p] = existing_bus

    if not is_historical:
        _enqueue_plate_persist([(canonical_k, norm_p)])
    return norm_p


def get_last_route_by_kapino(kapino: str) -> str | None:
    """Return the last known route_code for a kapino (set whenever fleet poll sees a non-null route_code)."""
    return _kapino_last_route.get(kapino.upper())


_DMY_TS_RE = re.compile(
    r"^(\d{2})[.\-](\d{2})[.\-](\d{4})[T\s]+(\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?"
    r"(?:\s*(Z|[+-]\d{2}:?\d{2}))?$"
)
_YMD_SLASH_TS_RE = re.compile(
    r"^(\d{4})/(\d{2})/(\d{2})[T\s]+(\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?"
    r"(?:\s*(Z|[+-]\d{2}:?\d{2}))?$"
)
_TIME_ONLY_RE = re.compile(
    r"^(\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?(?:\s*(Z|[+-]\d{2}:?\d{2}))?$"
)


def _parse_tz_offset(tz_str: str | None) -> timezone | Any | None:
    if not tz_str:
        return _ISTANBUL_TZ
    if tz_str == "Z":
        return UTC
    try:
        sign = 1 if tz_str[0] == "+" else -1
        digits = tz_str[1:].replace(":", "")
        if len(digits) != 4 or not digits.isdigit():
            return None
        hours = int(digits[:2])
        mins = int(digits[2:4])
        if not (0 <= hours <= 23 and 0 <= mins <= 59):
            return None
        return timezone(timedelta(minutes=sign * (hours * 60 + mins)))
    except ValueError:
        return None


_ISO_TZ_SUFFIX_RE = re.compile(r"([+-]\d{2}:?\d{2})$")


@functools.lru_cache(maxsize=4096)
def _parse_observation_ts_str(raw: str) -> tuple[str, float] | None:
    s = raw.strip()
    if not s:
        return None

    # Fast path for the common IETT time-only "HH:MM:SS" format (ASCII decimal digits only)
    if (
        len(s) == 8
        and s.isascii()
        and s[2] == ":"
        and s[5] == ":"
        and s[0:2].isdigit()
        and s[3:5].isdigit()
        and s[6:8].isdigit()
    ):
        try:
            hh, mm, ss = int(s[0:2]), int(s[3:5]), int(s[6:8])
        except ValueError:
            return None
        if 0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59:
            return ("tod", hh * 3600.0 + mm * 60.0 + ss)
        return None

    # 1. Full ISO-8601 date+time strings (e.g. 2026-12-20T14:58:23+0000, 2026-12-20 17:58:00+03:00)
    if len(s) >= 10 and s[4:5] == "-" and s[7:8] == "-":
        try:
            tz_match = _ISO_TZ_SUFFIX_RE.search(s)
            if tz_match and _parse_tz_offset(tz_match.group(1)) is None:
                return None
            iso = s.replace("Z", "+00:00") if s.endswith("Z") else s
            dt = datetime.fromisoformat(iso)
            if not (1970 <= dt.year <= 2100):
                return None
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_ISTANBUL_TZ)
            return ("epoch", dt.timestamp())
        except (ValueError, OverflowError, OSError):
            pass

    # 2. Turkish DD.MM.YYYY / DD-MM-YYYY or YYYY/MM/DD date+time strings
    for is_dmy, pat in ((True, _DMY_TS_RE), (False, _YMD_SLASH_TS_RE)):
        m = pat.match(s)
        if m:
            try:
                if is_dmy:
                    day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
                else:
                    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
                if not (1970 <= year <= 2100):
                    return None
                hh, mm, ss = int(m.group(4)), int(m.group(5)), int(m.group(6) or 0)
                frac = float(f"0.{m.group(7)}") if m.group(7) else 0.0
                tz = _parse_tz_offset(m.group(8))
                if tz is None:
                    return None
                dt = datetime(year, month, day, hh, mm, ss, tzinfo=tz)
                return ("epoch", dt.timestamp() + frac)
            except (ValueError, OverflowError, OSError):
                return None

    # 3. Time-only strings (optionally carrying a timezone offset such as 14:58:23+0000)
    m_tod = _TIME_ONLY_RE.match(s)
    if m_tod:
        try:
            hh, mm, ss = int(m_tod.group(1)), int(m_tod.group(2)), int(m_tod.group(3) or 0)
            if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
                return None
            frac = float(f"0.{m_tod.group(4)}") if m_tod.group(4) else 0.0
            secs = hh * 3600.0 + mm * 60.0 + ss + frac
            tz_str = m_tod.group(5)
            if tz_str:
                tz = _parse_tz_offset(tz_str)
                if tz is None:
                    return None
                offset = tz.utcoffset(datetime(2026, 1, 1))
                offset_sec = offset.total_seconds() if offset is not None else 0.0
                # Normalize into Istanbul (UTC+3) wall-clock seconds for consistent comparison
                secs = (secs - offset_sec + 3 * 3600.0) % 86400.0
            return ("tod", secs)
        except (ValueError, OverflowError, OSError):
            return None

    return None


def _parse_observation_ts(raw: Any) -> tuple[str, float] | None:
    """Parse an IETT observation timestamp into ('epoch', utc_seconds) or ('tod', istanbul_tod_seconds).

    Memoized via bounded LRU cache for repeated fleet-snapshot timestamps and guaranteed
    non-throwing on malformed dates, out-of-range years, or invalid timezone offsets.
    """
    if not isinstance(raw, str) or len(raw) > 64:
        return None
    return _parse_observation_ts_str(raw)


def _observation_time_diff_seconds(
    candidate_ts: Any,
    current_ts: Any,
    *,
    elapsed_seconds: float | None = None,
) -> float | None:
    """Return estimated (candidate - current) seconds, unwrapping time-only rollover via elapsed_seconds."""
    elapsed = max(0.0, float(elapsed_seconds)) if elapsed_seconds is not None else 0.0
    if candidate_ts == current_ts and elapsed == 0.0:
        return 0.0
    cand = _parse_observation_ts(candidate_ts)
    cur = _parse_observation_ts(current_ts)
    if cand is None or cur is None:
        return None

    c_kind, c_val = cand
    cur_kind, cur_val = cur

    if c_kind == "epoch" and cur_kind == "epoch":
        return c_val - cur_val

    try:
        # Convert epoch side to Istanbul time-of-day seconds when comparing against time-only strings
        if c_kind == "epoch":
            dt_c = datetime.fromtimestamp(c_val, tz=_ISTANBUL_TZ)
            c_tod = dt_c.hour * 3600.0 + dt_c.minute * 60.0 + dt_c.second + dt_c.microsecond / 1e6
        else:
            c_tod = c_val

        if cur_kind == "epoch":
            dt_cur = datetime.fromtimestamp(cur_val, tz=_ISTANBUL_TZ)
            cur_tod = (
                dt_cur.hour * 3600.0
                + dt_cur.minute * 60.0
                + dt_cur.second
                + dt_cur.microsecond / 1e6
            )
        else:
            cur_tod = cur_val
    except (OverflowError, OSError, ValueError):
        return None

    # Compute original time-of-day difference plus an EXACT integral day adjustment centered
    # around `elapsed`. Avoids float cancellation drift on equal timestamps (e.g. elapsed=0.1/0.3)
    # while unwrapping prolonged outages (16h–23h) and preserving short-interval midnight rollover.
    base_diff = c_tod - cur_tod
    if elapsed == 0.0 and abs(base_diff) == 43200.0:
        return 0.0
    day_shift = math.floor((elapsed - base_diff + 43200.0) / 86400.0)
    return base_diff + day_shift * 86400.0


def _is_strictly_older_observation(
    candidate_ts: Any,
    current_ts: Any,
    *,
    elapsed_seconds: float | None = None,
) -> bool:
    """Return True if candidate_ts is strictly older than current_ts across dates, rollover, and outages."""
    diff = _observation_time_diff_seconds(candidate_ts, current_ts, elapsed_seconds=elapsed_seconds)
    return diff is not None and diff < 0.0


def _is_strictly_newer_observation(
    candidate_ts: Any,
    current_ts: Any,
    *,
    elapsed_seconds: float | None = None,
) -> bool:
    """Return True if candidate_ts is strictly newer than current_ts across dates, rollover, and outages."""
    diff = _observation_time_diff_seconds(candidate_ts, current_ts, elapsed_seconds=elapsed_seconds)
    return diff is not None and diff > 0.0


def is_bus_authoritatively_off_route(kapino: str | None, requested_route: str) -> bool:
    """Return True only when the live fleet store authoritatively places *kapino* on a different route.

    Returns False whenever *kapino* is absent from `_clean_fleet` or has no non-empty
    authoritative route_code, preserving stale fallback when fleet membership is unknown.
    """
    if not isinstance(kapino, str) or not kapino.strip() or not requested_route:
        return False
    clean_k = _CLEAN_ID_RE.sub("", kapino.strip().upper())
    if not clean_k:
        return False
    cur = _clean_fleet.get(clean_k)
    if cur is None:
        return False
    cur_route = cur.get("route_code")
    if not isinstance(cur_route, str) or not cur_route.strip():
        return False
    return not _route_code_matches(cur_route, requested_route)


def reconcile_partial_fleet_buses(
    buses: list[BusPosition],
    expected_gen: int,
    *,
    route_code: str | None = None,
) -> list[BusPosition]:
    """Project route-bus observations against the latest accepted in-memory fleet state.

    Uses the same normalized vehicle identity (`_clean_fleet`) as `update_fleet()` so
    case/punctuation variants deduplicate cleanly and vehicles reassigned to another
    route or removed by a newer full snapshot are excluded consistently.
    """
    from app.models.bus import BusPosition as BusPositionModel  # noqa: PLC0415

    result_by_clean: dict[str, BusPosition] = {}
    for b in buses:
        raw_k = b.kapino.strip() if isinstance(b.kapino, str) else ""
        clean_k = _CLEAN_ID_RE.sub("", raw_k.upper())
        if not clean_k:
            continue
        cur = _clean_fleet.get(clean_k)
        if cur is None:
            if _full_snapshot_gen > expected_gen:
                # Omitted by a newer full snapshot -> do not return removed bus
                continue
            if (
                route_code is not None
                and b.route_code
                and not _route_code_matches(b.route_code, route_code)
            ):
                continue
            prev_out = result_by_clean.get(clean_k)
            if prev_out is None or not _is_strictly_older_observation(
                b.last_seen, prev_out.last_seen
            ):
                result_by_clean[clean_k] = (
                    b
                    if b.kapino == raw_k.upper()
                    else b.model_copy(update={"kapino": raw_k.upper()})
                )
            continue
        if (
            route_code is not None
            and cur.get("route_code")
            and not _route_code_matches(cur.get("route_code"), route_code)
        ):
            # Vehicle has since been reassigned to another route -> exclude from this route's response
            continue
        result_by_clean[clean_k] = BusPositionModel.model_validate(cur)
    return list(result_by_clean.values())


def _prefer_candidate_observation(cand_ts: Any, cur_ts: Any) -> bool:
    """Return True if candidate should replace existing observation during batch deduplication.

    Prefers strictly newer timestamps, and ALWAYS prefers a parseable timestamp over a
    missing or malformed timestamp so malformed duplicates never discard valid provenance.
    """
    diff = _observation_time_diff_seconds(cand_ts, cur_ts)
    if diff is not None:
        return diff >= 0.0
    cand_ok = _parse_observation_ts(cand_ts) is not None
    cur_ok = _parse_observation_ts(cur_ts) is not None
    if cur_ok and not cand_ok:
        return False
    if cand_ok and not cur_ok:
        return True
    return True


def update_fleet(
    buses: list[BusPosition],
    is_full_snapshot: bool = True,
    *,
    expected_gen: int | None = None,
    expected_plate_rev: int | None = None,
) -> None:  # noqa: C901
    """Called by the background poller or route enrichment. Updates fleet dict and trail deques."""
    global _fleet_updated_at, _fleet_updated_at_mono, _fleet_update_gen, _full_snapshot_gen  # noqa: PLW0603
    from app.config import settings  # noqa: PLC0415

    # Max trail entries = (trail_minutes * 60) / poll_interval, rounded up
    max_entries = max(
        2,
        int(settings.fleet_trail_minutes * 60 / settings.fleet_poll_interval) + 1,
    )

    # Phase 1: Deduplicate incoming batch by normalized identity (clean_k) keeping the newest
    # position observation AND tracking plate provenance (plate + its own observation timestamp)
    # independently so an older or timestamp-less duplicate never discards valid provenance.
    winning_by_clean: dict[str, tuple[str, BusPosition, str | None, str | None]] = {}
    for b in buses:
        raw_k = b.kapino.strip() if isinstance(b.kapino, str) else ""
        clean_k = _CLEAN_ID_RE.sub("", raw_k.upper())
        if not clean_k:
            continue
        existing_fleet_bus = _clean_fleet.get(clean_k)
        canonical_k = (
            str(existing_fleet_bus["kapino"])
            if existing_fleet_bus is not None and existing_fleet_bus.get("kapino")
            else raw_k.upper()
        )
        cand_plate = normalize_plate(b.plate) if isinstance(b.plate, str) else None
        cand_plate_ts = b.last_seen if cand_plate else None

        existing_entry = winning_by_clean.get(clean_k)
        if existing_entry is None:
            winning_by_clean[clean_k] = (canonical_k, b, cand_plate, cand_plate_ts)
            continue

        prev_k, existing_b, existing_plate, existing_plate_ts = existing_entry
        win_bus = (
            b if _prefer_candidate_observation(b.last_seen, existing_b.last_seen) else existing_b
        )
        if cand_plate and not existing_plate:
            win_plate, win_plate_ts = cand_plate, cand_plate_ts
        elif existing_plate and not cand_plate:
            win_plate, win_plate_ts = existing_plate, existing_plate_ts
        elif cand_plate and existing_plate:
            if _prefer_candidate_observation(cand_plate_ts, existing_plate_ts):
                win_plate, win_plate_ts = cand_plate, cand_plate_ts
            else:
                win_plate, win_plate_ts = existing_plate, existing_plate_ts
        else:
            win_plate, win_plate_ts = None, None
        winning_by_clean[clean_k] = (prev_k, win_bus, win_plate, win_plate_ts)

    if is_full_snapshot and not winning_by_clean:
        # Never let a full snapshot containing only invalid/punctuation-only identities wipe a healthy fleet
        return

    next_gen = _fleet_update_gen + 1
    stale_full_snapshot = (
        is_full_snapshot and expected_gen is not None and _full_snapshot_gen > expected_gen
    )
    now = time.monotonic()

    # Phase 2: Stage updates off-line so _fleet, _clean_fleet, and _plate_fleet never diverge.
    # Partial updates stage only the affected vehicles (avoiding O(N) fleet-wide index rebuilds).
    global _plate_mapping_rev  # noqa: PLW0603
    staged_updates: dict[str, dict[str, Any]] = {}
    staged_gens: dict[str, int] = {}
    staged_updated_at: dict[str, float] = {}
    staged_obs_mono: dict[str, float] = {}
    staged_pos_obs_ts: dict[str, str] = {}
    staged_last_route: dict[str, str] = {}
    trail_appends: list[tuple[str, dict[str, Any]]] = []
    ensure_trail_keys: list[str] = []
    accepted_plate_updates: list[tuple[str, str, str | None]] = []

    for clean_k, (k, b, norm_cand_plate, cand_plate_ts) in winning_by_clean.items():
        prev = _fleet.get(k) or _clean_fleet.get(clean_k)
        pos_elapsed = _get_position_elapsed_seconds(k, now) if prev is not None else None
        ref_pos_ts = (
            (_kapino_pos_obs_ts.get(k) or prev.get("last_seen")) if prev is not None else None
        )

        if not is_full_snapshot:
            if prev is None and expected_gen is not None and _full_snapshot_gen > expected_gen:
                continue
            if prev is not None:
                prev_gen = _kapino_update_gen.get(k, 0)
                superseded_by_gen = expected_gen is not None and prev_gen > expected_gen
                older_ts = _is_strictly_older_observation(
                    b.last_seen, ref_pos_ts, elapsed_seconds=pos_elapsed
                )
                if superseded_by_gen or older_ts:
                    eff_p, accept_p = _resolve_accepted_plate(
                        clean_k,
                        norm_cand_plate,
                        candidate_ts=cand_plate_ts,
                        expected_gen=expected_gen,
                        expected_plate_rev=expected_plate_rev,
                        existing_bus=prev,
                        now=now,
                    )
                    if accept_p and eff_p:
                        if eff_p != prev.get("plate"):
                            updated_prev = dict(prev)
                            updated_prev["plate"] = eff_p
                            staged_updates[k] = updated_prev
                        accepted_plate_updates.append((k, eff_p, cand_plate_ts))
                    continue
        else:
            # Even for full snapshots, preserve strictly newer OR intervening concurrent
            # observations when the incoming snapshot cannot establish that it is newer.
            if prev is not None:
                older_ts = _is_strictly_older_observation(
                    b.last_seen, ref_pos_ts, elapsed_seconds=pos_elapsed
                )
                prev_gen = _kapino_update_gen.get(k, 0)
                superseded_by_gen = (
                    expected_gen is not None
                    and prev_gen > expected_gen
                    and not _is_strictly_newer_observation(
                        b.last_seen, ref_pos_ts, elapsed_seconds=pos_elapsed
                    )
                )
                if older_ts or superseded_by_gen:
                    eff_p, accept_p = _resolve_accepted_plate(
                        clean_k,
                        norm_cand_plate,
                        candidate_ts=cand_plate_ts,
                        expected_gen=expected_gen,
                        expected_plate_rev=expected_plate_rev,
                        existing_bus=prev,
                        now=now,
                    )
                    if accept_p and eff_p:
                        if eff_p != prev.get("plate"):
                            updated_prev = dict(prev)
                            updated_prev["plate"] = eff_p
                            staged_updates[k] = updated_prev
                        accepted_plate_updates.append((k, eff_p, cand_plate_ts))
                    staged_updated_at[k] = now
                    continue
            if stale_full_snapshot and prev is None:
                # Overlapping older full snapshot must not resurrect vehicles dropped by newer snapshot
                continue

        prev_lat = prev.get("latitude") if prev is not None else None
        prev_lon = prev.get("longitude") if prev is not None else None
        if (
            prev is not None
            and prev_lat is not None
            and prev_lon is not None
            and (prev_lat != b.latitude or prev_lon != b.longitude)
        ):
            trail_appends.append(
                (
                    k,
                    {
                        "lat": prev_lat,
                        "lon": prev_lon,
                        "ts": prev.get("last_seen", ""),
                    },
                )
            )
        else:
            ensure_trail_keys.append(k)

        dumped = dict(b.__dict__)
        dumped["kapino"] = k
        eff_plate, accept_plate = _resolve_accepted_plate(
            clean_k,
            norm_cand_plate,
            candidate_ts=cand_plate_ts,
            expected_gen=expected_gen,
            expected_plate_rev=expected_plate_rev,
            existing_bus=prev,
            now=now,
        )
        dumped["plate"] = eff_plate

        if prev is not None:
            if not is_full_snapshot:
                for field in ("speed", "operator"):
                    if dumped.get(field) is None and prev.get(field) is not None:
                        dumped[field] = prev[field]
                # Inherit route-level metadata only while route membership remains compatible,
                # and direction/stop metadata only when direction has not explicitly changed.
                prev_rc = prev.get("route_code")
                same_route = (
                    not b.route_code
                    or not prev_rc
                    or _route_code_matches(b.route_code, str(prev_rc))
                    or _route_code_matches(prev_rc, b.route_code)
                )
                if same_route:
                    if dumped.get("route_name") is None and prev.get("route_name") is not None:
                        dumped["route_name"] = prev["route_name"]
                    prev_dir_l = prev.get("direction_letter")
                    new_dir_l = b.direction_letter
                    letter_changed = bool(
                        prev_dir_l
                        and new_dir_l
                        and str(prev_dir_l).strip().upper() != str(new_dir_l).strip().upper()
                    )
                    prev_dir = prev.get("direction")
                    new_dir = b.direction
                    dir_changed = bool(
                        prev_dir
                        and new_dir
                        and str(prev_dir).strip().upper() != str(new_dir).strip().upper()
                    )
                    if not letter_changed and not dir_changed:
                        for field in (
                            "direction",
                            "direction_letter",
                            "nearest_stop",
                            "stop_sequence",
                        ):
                            if dumped.get(field) is None and prev.get(field) is not None:
                                dumped[field] = prev[field]
            for field in (
                "operator_id",
                "operator_name",
                "vehicle_brand",
                "model_year",
                "vehicle_type",
                "seating_capacity",
                "full_capacity",
                "accessible",
                "has_usb",
                "has_wifi",
                "has_bicycle_rack",
                "is_air_conditioned",
                "garage_code",
                "garage_name",
                "vehicle_software_version",
            ):
                if dumped.get(field) is None and prev.get(field) is not None:
                    dumped[field] = prev[field]

        staged_updates[k] = dumped
        staged_gens[k] = next_gen
        # Preserve the last parseable position timestamp independently so malformed confirmations
        # (e.g. "N/A") never erase position provenance or allow provably older positions later.
        parsed_pos_ts = (
            b.last_seen.strip()
            if isinstance(b.last_seen, str)
            and b.last_seen.strip()
            and _parse_observation_ts(b.last_seen) is not None
            else None
        )
        if parsed_pos_ts is not None:
            prev_pos_ts = _kapino_pos_obs_ts.get(k)
            staged_pos_obs_ts[k] = parsed_pos_ts
            if prev is None or parsed_pos_ts != prev_pos_ts or k not in _kapino_obs_mono:
                staged_obs_mono[k] = now
        elif k not in _kapino_obs_mono:
            staged_obs_mono[k] = now
        if accept_plate and eff_plate:
            accepted_plate_updates.append((k, eff_plate, cand_plate_ts))
        if b.route_code:
            staged_last_route[k.upper()] = b.route_code.strip().upper()
        staged_updated_at[k] = now

    # Run 24h fleet-wide expiration pass on full snapshots only so partial updates remain O(k).
    # Track normalized staged identities so a returning punctuation variant (e.g. C.466 replacing
    # expired C-466) never has its newly accepted plate cleared by old-key expiration cleanup.
    staged_clean_ks = {_CLEAN_ID_RE.sub("", sk.upper()) for sk in staged_updated_at if sk}
    expired = (
        [
            k
            for k, ts in _kapino_updated_at.items()
            if k not in staged_updated_at and now - ts > 86400
        ]
        if is_full_snapshot
        else []
    )

    # Phase 2.5: Resolve competing in-batch live claims per normalized plate by observation timestamp
    # (tie-breaking parseable timestamps over missing ones, then current live owner, then first seen)
    # so snapshot ordering never lets an older claim beat a newer claim or leak stale reverse ownership.
    batch_collision_losers: list[tuple[str, str, str | None]] = []
    if len(accepted_plate_updates) > 1:
        claims_by_clean_p: dict[str, list[tuple[str, str, str | None, str]]] = {}
        for k, norm_p, obs_ts in accepted_plate_updates:
            if not norm_p:
                continue
            ck = _CLEAN_ID_RE.sub("", k.upper())
            cp = _CLEAN_ID_RE.sub("", norm_p.upper())
            if ck and cp:
                claims_by_clean_p.setdefault(cp, []).append((k, norm_p, obs_ts, ck))

        resolved_accepted: list[tuple[str, str, str | None]] = []
        for cp, claimants in claims_by_clean_p.items():
            if len(claimants) == 1:
                k, norm_p, obs_ts, _ = claimants[0]
                resolved_accepted.append((k, norm_p, obs_ts))
                continue

            cur_owner = _live_plate_owner.get(cp)
            best = claimants[0]
            best_parsed = _parse_observation_ts(best[2])
            for cand in claimants[1:]:
                cand_parsed = _parse_observation_ts(cand[2])
                diff = _observation_time_diff_seconds(cand[2], best[2])
                if diff is not None and diff > 0.0:
                    best, best_parsed = cand, cand_parsed
                elif diff is not None and diff < 0.0:
                    continue
                elif cand_parsed is not None and best_parsed is None:
                    best, best_parsed = cand, cand_parsed
                elif best_parsed is not None and cand_parsed is None:
                    continue
                elif cur_owner and cand[3] == cur_owner and best[3] != cur_owner:
                    best, best_parsed = cand, cand_parsed

            resolved_accepted.append((best[0], best[1], best[2]))
            for loser_k, _, loser_ts, loser_ck in claimants:
                if loser_ck == best[3]:
                    continue
                batch_collision_losers.append((loser_ck, cp, loser_ts))
                if loser_k in staged_updates:
                    staged_updates[loser_k]["plate"] = None
                else:
                    prev_loser = _fleet.get(loser_k) or _clean_fleet.get(loser_ck)
                    if prev_loser is not None:
                        updated_loser = dict(prev_loser)
                        updated_loser["plate"] = None
                        staged_updates[loser_k] = updated_loser
        accepted_plate_updates = resolved_accepted

    accepted_live_clean_ks = {
        _CLEAN_ID_RE.sub("", k.upper()) for k, norm_p, _ in accepted_plate_updates if norm_p
    }
    accepted_live_plates_by_clean_p: dict[str, str] = {}
    for k, norm_p, _ in accepted_plate_updates:
        if norm_p:
            ck = _CLEAN_ID_RE.sub("", k.upper())
            cp = _CLEAN_ID_RE.sub("", norm_p.upper())
            if ck and cp:
                accepted_live_plates_by_clean_p[cp] = ck

    if is_full_snapshot:
        next_fleet = dict(_fleet)
        next_fleet.update(staged_updates)
        for k in expired:
            next_fleet.pop(k, None)
        if not stale_full_snapshot:
            current_kapinos = {k for k, _, _, _ in winning_by_clean.values()}
            for k in list(next_fleet.keys()):
                if k not in current_kapinos:
                    # Preserve vehicles added/updated by intervening observations while this poll was in flight
                    if expected_gen is not None and _kapino_update_gen.get(k, 0) > expected_gen:
                        continue
                    next_fleet.pop(k, None)

        new_clean_fleet: dict[str, dict[str, Any]] = {}
        new_plate_fleet: dict[str, dict[str, Any]] = {}
        historical_candidates: list[tuple[str, str, dict[str, Any]]] = []
        for k, b_dict in next_fleet.items():
            clean_k = _CLEAN_ID_RE.sub("", k.upper())
            if clean_k:
                new_clean_fleet[clean_k] = b_dict
            pl = b_dict.get("plate")
            if pl:
                clean_pl = _CLEAN_ID_RE.sub("", str(pl).upper())
                if clean_pl:
                    is_hist = (
                        clean_k in _known_plate_is_historical
                        and clean_k not in accepted_live_clean_ks
                    )
                    batch_live_owner = accepted_live_plates_by_clean_p.get(clean_pl)
                    if is_hist or (batch_live_owner is not None and batch_live_owner != clean_k):
                        historical_candidates.append((clean_k, clean_pl, b_dict))
                    elif (
                        _has_conflicting_live_plate_owner(clean_pl, clean_k)
                        and clean_k not in accepted_live_clean_ks
                    ):
                        historical_candidates.append((clean_k, clean_pl, b_dict))
                    else:
                        new_plate_fleet[clean_pl] = b_dict

        # Authoritative live plate ownership always takes precedence over displaced/historical aliases
        for clean_k, clean_pl, b_dict in historical_candidates:
            batch_live_owner = accepted_live_plates_by_clean_p.get(clean_pl)
            displaced = (
                clean_pl in new_plate_fleet
                or (batch_live_owner is not None and batch_live_owner != clean_k)
                or _has_conflicting_live_plate_owner(clean_pl, clean_k)
            )
            if displaced:
                updated_hist = dict(b_dict)
                updated_hist["plate"] = None
                next_fleet[str(updated_hist.get("kapino") or clean_k)] = updated_hist
                if clean_k:
                    new_clean_fleet[clean_k] = updated_hist
                    was_live_disp = clean_k not in _known_plate_is_historical
                    prev_ts_disp = _known_plate_obs_ts.get(clean_k)
                    prev_mono_disp = _known_plate_obs_mono.get(clean_k, now)
                    _plate_mapping_rev += 1
                    disp_rev = _plate_mapping_rev
                    if was_live_disp:
                        _record_vehicle_plate_floor(
                            clean_k,
                            plate_rev=disp_rev,
                            fleet_gen=next_gen,
                            obs_ts=prev_ts_disp,
                            obs_mono=prev_mono_disp,
                        )
                    cleared_ps = _clear_vehicle_plate_in_ram(clean_k)
                    _evict_persisted_and_pending_plate(clean_k)
                    _queue_plate_clear(clean_k, "")
                    for cleared_p in cleared_ps | {clean_pl}:
                        if cleared_p:
                            _evict_persisted_and_pending_plate(clean_k, cleared_p)
                            _queue_plate_clear(clean_k, cleared_p)
                            _record_plate_displacement(
                                cleared_p,
                                plate_rev=disp_rev,
                                fleet_gen=next_gen,
                                obs_ts=prev_ts_disp,
                                obs_mono=prev_mono_disp,
                                owner_clean_k=clean_k,
                            )
                continue
            new_plate_fleet[clean_pl] = b_dict

        # Phase 3 (full snapshot): Commit staged tables atomically in place
        old_clean_keys = set(_clean_fleet.keys())
        _fleet_update_gen = next_gen
        _fleet.clear()
        _fleet.update(next_fleet)
        _clean_fleet.clear()
        _clean_fleet.update(new_clean_fleet)
        _plate_fleet.clear()
        _plate_fleet.update(new_plate_fleet)
        for added_k in new_clean_fleet.keys() - old_clean_keys:
            _inactive_known_hist_ks.pop(added_k, None)
            _inactive_known_live_ks.pop(added_k, None)
            _inactive_persisted_ks.pop(added_k, None)
        for removed_k in old_clean_keys - new_clean_fleet.keys():
            _sync_known_inactive_index(removed_k)
            _sync_persisted_inactive_index(removed_k)
    else:
        # Phase 3 (partial update): Incremental O(k) atomic mutation of affected vehicles
        _fleet_update_gen = next_gen
        for k, b_dict in staged_updates.items():
            prev_bus = _fleet.get(k)
            clean_k = _CLEAN_ID_RE.sub("", k.upper())
            new_pl = b_dict.get("plate")
            new_clean_pl = _CLEAN_ID_RE.sub("", str(new_pl).upper()) if new_pl else ""
            if prev_bus is not None and clean_k:
                _evict_stale_plate_alias(prev_bus.get("plate"), clean_k, new_clean_pl)
            _fleet[k] = b_dict
            if clean_k:
                _clean_fleet[clean_k] = b_dict
                _inactive_known_hist_ks.pop(clean_k, None)
                _inactive_known_live_ks.pop(clean_k, None)
                _inactive_persisted_ks.pop(clean_k, None)
            if new_clean_pl:
                is_hist = (
                    clean_k in _known_plate_is_historical and clean_k not in accepted_live_clean_ks
                )
                if not is_hist or not _has_conflicting_live_plate_owner(new_clean_pl, clean_k):
                    if clean_k in accepted_live_clean_ks or not _has_conflicting_live_plate_owner(
                        new_clean_pl, clean_k
                    ):
                        _plate_fleet[new_clean_pl] = b_dict

    _kapino_update_gen.update(staged_gens)
    _kapino_updated_at.update(staged_updated_at)
    _kapino_obs_mono.update(staged_obs_mono)
    _kapino_pos_obs_ts.update(staged_pos_obs_ts)
    _kapino_last_route.update(staged_last_route)

    for k in ensure_trail_keys:
        if k not in _trail:
            _trail[k] = deque(maxlen=max_entries)
    for k, pt in trail_appends:
        if k not in _trail:
            _trail[k] = deque(maxlen=max_entries)
        _trail[k].append(pt)
    for k in expired:
        _kapino_updated_at.pop(k, None)
        pos_obs_mono = _kapino_obs_mono.pop(k, None)
        _kapino_pos_obs_ts.pop(k, None)
        _kapino_update_gen.pop(k, None)
        _kapino_last_route.pop(k.upper(), None)
        _trail.pop(k, None)
        clean_exp = _CLEAN_ID_RE.sub("", k.upper())
        if clean_exp and clean_exp not in staged_clean_ks and clean_exp not in _clean_fleet:
            pending_entry = _pending_plate_writes.get(clean_exp)
            has_pending_plate = pending_entry is not None and pending_entry[1] is not None
            plate_obs_mono = _known_plate_obs_mono.get(clean_exp)
            has_newer_live_plate = (
                clean_exp in _known_plate_mappings
                and clean_exp not in _known_plate_is_historical
                and plate_obs_mono is not None
                and (now - plate_obs_mono) <= 86400
                and (pos_obs_mono is None or plate_obs_mono > pos_obs_mono)
            )
            if has_pending_plate or has_newer_live_plate:
                # Separate stale position expiry from newer pending/live plate ownership
                # (e.g. an accepted ARAC replacement waiting to drain or a newer live arrival plate).
                _sync_known_inactive_index(clean_exp)
                _sync_persisted_inactive_index(clean_exp)
            else:
                _clear_vehicle_plate_in_ram(clean_exp, mark_invalidated=False)
                _evict_persisted_plate_entry(clean_exp)
                _vehicle_plate_floor.pop(clean_exp, None)

    # Independently expire preserved inactive live plates once their own 24h TTL elapses
    # (even after their position entry was already evicted from _kapino_updated_at), while
    # preserving valid SQLite history and any still-pending SQLite writes.
    if is_full_snapshot:
        for clean_exp in list(_inactive_known_live_ks.keys()):
            if clean_exp in staged_clean_ks or clean_exp in _clean_fleet:
                continue
            plate_obs_mono = _known_plate_obs_mono.get(clean_exp)
            if plate_obs_mono is not None and (now - plate_obs_mono) <= 86400:
                continue
            pending_entry = _pending_plate_writes.get(clean_exp)
            has_pending_plate = pending_entry is not None and pending_entry[1] is not None
            if has_pending_plate:
                old_pl = _known_plate_mappings.get(clean_exp)
                if old_pl:
                    _release_live_plate_owner(old_pl, clean_exp)
                    old_cp = _CLEAN_ID_RE.sub("", old_pl.upper())
                    if old_cp:
                        _add_historical_plate_owner(clean_exp, old_cp)
                _known_plate_obs_ts.pop(clean_exp, None)
                _known_plate_obs_mono.pop(clean_exp, None)
                _vehicle_plate_floor.pop(clean_exp, None)
                _sync_known_inactive_index(clean_exp)
            else:
                _clear_vehicle_plate_in_ram(clean_exp, mark_invalidated=False)
                _evict_persisted_plate_entry(clean_exp)
                _vehicle_plate_floor.pop(clean_exp, None)

    if is_full_snapshot and not stale_full_snapshot:
        _full_snapshot_gen = next_gen
        _fleet_updated_at = datetime.now(UTC)
        _fleet_updated_at_mono = now

    # Release previous reverse ownership and queue durable door-level SQLite clears for
    # vehicles that lost an in-batch plate collision (including unknown cold SQLite plates).
    queued_collision_clear = False
    for loser_ck, loser_cp, loser_claim_ts in batch_collision_losers:
        prev_loser_ts = _known_plate_obs_ts.get(loser_ck)
        prev_loser_mono = _known_plate_obs_mono.get(loser_ck, now)
        claim_ts_ok = (
            loser_claim_ts.strip()
            if isinstance(loser_claim_ts, str) and _parse_observation_ts(loser_claim_ts) is not None
            else None
        )
        if prev_loser_ts is not None and claim_ts_ok is not None:
            loser_elapsed = max(0.0, now - prev_loser_mono)
            if _is_strictly_older_observation(
                claim_ts_ok, prev_loser_ts, elapsed_seconds=loser_elapsed
            ):
                eff_loser_ts, eff_loser_mono = prev_loser_ts, prev_loser_mono
            else:
                eff_loser_ts, eff_loser_mono = claim_ts_ok, now
        elif claim_ts_ok is not None:
            eff_loser_ts, eff_loser_mono = claim_ts_ok, now
        else:
            eff_loser_ts, eff_loser_mono = prev_loser_ts, prev_loser_mono

        _plate_mapping_rev += 1
        disp_rev = _plate_mapping_rev
        _record_vehicle_plate_floor(
            loser_ck,
            plate_rev=disp_rev,
            fleet_gen=next_gen,
            obs_ts=eff_loser_ts,
            obs_mono=eff_loser_mono,
        )
        cleared_ps = _clear_vehicle_plate_in_ram(loser_ck)
        _evict_persisted_and_pending_plate(loser_ck)
        _queue_plate_clear_op(PlateClearOp("door", loser_ck))
        queued_collision_clear = True
        for cleared_p in cleared_ps:
            if cleared_p:
                _evict_persisted_and_pending_plate(loser_ck, cleared_p)
                _queue_plate_clear_op(PlateClearOp("targeted", loser_ck, cleared_p))
                _record_plate_displacement(
                    cleared_p,
                    plate_rev=disp_rev,
                    fleet_gen=next_gen,
                    obs_ts=eff_loser_ts,
                    obs_mono=eff_loser_mono,
                    owner_clean_k=loser_ck,
                )

    # Phase 4: Commit accepted live plates (ownership, timestamps, revisions) & enqueue SQLite writes.
    persist_pairs: list[tuple[str, str]] = []
    for k, norm_p, obs_ts in accepted_plate_updates:
        if not norm_p:
            continue
        clean_k = _CLEAN_ID_RE.sub("", k.upper())
        clean_p = _CLEAN_ID_RE.sub("", norm_p.upper())
        if clean_k and clean_p:
            _commit_live_plate_observation(
                clean_k,
                norm_p,
                obs_ts=obs_ts,
                fleet_gen=next_gen,
                now=now,
            )
            cur_bus = _clean_fleet.get(clean_k)
            if cur_bus is not None:
                _plate_fleet[clean_p] = cur_bus
            if _should_persist_plate_write(clean_k, norm_p):
                persist_pairs.append((k, norm_p))

    if is_full_snapshot:
        # Reconcile capacity once per full snapshot so membership contraction reclaims inactive entries
        _reconcile_plate_mapping_capacity()
        _reconcile_persisted_plate_capacity()

    if persist_pairs:
        _enqueue_plate_persist(persist_pairs)
    elif queued_collision_clear or _pending_plate_clears or _deferred_plate_clears:
        _merge_deferred_plate_clears()
        _schedule_plate_persist()


# ---------------------------------------------------------------------------
# Stop spatial index
# ---------------------------------------------------------------------------
# Holds the full 15 k stop catalogue fetched at startup; keyed by list index.
# Each element is a NearbyStop model_dump dict with all fields populated.
_stop_index: list[dict[str, Any]] = []
_stop_by_code: dict[str, dict[str, Any]] = {}  # stop_code → stop dict
_stop_search_entries: dict[
    str, tuple[str, str, list[str]]
] = {}  # stop_code → (c_code, c_name, tokens)
_stop_index_updated_at: datetime | None = None
_full_stop_catalog_loaded: bool = False


def _index_stop_search_entry(
    code: str,
    stop_dict: dict[str, Any],
    target: dict[str, tuple[str, str, list[str]]] | None = None,
) -> tuple[str, str, list[str]]:
    name = str(stop_dict.get("stop_name") or stop_dict.get("name") or "")
    keys = extract_search_keys(code, name)
    dest = _stop_search_entries if target is None else target
    dest[code] = keys
    return keys


_R_EARTH = 6_371_000.0  # metres


def update_stop_index(stops: list[NearbyStop]) -> None:
    global _stop_index, _stop_by_code, _stop_search_entries, _stop_index_updated_at, _full_stop_catalog_loaded  # noqa: PLW0603
    incoming = [s.model_dump() for s in stops]
    preserve_all = bool(_stop_index) or _stop_index_updated_at is not None
    new_by_code: dict[str, dict[str, Any]] = dict(_stop_by_code) if preserve_all else {}
    for s in incoming:
        code = s["stop_code"]
        existing = _stop_by_code.get(code)
        if existing:
            if not s.get("district") and existing.get("district"):
                s["district"] = existing["district"]
            if not s.get("direction") and existing.get("direction"):
                s["direction"] = existing["direction"]
            if preserve_all:
                existing.update(s)
                new_by_code[code] = existing
            else:
                new_by_code[code] = s
        else:
            new_by_code[code] = s
    new_search_entries: dict[str, tuple[str, str, list[str]]] = {}
    for code, entry in new_by_code.items():
        _index_stop_search_entry(code, entry, target=new_search_entries)
    _stop_by_code = new_by_code
    _stop_search_entries = new_search_entries
    _stop_index = [
        entry
        for entry in _stop_by_code.values()
        if entry.get("latitude") is not None and entry.get("longitude") is not None
    ]
    _stop_index_updated_at = datetime.now(UTC)
    if _stop_by_code:
        _full_stop_catalog_loaded = True


_pending_stop_writes: dict[str, dict[str, Any]] = {}
_stop_persist_task: asyncio.Task[None] | None = None
_active_stop_worker_fut: asyncio.Future[None] | None = None
_active_stop_read_futs: set[asyncio.Future[Any]] = set()
_stop_persist_closed: bool = False
_stop_store_epoch: int = 0
_last_stop_persist_ok: bool = True
_stop_persist_failure_seq: int = 0


async def run_tracked_stop_read(fn: Any, *args: Any) -> Any:
    """Run a blocking stop_cache read on the executor while tracking it for clean shutdown."""
    if _stop_persist_closed:
        raise RuntimeError("Stop SQLite cache is closed")
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[Any] = loop.run_in_executor(None, fn, *args)
    _active_stop_read_futs.add(fut)
    fut.add_done_callback(_active_stop_read_futs.discard)
    return await asyncio.shield(fut)


def reopen_stop_writes() -> None:
    """Allow serialized SQLite stop writes after app startup / test reset."""
    global _stop_persist_closed  # noqa: PLW0603
    _stop_persist_closed = False


def clear_stop_store() -> None:
    """Clear in-memory stop state (used for test teardown)."""
    global _stop_index_updated_at, _full_stop_catalog_loaded  # noqa: PLW0603
    global _stop_persist_task, _active_stop_worker_fut, _stop_persist_closed, _stop_store_epoch, _last_stop_persist_ok, _stop_persist_failure_seq  # noqa: PLW0603
    _stop_store_epoch += 1
    _stop_persist_closed = False
    _last_stop_persist_ok = True
    _stop_persist_failure_seq = 0
    task = _stop_persist_task
    _stop_persist_task = None
    _active_stop_worker_fut = None
    if task is not None and not task.done():
        task.cancel()
    _pending_stop_writes.clear()
    _stop_index.clear()
    _stop_by_code.clear()
    _stop_search_entries.clear()
    _stop_index_updated_at = None
    _full_stop_catalog_loaded = False


async def _drain_stop_writes() -> None:
    """Single-flight serialized worker draining stop_cache upserts cleanly."""
    global _stop_persist_task, _active_stop_worker_fut, _last_stop_persist_ok, _stop_persist_failure_seq  # noqa: PLW0603
    from app.services import stop_cache  # noqa: PLC0415

    try:
        while _pending_stop_writes and not _stop_persist_closed:
            epoch = _stop_store_epoch
            batch_items = list(_pending_stop_writes.items())
            payload = [item for _, item in batch_items]
            worker_fut = asyncio.get_running_loop().run_in_executor(
                None, stop_cache.upsert_stops_batch, payload
            )
            _active_stop_worker_fut = worker_fut
            batch_ok = True
            try:
                res = await asyncio.shield(worker_fut)
                batch_ok = bool(res) if res is not None else True
                if not batch_ok:
                    logger.warning("SQLite stop batch persistence reported failure")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                batch_ok = False
                logger.warning("Failed to persist stop batch to sqlite: %s", exc)
            finally:
                if _active_stop_worker_fut is worker_fut and worker_fut.done():
                    _active_stop_worker_fut = None

            if epoch != _stop_store_epoch:
                return
            _last_stop_persist_ok = batch_ok
            if not batch_ok:
                _stop_persist_failure_seq += 1
            for code, item in batch_items:
                if _pending_stop_writes.get(code) is item:
                    _pending_stop_writes.pop(code, None)
    finally:
        if _stop_persist_task is asyncio.current_task():
            _stop_persist_task = None


def _enqueue_stop_persist(items: list[dict[str, Any]]) -> None:
    """Queue discovered stops for tracked SQLite persistence with non-destructive field merge."""
    global _stop_persist_task, _last_stop_persist_ok, _stop_persist_failure_seq  # noqa: PLW0603
    if _stop_persist_closed or not items:
        return
    for item in items:
        code = str(item.get("stop_code") or "").strip()
        if not code:
            continue
        existing = _pending_stop_writes.get(code)
        if existing is None:
            _pending_stop_writes[code] = dict(item)
        else:
            merged = dict(existing)
            for fk, fv in item.items():
                if fv is not None and fv != "":
                    merged[fk] = fv
                elif fk not in merged:
                    merged[fk] = fv
            _pending_stop_writes[code] = merged

    if not _pending_stop_writes:
        return

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        from app.services import stop_cache  # noqa: PLC0415

        payload = list(_pending_stop_writes.values())
        _pending_stop_writes.clear()
        try:
            res = stop_cache.upsert_stops_batch(payload)
            batch_ok = bool(res) if res is not None else True
            _last_stop_persist_ok = batch_ok
            if not batch_ok:
                _stop_persist_failure_seq += 1
                logger.warning("SQLite synchronous stop batch persistence reported failure")
        except Exception as exc:
            _last_stop_persist_ok = False
            _stop_persist_failure_seq += 1
            logger.warning("Failed to persist stop batch synchronously to sqlite: %s", exc)
        return

    if _stop_persist_task is None or _stop_persist_task.done():
        _stop_persist_task = loop.create_task(_drain_stop_writes())


async def flush_stop_writes(timeout: float = 5.0) -> bool:
    """Await pending SQLite stop writes up to *timeout* seconds, returning True iff all covered batches persisted cleanly."""
    global _stop_persist_task  # noqa: PLW0603

    start_fail_seq = _stop_persist_failure_seq
    deadline = time.monotonic() + max(0.05, timeout)
    timed_out = False
    while _pending_stop_writes or (
        _stop_persist_task is not None and not _stop_persist_task.done()
    ):
        if _stop_persist_closed:
            break
        if _stop_persist_task is None or _stop_persist_task.done():
            if not _pending_stop_writes:
                break
            _stop_persist_task = asyncio.get_running_loop().create_task(_drain_stop_writes())
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            logger.warning("Timed out waiting for pending SQLite stop writes to flush")
            break
        try:
            await asyncio.wait_for(asyncio.shield(_stop_persist_task), timeout=remaining)
        except asyncio.TimeoutError:
            timed_out = True
            logger.warning("Timed out waiting for pending SQLite stop writes to flush")
            break
    return (
        not timed_out
        and not _pending_stop_writes
        and _stop_persist_failure_seq == start_fail_seq
        and _last_stop_persist_ok
    )


async def shutdown_stop_writes(timeout: float = 5.0) -> None:
    """Close stop persistence intake, drain up to timeout, and wait for active workers before DB close."""
    global _stop_persist_closed, _stop_persist_task, _active_stop_worker_fut  # noqa: PLW0603

    try:
        await flush_stop_writes(timeout=timeout)
    except asyncio.CancelledError:
        pass
    _stop_persist_closed = True
    _pending_stop_writes.clear()

    worker_fut = _active_stop_worker_fut
    if worker_fut is not None and not worker_fut.done():
        try:
            await worker_fut
        except Exception:
            pass

    task = _stop_persist_task
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    _stop_persist_task = None
    _active_stop_worker_fut = None

    from app.services.stop_indexer import await_stop_preload_worker  # noqa: PLC0415

    await await_stop_preload_worker()
    pending_stop_reads = list(_active_stop_read_futs)
    if pending_stop_reads:
        await asyncio.gather(*pending_stop_reads, return_exceptions=True)


def record_stops_batch(items: list[dict[str, Any]], persist: bool = True) -> None:
    """Record discovered stops into in-memory store and persist asynchronously to SQLite stop cache."""
    global _stop_index_updated_at  # noqa: PLW0603
    if not items:
        return

    from app.services.iett_parser import is_utf8_encodable  # noqa: PLC0415

    cleaned_items: list[dict[str, Any]] = []
    for item in items:
        raw_code = item.get("stop_code") or item.get("dcode")
        if raw_code is None or isinstance(raw_code, bool):
            continue
        code = str(raw_code).strip()
        if not code or not is_utf8_encodable(code):
            continue
        raw_name = item.get("stop_name") or item.get("name") or ""
        name = str(raw_name).strip()
        if not is_utf8_encodable(name):
            continue
        lat = item.get("latitude")
        if lat is None:
            lat = item.get("lat")
        lon = item.get("longitude")
        if lon is None:
            lon = item.get("lon")

        parsed_lat: float | None = None
        parsed_lon: float | None = None
        if (
            lat is not None
            and lon is not None
            and not isinstance(lat, bool)
            and not isinstance(lon, bool)
        ):
            try:
                f_lat = float(lat)
                f_lon = float(lon)
                if (
                    math.isfinite(f_lat)
                    and math.isfinite(f_lon)
                    and -90.0 <= f_lat <= 90.0
                    and -180.0 <= f_lon <= 180.0
                    and not (f_lat == 0.0 and f_lon == 0.0)
                ):
                    parsed_lat = f_lat
                    parsed_lon = f_lon
            except (TypeError, ValueError, OverflowError):
                pass

        district = item.get("district") or item.get("ilce")
        direction = item.get("direction")
        if direction and str(direction).strip().upper() in ("G", "D"):
            direction = None

        fiziki = item.get("fiziki_durum")
        akilli = item.get("akilli_durak")
        durak_tipi = item.get("durak_tipi")
        engelli = item.get("engelli_kullanim")

        str_fields = {
            "district": str(district).strip() if district else None,
            "direction": str(direction).strip() if direction else None,
            "fiziki_durum": str(fiziki).strip() if fiziki else None,
            "durak_tipi": str(durak_tipi).strip() if durak_tipi else None,
            "engelli_kullanim": str(engelli).strip() if engelli else None,
        }
        if any(v is not None and not is_utf8_encodable(v) for v in str_fields.values()):
            continue

        cleaned = {
            "stop_code": code,
            "stop_name": name,
            "latitude": parsed_lat,
            "longitude": parsed_lon,
            "district": str_fields["district"],
            "direction": str_fields["direction"],
            "fiziki_durum": str_fields["fiziki_durum"],
            "akilli_durak": akilli if isinstance(akilli, bool) else None,
            "durak_tipi": str_fields["durak_tipi"],
            "engelli_kullanim": str_fields["engelli_kullanim"],
        }

        existing = _stop_by_code.get(code)
        if existing:
            had_coords = (
                existing.get("latitude") is not None and existing.get("longitude") is not None
            )
            if not existing.get("stop_name") and name:
                existing["stop_name"] = name
                _index_stop_search_entry(code, existing)
            elif not name and existing.get("stop_name"):
                cleaned["stop_name"] = existing["stop_name"]

            if existing.get("latitude") is None and cleaned["latitude"] is not None:
                existing["latitude"] = cleaned["latitude"]
            if existing.get("longitude") is None and cleaned["longitude"] is not None:
                existing["longitude"] = cleaned["longitude"]
            if not existing.get("district") and cleaned["district"]:
                existing["district"] = cleaned["district"]
            if not existing.get("direction") and cleaned["direction"]:
                existing["direction"] = cleaned["direction"]
            if not existing.get("fiziki_durum") and cleaned["fiziki_durum"]:
                existing["fiziki_durum"] = cleaned["fiziki_durum"]
            if existing.get("akilli_durak") is None and cleaned["akilli_durak"] is not None:
                existing["akilli_durak"] = cleaned["akilli_durak"]
            if not existing.get("durak_tipi") and cleaned["durak_tipi"]:
                existing["durak_tipi"] = cleaned["durak_tipi"]
            if not existing.get("engelli_kullanim") and cleaned["engelli_kullanim"]:
                existing["engelli_kullanim"] = cleaned["engelli_kullanim"]

            if (
                not had_coords
                and existing.get("latitude") is not None
                and existing.get("longitude") is not None
            ):
                _stop_index.append(existing)
                _stop_index_updated_at = datetime.now(UTC)
        else:
            entry = cleaned.copy()
            _stop_by_code[code] = entry
            _index_stop_search_entry(code, entry)
            if entry["latitude"] is not None and entry["longitude"] is not None:
                _stop_index.append(entry)
                _stop_index_updated_at = datetime.now(UTC)

        cleaned_items.append(cleaned)

    if persist and cleaned_items:
        items_to_persist = [item for item in cleaned_items if item.get("stop_name")]
        if items_to_persist:
            _enqueue_stop_persist(items_to_persist)


def get_stop_index_updated_at() -> datetime | None:
    return _stop_index_updated_at


def get_stop_coords(stop_code: str) -> tuple[float, float] | None:
    """Return (latitude, longitude) for a stop code, or None if not in index."""
    s = _stop_by_code.get(stop_code)
    if s is None or s.get("latitude") is None or s.get("longitude") is None:
        return None
    return float(s["latitude"]), float(s["longitude"])


def get_stop_info_by_code(stop_code: str) -> dict[str, Any] | None:
    """Return full stop dict for a stop code from in-memory catalogue, or None."""
    return _stop_by_code.get(stop_code)


def has_stop_search_index() -> bool:
    """Return True only when the full stop catalogue has been loaded via update_stop_index."""
    return _full_stop_catalog_loaded and len(_stop_by_code) > 0


def search_stops_in_memory(query: str, limit: int = 30) -> list[dict[str, Any]]:
    """Search the in-memory stop catalogue with Turkish/space/hyphen normalization."""
    by_code = _stop_by_code
    search_entries = _stop_search_entries
    q_compact = compact_key(query)
    if not q_compact or not by_code:
        return []
    q_tokens = tokenize(query)
    scored: list[tuple[tuple[int, int, str, str], dict[str, Any]]] = []
    for code, entry in list(by_code.items()):
        indexed = search_entries.get(code)
        if indexed is None:
            indexed = extract_search_keys(code, str(entry.get("stop_name") or ""))
        c_code, c_name, htoks = indexed
        rank = score_match(
            query,
            code,
            str(entry.get("stop_name") or ""),
            c_code=c_code,
            c_name=c_name,
            hay_tokens=htoks,
            q_compact=q_compact,
            q_tokens=q_tokens,
        )
        if rank is not None:
            scored.append((rank, entry))
    scored.sort(key=lambda pair: pair[0])
    return [entry for _, entry in scored[:limit]]


def get_nearby_stops(lat: float, lon: float, radius_m: float = 500.0) -> list[dict[str, Any]]:
    """Return stops within *radius_m* metres sorted by ascending distance.

    Uses full haversine — accurate enough for Istanbul-scale distances.
    """
    phi1 = math.radians(lat)
    cos_phi1 = math.cos(phi1)
    out: list[dict[str, Any]] = []
    for s in _stop_index:
        phi2 = math.radians(s["latitude"])
        dphi = phi2 - phi1
        dlam = math.radians(s["longitude"] - lon)
        a = math.sin(dphi / 2) ** 2 + cos_phi1 * math.cos(phi2) * math.sin(dlam / 2) ** 2
        d = _R_EARTH * 2 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1 - min(1.0, a))))
        if d <= radius_m:
            out.append({**s, "distance_m": round(d, 1)})
    out.sort(key=lambda x: x["distance_m"])
    return out
