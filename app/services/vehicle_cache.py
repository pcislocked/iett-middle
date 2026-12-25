"""Persistent SQLite cache for vehicle kapino <-> plate mappings and ARAC hashes."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from app.config import settings

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

DB_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "vehicles.db"

_local = threading.local()
_init_lock = threading.Lock()
_write_lock = threading.Lock()
_initialized = False
_primary_conn: sqlite3.Connection | None = None
_is_memory = False
_active_path: str | None = None
_fallback_reason: str | None = None
_all_conns: set[sqlite3.Connection] = set()
_conn_gen = 0

_MAX_MEM_VEHICLES = 25_000
_mem_lock = threading.Lock()
_mem_by_kapino: OrderedDict[str, dict[str, Any]] = OrderedDict()
_mem_by_plate: dict[str, str] = {}
_mem_preloaded = False
_mutation_gen = 0


def _clean_str(val: str | None) -> str:
    if not val:
        return ""
    return re.sub(r"[^A-Z0-9]", "", str(val).upper())


def _open_vehicle_conn(target: str, *, uri: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(
        target,
        uri=uri,
        timeout=30.0,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000;")
    return conn


def _init_vehicle_schema(conn: sqlite3.Connection, *, is_memory: bool) -> None:
    with conn:
        if not is_memory:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vehicle_cache (
                clean_kapino TEXT PRIMARY KEY,
                door_number TEXT NOT NULL,
                plate TEXT,
                clean_plate TEXT,
                hash_value TEXT,
                hash_updated_at REAL,
                updated_at REAL NOT NULL
            );
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vc_clean_plate ON vehicle_cache(clean_plate);")


def _drop_local_connection() -> None:
    conn = getattr(_local, "conn", None)
    _local.conn = None
    _local.conn_gen = -1
    if conn is not None:
        with _init_lock:
            _all_conns.discard(conn)
            if conn is not _primary_conn:
                try:
                    conn.close()
                except Exception:
                    pass


def get_db_connection() -> sqlite3.Connection:
    global _primary_conn, _initialized, _is_memory, _active_path, _fallback_reason
    conn = getattr(_local, "conn", None)
    if conn is not None and getattr(_local, "conn_gen", -1) == _conn_gen:
        return conn

    with _init_lock:
        conn = getattr(_local, "conn", None)
        if conn is not None and getattr(_local, "conn_gen", -1) == _conn_gen:
            return conn

        db_target = settings.vehicle_cache_path
        if not _initialized:
            _is_memory = db_target == ":memory:"
            _active_path = ":memory:" if _is_memory else None
            _fallback_reason = "configured_memory" if _is_memory else None

        new_conn: sqlite3.Connection | None = None
        if _is_memory:
            uri_target = (
                "file:vehicle_cache_mem?mode=memory&cache=shared"
                if db_target == ":memory:"
                else "file:vehicle_cache_fallback?mode=memory&cache=shared"
            )
            new_conn = _open_vehicle_conn(uri_target, uri=True)
            if not _initialized:
                _init_vehicle_schema(new_conn, is_memory=True)
                _initialized = True
            if _primary_conn is None:
                _primary_conn = new_conn
            _active_path = ":memory:"
        else:
            p = Path(db_target)
            if not p.is_absolute():
                p = Path(__file__).resolve().parent.parent.parent / p
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                new_conn = _open_vehicle_conn(str(p), uri=False)
                if not _initialized:
                    _init_vehicle_schema(new_conn, is_memory=False)
                    _initialized = True
                    _active_path = str(p)
                    _fallback_reason = None
                else:
                    new_conn.execute("PRAGMA synchronous = NORMAL;")
            except Exception as exc:
                if new_conn is not None:
                    try:
                        new_conn.close()
                    except Exception:
                        pass
                    new_conn = None
                logger.warning(
                    "Could not open %s (%s), using in-memory shared fallback",
                    db_target,
                    exc,
                )
                _is_memory = True
                new_conn = _open_vehicle_conn(
                    "file:vehicle_cache_fallback?mode=memory&cache=shared", uri=True
                )
                if not _initialized:
                    _init_vehicle_schema(new_conn, is_memory=True)
                    _initialized = True
                    _active_path = ":memory:"
                    _fallback_reason = "memory_fallback"
                if _primary_conn is None:
                    _primary_conn = new_conn

        _all_conns.add(new_conn)
        _local.conn = new_conn
        _local.conn_gen = _conn_gen
        return new_conn


def _execute_with_reconnect(fn: Callable[[sqlite3.Connection], _T], *, write: bool = False) -> _T:
    """Execute a SQLite operation, reconnecting once on sqlite3.Error without per-call SELECT 1."""
    for attempt in range(2):
        conn = get_db_connection()
        try:
            if write or _is_memory:
                with _write_lock:
                    return fn(conn)
            return fn(conn)
        except sqlite3.Error:
            if attempt == 0:
                _drop_local_connection()
                continue
            raise
    raise RuntimeError("unreachable")  # pragma: no cover


def close_connection() -> None:
    """Close and release all active SQLite connections across worker threads."""
    global _primary_conn, _initialized, _is_memory, _active_path, _fallback_reason, _conn_gen
    with _init_lock:
        _conn_gen += 1
        conns_to_close = list(_all_conns)
        _all_conns.clear()

        local_conn = getattr(_local, "conn", None)
        if local_conn is not None:
            if local_conn not in conns_to_close:
                conns_to_close.append(local_conn)
            _local.conn = None
        _local.conn_gen = _conn_gen

        if _primary_conn is not None:
            if _primary_conn not in conns_to_close:
                conns_to_close.append(_primary_conn)
            _primary_conn = None

        for conn in conns_to_close:
            try:
                conn.close()
            except Exception:
                pass

        _initialized = False
        _is_memory = False
        _active_path = None
        _fallback_reason = None
    _clear_memory_mirror()


close_all_connections = close_connection


def _clear_memory_mirror() -> None:
    global _mem_preloaded, _mutation_gen
    with _mem_lock:
        _mutation_gen += 1
        _mem_by_kapino.clear()
        _mem_by_plate.clear()
        _mem_preloaded = False


def _evict_overflow_locked() -> None:
    while len(_mem_by_kapino) > _MAX_MEM_VEHICLES:
        evicted_ck, evicted_item = _mem_by_kapino.popitem(last=False)
        evicted_plate = evicted_item.get("clean_plate")
        if evicted_plate and _mem_by_plate.get(evicted_plate) == evicted_ck:
            _mem_by_plate.pop(evicted_plate, None)


def _index_vehicle_in_memory(
    *,
    clean_kapino: str,
    door_number: str,
    plate: str | None,
    clean_plate: str | None,
    hash_value: str | None,
    hash_updated_at: float | None,
    updated_at: float,
) -> None:
    global _mutation_gen
    with _mem_lock:
        _mutation_gen += 1
        prev = _mem_by_kapino.get(clean_kapino)
        old_clean_plate = prev.get("clean_plate") if prev else None
        merged = {
            "clean_kapino": clean_kapino,
            "door_number": door_number or (prev["door_number"] if prev else clean_kapino),
            "plate": plate if plate is not None else (prev.get("plate") if prev else None),
            "clean_plate": (
                clean_plate
                if clean_plate is not None
                else (prev.get("clean_plate") if prev else None)
            ),
            "hash_value": (
                hash_value if hash_value is not None else (prev.get("hash_value") if prev else None)
            ),
            "hash_updated_at": (
                hash_updated_at
                if hash_updated_at is not None
                else (prev.get("hash_updated_at") if prev else None)
            ),
            "updated_at": updated_at,
        }
        _mem_by_kapino[clean_kapino] = merged
        _mem_by_kapino.move_to_end(clean_kapino)
        new_clean_plate = merged.get("clean_plate")
        if old_clean_plate and old_clean_plate != new_clean_plate:
            if _mem_by_plate.get(old_clean_plate) == clean_kapino:
                _mem_by_plate.pop(old_clean_plate, None)
        if new_clean_plate:
            prev_owner = _mem_by_plate.get(new_clean_plate)
            if prev_owner and prev_owner != clean_kapino:
                prev_owner_item = _mem_by_kapino.get(prev_owner)
                if prev_owner_item and prev_owner_item.get("clean_plate") == new_clean_plate:
                    prev_owner_item["clean_plate"] = None
            _mem_by_plate[new_clean_plate] = clean_kapino
        _evict_overflow_locked()


def preload_in_memory() -> int:
    """Preload persisted vehicle mappings into bounded O(1) RAM mirrors off the event loop."""
    global _mem_preloaded

    def _op(conn: sqlite3.Connection) -> list[sqlite3.Row]:
        return conn.execute(
            """
            SELECT clean_kapino, door_number, plate, clean_plate, hash_value, hash_updated_at, updated_at
            FROM vehicle_cache
            ORDER BY updated_at ASC;
            """
        ).fetchall()

    for attempt in range(3):
        with _mem_lock:
            gen_before = _mutation_gen
        rows = _execute_with_reconnect(_op, write=False)
        cap = max(1, int(_MAX_MEM_VEHICLES))
        selected_rows = rows[-cap:] if len(rows) > cap else rows
        new_by_kapino: OrderedDict[str, dict[str, Any]] = OrderedDict()
        new_by_plate: dict[str, str] = {}
        for r in selected_rows:
            ck = str(r["clean_kapino"] or "")
            if not ck:
                continue
            item = dict(r)
            cp = str(item["clean_plate"]) if item.get("clean_plate") else ""
            if cp:
                prev_owner = new_by_plate.get(cp)
                if prev_owner and prev_owner != ck:
                    prev_item = new_by_kapino.get(prev_owner)
                    if prev_item and prev_item.get("clean_plate") == cp:
                        prev_item["clean_plate"] = None
                new_by_plate[cp] = ck
            new_by_kapino[ck] = item
            new_by_kapino.move_to_end(ck)

        with _mem_lock:
            if _mutation_gen != gen_before:
                if attempt < 2:
                    continue
                # Exhausted retries under active live mutations: keep newer live mirrors intact.
                return len(_mem_by_kapino)
            _mem_by_kapino.clear()
            _mem_by_kapino.update(new_by_kapino)
            _mem_by_plate.clear()
            _mem_by_plate.update(new_by_plate)
            _mem_preloaded = True
            return len(_mem_by_kapino)
    return 0  # pragma: no cover


def get_vehicle_in_memory(query: str) -> dict[str, Any] | None:
    """Pure O(1) non-blocking RAM lookup (zero SQLite calls)."""
    clean_q = _clean_str(query)
    if not clean_q:
        return None
    with _mem_lock:
        item = _mem_by_kapino.get(clean_q)
        if item is not None:
            return dict(item)
        ck = _mem_by_plate.get(clean_q)
        if ck is not None:
            mapped = _mem_by_kapino.get(ck)
            if mapped is not None:
                return dict(mapped)
    return None


def get_vehicle_fast(query: str) -> dict[str, Any] | None:
    """Non-blocking O(1) RAM lookup; never touches SQLite on an active event loop."""
    hit = get_vehicle_in_memory(query)
    if hit is not None:
        return hit
    with _mem_lock:
        preloaded = _mem_preloaded
    if preloaded:
        return None
    try:
        asyncio.get_running_loop()
        return None
    except RuntimeError:
        return get_vehicle(query)


def get_cache_info() -> dict[str, Any]:
    """Return read-only diagnostics for the persistent vehicle SQLite cache."""

    def _op(conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM vehicle_cache;").fetchone()
        return int(row["cnt"]) if row is not None else 0

    count = _execute_with_reconnect(_op, write=False)
    with _init_lock:
        is_mem = _is_memory
        active_path = _active_path
        fallback_reason = _fallback_reason
    return {
        "configured_path": settings.vehicle_cache_path,
        "active_path": active_path or (":memory:" if is_mem else settings.vehicle_cache_path),
        "is_memory": is_mem,
        "fallback_reason": fallback_reason,
        "record_count": count,
    }


def clear_cache() -> None:
    def _op(conn: sqlite3.Connection) -> None:
        with conn:
            conn.execute("DELETE FROM vehicle_cache;")

    _execute_with_reconnect(_op, write=True)
    _clear_memory_mirror()


def upsert_vehicle(
    door_number: str,
    plate: str | None = None,
    hash_value: str | None = None,
) -> None:
    clean_k = _clean_str(door_number)
    if not clean_k:
        return

    clean_p = _clean_str(plate) if plate else None
    now = time.time()
    hash_ts = now if hash_value else None

    def _op(conn: sqlite3.Connection) -> None:
        with conn:
            conn.execute(
                """
                INSERT INTO vehicle_cache (
                    clean_kapino, door_number, plate, clean_plate, hash_value, hash_updated_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(clean_kapino) DO UPDATE SET
                    door_number = COALESCE(excluded.door_number, vehicle_cache.door_number),
                    plate = COALESCE(excluded.plate, vehicle_cache.plate),
                    clean_plate = COALESCE(excluded.clean_plate, vehicle_cache.clean_plate),
                    hash_value = COALESCE(excluded.hash_value, vehicle_cache.hash_value),
                    hash_updated_at = COALESCE(excluded.hash_updated_at, vehicle_cache.hash_updated_at),
                    updated_at = excluded.updated_at;
                """,
                (
                    clean_k,
                    door_number.strip(),
                    plate.strip() if plate else None,
                    clean_p,
                    hash_value,
                    hash_ts,
                    now,
                ),
            )

    _execute_with_reconnect(_op, write=True)
    _index_vehicle_in_memory(
        clean_kapino=clean_k,
        door_number=door_number.strip(),
        plate=plate.strip() if plate else None,
        clean_plate=clean_p,
        hash_value=hash_value,
        hash_updated_at=hash_ts,
        updated_at=now,
    )


def upsert_vehicles_batch(items: list[dict[str, Any]]) -> None:
    if not items:
        return

    now = time.time()
    rows = []
    for item in items:
        door = item.get("doorNumber") or item.get("door_number") or item.get("kapino")
        if not door:
            continue
        clean_k = _clean_str(door)
        if not clean_k:
            continue
        plate = item.get("plate") or item.get("numberPlate")
        clean_p = _clean_str(plate) if plate else None
        h_val = item.get("value") or item.get("hash_value")
        h_ts = now if h_val else None

        rows.append(
            (
                clean_k,
                str(door).strip(),
                str(plate).strip() if plate else None,
                clean_p,
                str(h_val) if h_val else None,
                h_ts,
                now,
            )
        )

    if not rows:
        return

    def _op(conn: sqlite3.Connection) -> None:
        with conn:
            conn.executemany(
                """
                INSERT INTO vehicle_cache (
                    clean_kapino, door_number, plate, clean_plate, hash_value, hash_updated_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(clean_kapino) DO UPDATE SET
                    door_number = COALESCE(excluded.door_number, vehicle_cache.door_number),
                    plate = COALESCE(excluded.plate, vehicle_cache.plate),
                    clean_plate = COALESCE(excluded.clean_plate, vehicle_cache.clean_plate),
                    hash_value = COALESCE(excluded.hash_value, vehicle_cache.hash_value),
                    hash_updated_at = COALESCE(excluded.hash_updated_at, vehicle_cache.hash_updated_at),
                    updated_at = excluded.updated_at;
                """,
                rows,
            )

    _execute_with_reconnect(_op, write=True)
    for ck, door_s, plate_s, cp, h_s, h_ts, ts in rows:
        _index_vehicle_in_memory(
            clean_kapino=ck,
            door_number=door_s,
            plate=plate_s,
            clean_plate=cp,
            hash_value=h_s,
            hash_updated_at=h_ts,
            updated_at=ts,
        )


def get_vehicle(query: str) -> dict[str, Any] | None:
    clean_q = _clean_str(query)
    if not clean_q:
        return None

    def _op(conn: sqlite3.Connection) -> sqlite3.Row | None:
        return conn.execute(
            """
            SELECT clean_kapino, door_number, plate, clean_plate, hash_value, hash_updated_at, updated_at
            FROM vehicle_cache
            WHERE clean_kapino = ? OR clean_plate = ?
            LIMIT 1;
            """,
            (clean_q, clean_q),
        ).fetchone()

    row = _execute_with_reconnect(_op, write=False)
    if row:
        return dict(row)
    return None


def get_hash(query: str, max_age: float = 600.0) -> str | None:  # noqa: ARG001
    """ARAC dynamic hashes are single-use tokens that expire immediately.

    This function is retained for API backward compatibility and always returns None.
    """
    return None


def search_vehicles(query: str, limit: int = 10) -> list[dict[str, Any]]:
    clean_q = _clean_str(query)
    if not clean_q:
        return []

    like_pattern = f"%{clean_q}%"

    def _op(conn: sqlite3.Connection) -> list[sqlite3.Row]:
        return conn.execute(
            """
            SELECT clean_kapino, door_number, plate, clean_plate, hash_value, updated_at
            FROM vehicle_cache
            WHERE clean_kapino LIKE ? OR clean_plate LIKE ?
            ORDER BY
                CASE WHEN clean_kapino = ? OR clean_plate = ? THEN 0 ELSE 1 END,
                updated_at DESC
            LIMIT ?;
            """,
            (like_pattern, like_pattern, clean_q, clean_q, limit),
        ).fetchall()

    rows = _execute_with_reconnect(_op, write=False)
    return [dict(r) for r in rows]
