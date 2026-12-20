"""Persistent SQLite cache for vehicle kapino <-> plate mappings and ARAC hashes."""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, NamedTuple

from app.config import settings


class PlateClearOp(NamedTuple):
    """Typed transactional SQLite plate-clear operation."""

    scope: Literal["door", "targeted", "wildcard", "displace_other", "door_not_plate"]
    kapino: str = ""
    plate: str = ""


logger = logging.getLogger(__name__)

DB_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "vehicles.db"

_local = threading.local()
_init_lock = threading.Lock()
_write_lock = threading.Lock()
_initialized = False
_primary_conn: sqlite3.Connection | None = None
_is_memory = False
_active_path: str | None = None
_storage_kind: str = "uninitialized"
_is_fallback = False
_all_conns: set[sqlite3.Connection] = set()
_conn_gen = 0


def _clean_str(val: str | None) -> str:
    if not val:
        return ""
    return re.sub(r"[^A-Z0-9]", "", str(val).upper())


def _resolve_actual_db_file(conn: sqlite3.Connection, fallback: str) -> str:
    try:
        row = conn.execute("PRAGMA database_list;").fetchone()
        if row is not None and row["file"]:
            return str(row["file"])
    except Exception:
        pass
    return fallback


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


_closed: bool = False


def reopen_connection() -> None:
    """Re-allow SQLite connection acquisition after shutdown (app startup / tests)."""
    global _closed
    with _init_lock:
        _closed = False


def get_db_connection() -> sqlite3.Connection:
    global _primary_conn, _initialized, _is_memory, _active_path, _storage_kind, _is_fallback
    if _closed:
        raise RuntimeError("Vehicle SQLite cache is closed")
    conn = getattr(_local, "conn", None)
    if conn is not None and getattr(_local, "conn_gen", -1) == _conn_gen:
        try:
            conn.execute("SELECT 1;")
            return conn
        except Exception:
            conn = None

    with _init_lock:
        if _closed:
            raise RuntimeError("Vehicle SQLite cache is closed")
        conn = getattr(_local, "conn", None)
        if conn is not None and getattr(_local, "conn_gen", -1) == _conn_gen:
            try:
                conn.execute("SELECT 1;")
                return conn
            except Exception:
                conn = None

        db_target = settings.vehicle_cache_path
        if not _initialized:
            _is_memory = db_target == ":memory:"

        new_conn: sqlite3.Connection | None = None
        if _is_memory:
            uri_target = (
                "file:vehicle_cache_mem?mode=memory&cache=shared"
                if _storage_kind == "memory" or (not _initialized and db_target == ":memory:")
                else "file:vehicle_cache_fallback?mode=memory&cache=shared"
            )
            new_conn = _open_vehicle_conn(uri_target, uri=True)
            if not _initialized:
                _init_vehicle_schema(new_conn, is_memory=True)
                _active_path = ":memory:"
                _is_fallback = db_target != ":memory:"
                _storage_kind = "memory_fallback" if _is_fallback else "memory"
                _initialized = True
            if _primary_conn is None:
                _primary_conn = new_conn
        elif _initialized and _active_path is not None:
            # Pin subsequent worker threads to the exact initialized database path for this generation
            new_conn = _open_vehicle_conn(_active_path, uri=False)
            new_conn.execute("PRAGMA synchronous = NORMAL;")
        else:
            p = Path(db_target)
            if not p.is_absolute():
                p = Path(__file__).resolve().parent.parent.parent / p
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                new_conn = _open_vehicle_conn(str(p), uri=False)
                _init_vehicle_schema(new_conn, is_memory=False)
                _active_path = _resolve_actual_db_file(new_conn, str(p))
                _storage_kind = "configured"
                _is_fallback = False
                _initialized = True
            except Exception as exc:
                if new_conn is not None:
                    try:
                        new_conn.close()
                    except Exception:
                        pass
                    new_conn = None
                logger.warning("Could not open %s (%s), trying /tmp/vehicles.db", db_target, exc)
                try:
                    p_tmp = Path("/tmp/vehicles.db")
                    new_conn = _open_vehicle_conn(str(p_tmp), uri=False)
                    _init_vehicle_schema(new_conn, is_memory=False)
                    _active_path = _resolve_actual_db_file(new_conn, str(p_tmp))
                    _storage_kind = "tmp_fallback"
                    _is_fallback = True
                    _initialized = True
                except Exception as exc2:
                    if new_conn is not None:
                        try:
                            new_conn.close()
                        except Exception:
                            pass
                        new_conn = None
                    logger.warning(
                        "Could not open /tmp fallback either (%s), using in-memory shared fallback",
                        exc2,
                    )
                    _is_memory = True
                    new_conn = _open_vehicle_conn(
                        "file:vehicle_cache_fallback?mode=memory&cache=shared", uri=True
                    )
                    _init_vehicle_schema(new_conn, is_memory=True)
                    _active_path = ":memory:"
                    _storage_kind = "memory_fallback"
                    _is_fallback = True
                    _initialized = True
                    if _primary_conn is None:
                        _primary_conn = new_conn

        _all_conns.add(new_conn)
        _local.conn = new_conn
        _local.conn_gen = _conn_gen
        return new_conn


