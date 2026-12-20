"""Persistent SQLite cache for IETT stops (Squid-style interception cache)."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from app.config import settings
from app.utils.search_normalize import compact_key, score_match, tokenize, turkish_upper

logger = logging.getLogger(__name__)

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


def _tr_upper(s: str | None) -> str:
    if not s:
        return ""
    return turkish_upper(str(s))


def _fold_compact(s: str | None) -> str:
    return compact_key(str(s)) if s else ""


def _resolve_actual_db_file(conn: sqlite3.Connection, fallback: str) -> str:
    try:
        row = conn.execute("PRAGMA database_list;").fetchone()
        if row is not None and row["file"]:
            return str(row["file"])
    except Exception:
        pass
    return fallback


def _open_stop_conn(target: str, *, uri: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(
        target,
        uri=uri,
        timeout=30.0,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.create_function("tr_upper", 1, _tr_upper, deterministic=True)
    conn.create_function("fold_compact", 1, _fold_compact, deterministic=True)
    conn.execute("PRAGMA busy_timeout = 30000;")
    return conn


def _init_stop_schema(conn: sqlite3.Connection, *, is_memory: bool) -> None:
    with conn:
        if not is_memory:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stop_cache (
                stop_code TEXT PRIMARY KEY,
                stop_name TEXT NOT NULL,
                latitude REAL,
                longitude REAL,
                district TEXT,
                direction TEXT,
                fiziki_durum TEXT,
                akilli_durak INTEGER,
                durak_tipi TEXT,
                engelli_kullanim TEXT,
                updated_at REAL NOT NULL
            );
            """
        )
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(stop_cache);").fetchall()
        }
        for col_name, col_type in (
            ("fiziki_durum", "TEXT"),
            ("akilli_durak", "INTEGER"),
            ("durak_tipi", "TEXT"),
            ("engelli_kullanim", "TEXT"),
        ):
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE stop_cache ADD COLUMN {col_name} {col_type};")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sc_stop_name ON stop_cache(stop_name);")


_closed: bool = False


def reopen_connection() -> None:
    """Re-allow SQLite connection acquisition after shutdown (app startup / tests)."""
    global _closed
    with _init_lock:
        _closed = False