def close_connection(*, disallow_reopen: bool = False) -> None:
    """Close and release all active SQLite connections across worker threads."""
    global \
        _primary_conn, \
        _initialized, \
        _is_memory, \
        _active_path, \
        _storage_kind, \
        _is_fallback, \
        _conn_gen, \
        _closed
    with _init_lock:
        _closed = disallow_reopen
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
        _storage_kind = "uninitialized"
        _is_fallback = False


def _count_rows_readonly(
    db_file: Path, table_name: str, *, immutable: bool = False
) -> tuple[bool, int]:
    """Open an existing SQLite file strictly read-only without creating files or running DDL.

    When `immutable=True`, SQLite performs zero write/WAL/SHM creation syscalls, making
    cold inspection safe even on read-only filesystem mounts.
    """
    query = "mode=ro&immutable=1" if immutable else "mode=ro"
    uri = f"{db_file.resolve().as_uri()}?{query}"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        table_row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?;",
            (table_name,),
        ).fetchone()
        if table_row is None:
            return (False, 0)
        row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {table_name};").fetchone()
        return (True, int(row["cnt"]) if row else 0)
    finally:
        conn.close()


def get_cache_info() -> dict[str, Any]:
    """Return sanitized, strictly read-only diagnostics for the persistent vehicle SQLite cache.

    Never initializes the database, creates directories/files/WAL sidecars, executes DDL,
    or pins fallbacks.
    """
    is_fallback = False
    try:
        with _init_lock:
            initialized = _initialized
            is_mem = _is_memory
            active_path = _active_path
            storage = _storage_kind
            is_fallback = _is_fallback
            primary_conn = _primary_conn
            cur_gen = _conn_gen

        if initialized:
            if is_mem:
                if primary_conn is None:
                    return {
                        "backend": "memory",
                        "storage": storage,
                        "is_fallback": is_fallback,
                        "count": 0,
                    }
                with _write_lock:
                    row = primary_conn.execute(
                        "SELECT COUNT(*) AS cnt FROM vehicle_cache;"
                    ).fetchone()
                count = int(row["cnt"]) if row else 0
                return {
                    "backend": "memory",
                    "storage": storage,
                    "is_fallback": is_fallback,
                    "count": count,
                }
            # Active WAL-enabled SQLite: prefer this thread's already-open connection if valid,
            # else open strictly read-only (falling back to immutable=1 on read-only mounts).
            local_conn = getattr(_local, "conn", None)
            if local_conn is not None and getattr(_local, "conn_gen", -1) == cur_gen:
                row = local_conn.execute("SELECT COUNT(*) AS cnt FROM vehicle_cache;").fetchone()
                return {
                    "backend": "sqlite",
                    "storage": storage,
                    "is_fallback": is_fallback,
                    "count": int(row["cnt"]) if row else 0,
                }
            if active_path:
                db_p = Path(active_path)
                try:
                    _, count = _count_rows_readonly(db_p, "vehicle_cache", immutable=False)
                except sqlite3.Error:
                    _, count = _count_rows_readonly(db_p, "vehicle_cache", immutable=True)
                return {
                    "backend": "sqlite",
                    "storage": storage,
                    "is_fallback": is_fallback,
                    "count": count,
                }
            return {
                "backend": "sqlite",
                "storage": storage,
                "is_fallback": is_fallback,
                "count": 0,
            }

        db_target = settings.vehicle_cache_path
        if db_target == ":memory:":
            return {
                "backend": "memory",
                "storage": "uninitialized",
                "is_fallback": False,
                "count": 0,
            }
        p = Path(db_target)
        if not p.is_absolute():
            p = Path(__file__).resolve().parent.parent.parent / p
        if not p.exists():
            return {
                "backend": "sqlite",
                "storage": "uninitialized",
                "is_fallback": False,
                "count": 0,
            }
        # Avoid opening an uncheckpointed cold WAL file (which would attempt O_RDWR|O_CREAT on -wal/-shm).
        if Path(f"{p}-wal").exists():
            return {
                "backend": "sqlite",
                "storage": "uninitialized",
                "is_fallback": False,
                "count": 0,
            }
        # Checkpointed cold file: immutable=1 performs zero write/WAL/SHM syscalls.
        has_table, count = _count_rows_readonly(p, "vehicle_cache", immutable=True)
        return {
            "backend": "sqlite",
            "storage": "configured" if has_table else "uninitialized",
            "is_fallback": False,
            "count": count,
        }
    except Exception as exc:
        logger.warning("Failed to inspect vehicle_cache info: %s", exc)
        return {
            "backend": "error",
            "storage": "error",
            "is_fallback": is_fallback,
            "count": 0,
        }


def clear_cache() -> None:
    conn = get_db_connection()
    with _write_lock, conn:
        conn.execute("DELETE FROM vehicle_cache;")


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

    conn = get_db_connection()
    with _write_lock, conn:
        if clean_p:
            # Transactionally clear displaced plate ownership from any other vehicle while preserving hashes
            conn.execute(
                """
                UPDATE vehicle_cache
                SET plate = NULL, clean_plate = NULL, updated_at = ?
                WHERE clean_plate = ? AND clean_kapino != ?;
                """,
                (now, clean_p, clean_k),
            )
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


def upsert_vehicles_batch(
    items: list[dict[str, Any]],
    *,
    plate_clears: Sequence[PlateClearOp | tuple[str, str]] | None = None,
) -> None:
    if not items and not plate_clears:
        return

    now = time.time()
    # Coalesce multiple entries for the same vehicle within one batch while tracking
    # explicit plate assignment order independently from hash-only updates.
    by_kapino: dict[
        str, tuple[str, str, str | None, str | None, str | None, float | None, float]
    ] = {}
    plate_seq_by_kapino: dict[str, int] = {}
    for seq_idx, item in enumerate(items):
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

        prev = by_kapino.get(clean_k)
        merged_plate = str(plate).strip() if plate else (prev[2] if prev else None)
        merged_clean_p = clean_p if clean_p else (prev[3] if prev else None)
        merged_hash = str(h_val) if h_val else (prev[4] if prev else None)
        merged_h_ts = h_ts if h_val else (prev[5] if prev else None)
        by_kapino[clean_k] = (
            clean_k,
            str(door).strip(),
            merged_plate,
            merged_clean_p,
            merged_hash,
            merged_h_ts,
            now,
        )
        if clean_p:
            plate_seq_by_kapino[clean_k] = seq_idx

    # Track the latest explicit plate claimant per clean_plate using plate_seq_by_kapino
    # so a subsequent hash-only update for an earlier claimant never steals plate ownership.
    latest_plate_owner: dict[str, str] = {}
    latest_plate_seq: dict[str, int] = {}
    for clean_k, _, _, clean_p, _, _, _ in by_kapino.values():
        if clean_p:
            p_seq = plate_seq_by_kapino.get(clean_k, -1)
            if p_seq >= latest_plate_seq.get(clean_p, -1):
                latest_plate_seq[clean_p] = p_seq
                latest_plate_owner[clean_p] = clean_k

    # Strip displaced plates from superseded rows within the same batch before committing
    rows = [
        (
            clean_k,
            door_s,
            plate_s if (not clean_p or latest_plate_owner.get(clean_p) == clean_k) else None,
            clean_p if (not clean_p or latest_plate_owner.get(clean_p) == clean_k) else None,
            h_s,
            h_ts,
            ts,
        )
        for clean_k, door_s, plate_s, clean_p, h_s, h_ts, ts in by_kapino.values()
    ]
    displace_params = [(now, clean_p, owner_k) for clean_p, owner_k in latest_plate_owner.items()]

    door_clears: list[tuple[float, str]] = []
    targeted_clears: list[tuple[float, str, str]] = []
    wildcard_clears: list[tuple[float, str]] = []
    displace_other_clears: list[tuple[float, str, str]] = []
    door_not_plate_clears: list[tuple[float, str, str]] = []
    if plate_clears:
        for clear_item in plate_clears:
            if isinstance(clear_item, PlateClearOp):
                clean_k = _clean_str(clear_item.kapino) if clear_item.kapino else ""
                clean_p = _clean_str(clear_item.plate) if clear_item.plate else ""
                if clear_item.scope == "door" and clean_k:
                    door_clears.append((now, clean_k))
                elif clear_item.scope == "targeted" and clean_k and clean_p:
                    targeted_clears.append((now, clean_k, clean_p))
                elif clear_item.scope == "wildcard" and clean_p:
                    wildcard_clears.append((now, clean_p))
                elif clear_item.scope == "displace_other" and clean_k and clean_p:
                    displace_other_clears.append((now, clean_p, clean_k))
                elif clear_item.scope == "door_not_plate" and clean_k and clean_p:
                    door_not_plate_clears.append((now, clean_k, clean_p))
                continue
            target_k, expected_p = clear_item
            if isinstance(target_k, str) and target_k.startswith("!"):
                clean_excl_k = _clean_str(target_k[1:])
                clean_target_p = _clean_str(expected_p) if expected_p else ""
                if clean_excl_k and clean_target_p:
                    displace_other_clears.append((now, clean_target_p, clean_excl_k))
                continue
            clean_target_k = _clean_str(target_k) if target_k else ""
            clean_target_p = _clean_str(expected_p) if expected_p else ""
            if clean_target_k and clean_target_p:
                targeted_clears.append((now, clean_target_k, clean_target_p))
            elif clean_target_k:
                door_clears.append((now, clean_target_k))
            elif clean_target_p:
                wildcard_clears.append((now, clean_target_p))

    if (
        not rows
        and not door_clears
        and not targeted_clears
        and not wildcard_clears
        and not displace_other_clears
        and not door_not_plate_clears
    ):
        return

    conn = get_db_connection()
    with _write_lock, conn:
        if door_clears:
            conn.executemany(
                """
                UPDATE vehicle_cache
                SET plate = NULL, clean_plate = NULL, updated_at = ?
                WHERE clean_kapino = ?;
                """,
                door_clears,
            )
        if targeted_clears:
            conn.executemany(
                """
                UPDATE vehicle_cache
                SET plate = NULL, clean_plate = NULL, updated_at = ?
                WHERE clean_kapino = ? AND clean_plate = ?;
                """,
                targeted_clears,
            )
        if wildcard_clears:
            conn.executemany(
                """
                UPDATE vehicle_cache
                SET plate = NULL, clean_plate = NULL, updated_at = ?
                WHERE clean_plate = ?;
                """,
                wildcard_clears,
            )
        if displace_other_clears:
            conn.executemany(
                """
                UPDATE vehicle_cache
                SET plate = NULL, clean_plate = NULL, updated_at = ?
                WHERE clean_plate = ? AND clean_kapino != ?;
                """,
                displace_other_clears,
            )
        if door_not_plate_clears:
            conn.executemany(
                """
                UPDATE vehicle_cache
                SET plate = NULL, clean_plate = NULL, updated_at = ?
                WHERE clean_kapino = ? AND clean_plate IS NOT NULL AND clean_plate != ?;
                """,
                door_not_plate_clears,
            )
        if displace_params:
            conn.executemany(
                """
                UPDATE vehicle_cache
                SET plate = NULL, clean_plate = NULL, updated_at = ?
                WHERE clean_plate = ? AND clean_kapino != ?;
                """,
                displace_params,
            )
        if rows:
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