def get_db_connection() -> sqlite3.Connection:
    global _primary_conn, _initialized, _is_memory, _active_path, _storage_kind, _is_fallback
    if _closed:
        raise RuntimeError("Stop SQLite cache is closed")
    conn = getattr(_local, "conn", None)
    if conn is not None and getattr(_local, "conn_gen", -1) == _conn_gen:
        try:
            conn.execute("SELECT 1;")
            return conn
        except Exception:
            conn = None

    with _init_lock:
        if _closed:
            raise RuntimeError("Stop SQLite cache is closed")
        conn = getattr(_local, "conn", None)
        if conn is not None and getattr(_local, "conn_gen", -1) == _conn_gen:
            try:
                conn.execute("SELECT 1;")
                return conn
            except Exception:
                conn = None

        db_target = settings.stop_cache_path
        if not _initialized:
            _is_memory = db_target == ":memory:"

        new_conn: sqlite3.Connection | None = None
        if _is_memory:
            uri_target = (
                "file:stop_cache_mem?mode=memory&cache=shared"
                if _storage_kind == "memory" or (not _initialized and db_target == ":memory:")
                else "file:stop_cache_fallback?mode=memory&cache=shared"
            )
            new_conn = _open_stop_conn(uri_target, uri=True)
            if not _initialized:
                _init_stop_schema(new_conn, is_memory=True)
                _active_path = ":memory:"
                _is_fallback = db_target != ":memory:"
                _storage_kind = "memory_fallback" if _is_fallback else "memory"
                _initialized = True
            if _primary_conn is None:
                _primary_conn = new_conn
        elif _initialized and _active_path is not None:
            # Pin subsequent worker threads to the exact initialized database path for this generation
            new_conn = _open_stop_conn(_active_path, uri=False)
            new_conn.execute("PRAGMA synchronous = NORMAL;")
        else:
            p = Path(db_target)
            if not p.is_absolute():
                p = Path(__file__).resolve().parent.parent.parent / p
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                new_conn = _open_stop_conn(str(p), uri=False)
                _init_stop_schema(new_conn, is_memory=False)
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
                logger.warning("Could not open %s (%s), trying /tmp/stops.db", db_target, exc)
                try:
                    p_tmp = Path("/tmp/stops.db")
                    new_conn = _open_stop_conn(str(p_tmp), uri=False)
                    _init_stop_schema(new_conn, is_memory=False)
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
                    new_conn = _open_stop_conn(
                        "file:stop_cache_fallback?mode=memory&cache=shared", uri=True
                    )
                    _init_stop_schema(new_conn, is_memory=True)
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
    """Return sanitized, strictly read-only diagnostics for the persistent stop SQLite cache.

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
                    row = primary_conn.execute("SELECT COUNT(*) AS cnt FROM stop_cache;").fetchone()
                count = int(row["cnt"]) if row else 0
                return {
                    "backend": "memory",
                    "storage": storage,
                    "is_fallback": is_fallback,
                    "count": count,
                }
            local_conn = getattr(_local, "conn", None)
            if local_conn is not None and getattr(_local, "conn_gen", -1) == cur_gen:
                row = local_conn.execute("SELECT COUNT(*) AS cnt FROM stop_cache;").fetchone()
                return {
                    "backend": "sqlite",
                    "storage": storage,
                    "is_fallback": is_fallback,
                    "count": int(row["cnt"]) if row else 0,
                }
            if active_path:
                db_p = Path(active_path)
                try:
                    _, count = _count_rows_readonly(db_p, "stop_cache", immutable=False)
                except sqlite3.Error:
                    _, count = _count_rows_readonly(db_p, "stop_cache", immutable=True)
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

        db_target = settings.stop_cache_path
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
        if Path(f"{p}-wal").exists():
            return {
                "backend": "sqlite",
                "storage": "uninitialized",
                "is_fallback": False,
                "count": 0,
            }
        has_table, count = _count_rows_readonly(p, "stop_cache", immutable=True)
        return {
            "backend": "sqlite",
            "storage": "configured" if has_table else "uninitialized",
            "is_fallback": False,
            "count": count,
        }
    except Exception as exc:
        logger.warning("Failed to inspect stop_cache info: %s", exc)
        return {
            "backend": "error",
            "storage": "error",
            "is_fallback": is_fallback,
            "count": 0,
        }


def clear_cache() -> None:
    conn = get_db_connection()
    with _write_lock, conn:
        conn.execute("DELETE FROM stop_cache;")


def _clean_direction(direction: str | None) -> str | None:
    if not direction:
        return None
    d = direction.strip()
    # RouteStop directions ('G' = Gidiş, 'D' = Dönüş) are route variants, NOT physical stop directions
    if d.upper() in ("G", "D"):
        return None
    return d


_SELECT_COLS = (
    "stop_code, stop_name, latitude, longitude, district, direction, "
    "fiziki_durum, akilli_durak, durak_tipi, engelli_kullanim, updated_at"
)

_UPSERT_SQL = """
    INSERT INTO stop_cache (
        stop_code, stop_name, latitude, longitude, district, direction,
        fiziki_durum, akilli_durak, durak_tipi, engelli_kullanim, updated_at
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(stop_code) DO UPDATE SET
        stop_name = CASE WHEN excluded.stop_name != '' THEN excluded.stop_name ELSE stop_cache.stop_name END,
        latitude = COALESCE(excluded.latitude, stop_cache.latitude),
        longitude = COALESCE(excluded.longitude, stop_cache.longitude),
        district = COALESCE(excluded.district, stop_cache.district),
        direction = COALESCE(excluded.direction, stop_cache.direction),
        fiziki_durum = COALESCE(excluded.fiziki_durum, stop_cache.fiziki_durum),
        akilli_durak = COALESCE(excluded.akilli_durak, stop_cache.akilli_durak),
        durak_tipi = COALESCE(excluded.durak_tipi, stop_cache.durak_tipi),
        engelli_kullanim = COALESCE(excluded.engelli_kullanim, stop_cache.engelli_kullanim),
        updated_at = excluded.updated_at;
"""


def _coerce_akilli_int(val: Any) -> int | None:
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, int) and val in (0, 1):
        return val
    return None


def _row_to_stop_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    raw_akilli = d.get("akilli_durak")
    if raw_akilli is not None:
        d["akilli_durak"] = bool(raw_akilli)
    return d


def upsert_stop(
    stop_code: str,
    stop_name: str,
    latitude: float | None = None,
    longitude: float | None = None,
    district: str | None = None,
    direction: str | None = None,
    fiziki_durum: str | None = None,
    akilli_durak: bool | None = None,
    durak_tipi: str | None = None,
    engelli_kullanim: str | None = None,
) -> None:
    code = stop_code.strip()
    if not code:
        return

    name = stop_name.strip()
    dir_val = _clean_direction(direction)
    dist_val = district.strip() if district else None
    fiziki_val = fiziki_durum.strip() if fiziki_durum else None
    akilli_val = _coerce_akilli_int(akilli_durak)
    tipi_val = durak_tipi.strip() if durak_tipi else None
    engelli_val = engelli_kullanim.strip() if engelli_kullanim else None
    now = time.time()

    conn = get_db_connection()
    with _write_lock, conn:
        conn.execute(
            _UPSERT_SQL,
            (
                code,
                name,
                latitude,
                longitude,
                dist_val,
                dir_val,
                fiziki_val,
                akilli_val,
                tipi_val,
                engelli_val,
                now,
            ),
        )


def upsert_stops_batch(items: list[dict[str, Any]]) -> bool:
    if not items:
        return True

    now = time.time()
    rows = []
    for item in items:
        code = str(item.get("stop_code") or item.get("dcode") or "").strip()
        if not code:
            continue
        name = str(item.get("stop_name") or item.get("name") or "").strip()

        lat = item.get("latitude")
        if lat is None:
            lat = item.get("lat")
        lon = item.get("longitude")
        if lon is None:
            lon = item.get("lon")

        lat_val = float(lat) if lat is not None else None
        lon_val = float(lon) if lon is not None else None

        district = item.get("district") or item.get("ilce")
        dist_val = str(district).strip() if district else None

        direction = item.get("direction")
        dir_val = _clean_direction(str(direction) if direction else None)

        fiziki = item.get("fiziki_durum")
        fiziki_val = str(fiziki).strip() if fiziki else None
        akilli_val = _coerce_akilli_int(item.get("akilli_durak"))
        durak_tipi = item.get("durak_tipi")
        tipi_val = str(durak_tipi).strip() if durak_tipi else None
        engelli = item.get("engelli_kullanim")
        engelli_val = str(engelli).strip() if engelli else None

        rows.append(
            (
                code,
                name,
                lat_val,
                lon_val,
                dist_val,
                dir_val,
                fiziki_val,
                akilli_val,
                tipi_val,
                engelli_val,
                now,
            )
        )

    if not rows:
        return True

    try:
        conn = get_db_connection()
        with _write_lock, conn:
            conn.executemany(_UPSERT_SQL, rows)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to upsert stop cache batch: %s", exc)
        return False


def get_stop(stop_code: str) -> dict[str, Any] | None:
    code = stop_code.strip()
    if not code:
        return None
    conn = get_db_connection()
    sql = f"SELECT {_SELECT_COLS} FROM stop_cache WHERE stop_code = ? LIMIT 1;"
    if _is_memory:
        with _write_lock:
            row = conn.execute(sql, (code,)).fetchone()
    else:
        row = conn.execute(sql, (code,)).fetchone()
    if not row:
        return None
    return _row_to_stop_dict(row)


def get_all_stops() -> list[dict[str, Any]]:
    conn = get_db_connection()
    sql = f"SELECT {_SELECT_COLS} FROM stop_cache;"
    if _is_memory:
        with _write_lock:
            rows = conn.execute(sql).fetchall()
    else:
        rows = conn.execute(sql).fetchall()
    return [_row_to_stop_dict(row) for row in rows]


def search_stops(query: str, limit: int = 20) -> list[dict[str, Any]]:
    q = query.strip()
    q_compact = compact_key(q)
    if not q_compact:
        return []
    q_tokens = tokenize(q)
    conn = get_db_connection()

    token_clauses = " AND ".join("(c_code LIKE ? OR c_name LIKE ?)" for _ in q_tokens)
    where_sql = f"c_code LIKE ? OR c_name LIKE ? OR ({token_clauses})"
    params: list[Any] = [f"%{q_compact}%", f"%{q_compact}%"]
    for tok in q_tokens:
        like_tok = f"%{tok}%"
        params.extend([like_tok, like_tok])
    sql = f"""
        WITH folded AS (
            SELECT {_SELECT_COLS},
                   fold_compact(stop_code) AS c_code,
                   fold_compact(stop_name) AS c_name
            FROM stop_cache
        )
        SELECT {_SELECT_COLS}
        FROM folded
        WHERE {where_sql};
    """
    if _is_memory:
        with _write_lock:
            rows = conn.execute(sql, params).fetchall()
    else:
        rows = conn.execute(sql, params).fetchall()

    items = [_row_to_stop_dict(row) for row in rows]
    scored = []
    for item in items:
        rank = score_match(
            q,
            str(item.get("stop_code") or ""),
            str(item.get("stop_name") or ""),
            q_compact=q_compact,
            q_tokens=q_tokens,
        )
        if rank is not None:
            scored.append((rank, item))
    scored.sort(key=lambda pair: pair[0])
    return [item for _, item in scored[:limit]]