def _find_ambiguous_clean_plates(
    conn: sqlite3.Connection,
    clean_plates: Sequence[str],
) -> set[str]:
    """Return clean_plate values owned by more than one vehicle row (legacy duplicate aliases)."""
    unique = list(dict.fromkeys(p for p in clean_plates if p))
    if not unique:
        return set()
    ambiguous: set[str] = set()
    for i in range(0, len(unique), 500):
        chunk = unique[i : i + 500]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"""
            SELECT clean_plate
            FROM vehicle_cache
            WHERE clean_plate IN ({placeholders})
            GROUP BY clean_plate
            HAVING COUNT(*) > 1;
            """,
            chunk,
        ).fetchall()
        for r in rows:
            cp = r[0]
            if isinstance(cp, str) and cp:
                ambiguous.add(cp)
    return ambiguous


def get_vehicle(query: str) -> dict[str, Any] | None:
    clean_q = _clean_str(query)
    if not clean_q:
        return None

    conn = get_db_connection()

    def _query_once() -> dict[str, Any] | None:
        # 1. Exact door-number match takes precedence; preserve hash metadata while
        # stripping ambiguous legacy duplicate plates until a verified claim resolves them.
        door_row = conn.execute(
            """
            SELECT clean_kapino, door_number, plate, clean_plate, hash_value, hash_updated_at, updated_at
            FROM vehicle_cache
            WHERE clean_kapino = ?
            LIMIT 1;
            """,
            (clean_q,),
        ).fetchone()
        if door_row is not None:
            d = dict(door_row)
            cp = d.get("clean_plate")
            if isinstance(cp, str) and cp:
                dup = conn.execute(
                    """
                    SELECT 1
                    FROM vehicle_cache
                    WHERE clean_plate = ? AND clean_kapino != ?
                    LIMIT 1;
                    """,
                    (cp, clean_q),
                ).fetchone()
                if dup is not None:
                    d["plate"] = None
                    d["clean_plate"] = None
            return d

        # 2. Reverse plate lookup: reject ambiguous legacy duplicate owners (COUNT > 1)
        plate_rows = conn.execute(
            """
            SELECT clean_kapino, door_number, plate, clean_plate, hash_value, hash_updated_at, updated_at
            FROM vehicle_cache
            WHERE clean_plate = ?
            LIMIT 2;
            """,
            (clean_q,),
        ).fetchall()
        if len(plate_rows) == 1:
            return dict(plate_rows[0])
        return None

    if _is_memory:
        with _write_lock:
            return _query_once()
    return _query_once()


def get_vehicles_by_clean_kapinos(clean_kapinos: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch multiple vehicle rows by normalized clean_kapino in a single batched SQLite lookup."""
    cleaned = list(dict.fromkeys(_clean_str(k) for k in clean_kapinos if _clean_str(k)))
    if not cleaned:
        return {}

    conn = get_db_connection()

    def _query_batch() -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        # SQLite default SQLITE_MAX_VARIABLE_NUMBER is 999; chunk conservatively at 500
        for i in range(0, len(cleaned), 500):
            chunk = cleaned[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            sql = (
                "SELECT clean_kapino, door_number, plate, clean_plate, hash_value, "
                "hash_updated_at, updated_at "
                f"FROM vehicle_cache WHERE clean_kapino IN ({placeholders});"
            )
            rows = conn.execute(sql, chunk).fetchall()
            for row in rows:
                d = dict(row)
                ck = d.get("clean_kapino")
                if ck:
                    out[str(ck)] = d
        plates_present = [
            str(d["clean_plate"])
            for d in out.values()
            if isinstance(d.get("clean_plate"), str) and d.get("clean_plate")
        ]
        if plates_present:
            ambiguous = _find_ambiguous_clean_plates(conn, plates_present)
            if ambiguous:
                for d in out.values():
                    if d.get("clean_plate") in ambiguous:
                        d["plate"] = None
                        d["clean_plate"] = None
        return out

    if _is_memory:
        with _write_lock:
            return _query_batch()
    return _query_batch()


def get_vehicles_by_clean_plates(clean_plates: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch unambiguous vehicle rows by normalized clean_plate in a single batched SQLite lookup.

    Plates owned by more than one row in SQLite (legacy duplicate aliases) are excluded.
    """
    cleaned = list(dict.fromkeys(_clean_str(p) for p in clean_plates if _clean_str(p)))
    if not cleaned:
        return {}

    conn = get_db_connection()

    def _query_batch() -> dict[str, dict[str, Any]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for i in range(0, len(cleaned), 500):
            chunk = cleaned[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            sql = (
                "SELECT clean_kapino, door_number, plate, clean_plate, hash_value, "
                "hash_updated_at, updated_at "
                f"FROM vehicle_cache WHERE clean_plate IN ({placeholders});"
            )
            rows = conn.execute(sql, chunk).fetchall()
            for row in rows:
                d = dict(row)
                cp = d.get("clean_plate")
                if isinstance(cp, str) and cp:
                    grouped.setdefault(cp, []).append(d)
        return {cp: items[0] for cp, items in grouped.items() if len(items) == 1}

    if _is_memory:
        with _write_lock:
            return _query_batch()
    return _query_batch()


def get_hash(query: str, max_age: float = 600.0) -> str | None:  # noqa: ARG001
    """ARAC dynamic hashes are single-use tokens that expire immediately.

    This function is retained for API backward compatibility and always returns None.
    """
    return None


def search_vehicles(query: str, limit: int = 10) -> list[dict[str, Any]]:
    clean_q = _clean_str(query)
    if not clean_q or limit <= 0:
        return []

    conn = get_db_connection()
    like_pattern = f"%{clean_q}%"
    fetch_limit = min(max(limit * 3, limit + 20), 200)

    def _query_search() -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT clean_kapino, door_number, plate, clean_plate, hash_value, updated_at
            FROM vehicle_cache
            WHERE clean_kapino LIKE ? OR clean_plate LIKE ?
            ORDER BY
                CASE WHEN clean_kapino = ? OR clean_plate = ? THEN 0 ELSE 1 END,
                updated_at DESC
            LIMIT ?;
            """,
            (like_pattern, like_pattern, clean_q, clean_q, fetch_limit),
        ).fetchall()
        dicts = [dict(r) for r in rows]
        plates_present = [
            str(d["clean_plate"])
            for d in dicts
            if isinstance(d.get("clean_plate"), str) and d.get("clean_plate")
        ]
        ambiguous = _find_ambiguous_clean_plates(conn, plates_present) if plates_present else set()
        if not ambiguous:
            return dicts[:limit]
        safe: list[dict[str, Any]] = []
        for d in dicts:
            cp = d.get("clean_plate")
            if isinstance(cp, str) and cp in ambiguous:
                ck = str(d.get("clean_kapino") or "")
                if clean_q not in ck:
                    continue
                d["plate"] = None
                d["clean_plate"] = None
            safe.append(d)
            if len(safe) >= limit:
                break
        return safe

    if _is_memory:
        with _write_lock:
            return _query_search()
    return _query_search()
