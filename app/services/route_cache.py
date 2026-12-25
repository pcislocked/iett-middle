"""Persistent SQLite WAL cache for IETT route catalog, variants, and ordered stops.

Provides:
- Non-destructive COALESCE upserts into ``data/routes.db`` (WAL mode, busy_timeout=30000)
- Automatic shared in-memory SQLite fallback on read-only filesystems (never writes to ``/tmp``)
- Thread-local connections with generation tracking and reconnect-on-error (zero per-call SELECT 1)
- Thread-safe O(1) in-memory mirrors for ``hat_id``, route names, and ``(variant_code, sequence)`` stops
- Ultra-conservative idle background trickle warmer (``route_trickle_loop``)
"""

from __future__ import annotations

import asyncio
import logging
import random
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from app.config import settings
from app.utils.search_normalize import turkish_upper

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

_local = threading.local()
_init_lock = threading.Lock()
_write_lock = threading.Lock()
_mem_lock = threading.RLock()

_initialized = False
_primary_conn: sqlite3.Connection | None = None
_is_memory = False
_active_path: str | None = None
_fallback_reason: str | None = None
_all_conns: set[sqlite3.Connection] = set()
_conn_gen = 0

# Thread-safe O(1) in-memory mirrors (guarded by _mem_lock)
_hat_id_by_route: dict[str, int] = {}
_route_name_by_route: dict[str, str] = {}
_routes_with_stops: set[str] = set()
_variant_direction_name: dict[str, str] = {}
_variant_stop_map: dict[tuple[str, int], tuple[str, str, float | None, float | None]] = {}
_variant_dir_stop_map: dict[tuple[str, str, int], tuple[str, str, float | None, float | None]] = {}
_route_dir_stop_map: dict[tuple[str, str, int], tuple[str, str, float | None, float | None]] = {}
_route_dir_canonical_keys: set[tuple[str, str, int]] = set()
_durak_id_stop_map: dict[int, tuple[str, str, float | None, float | None]] = {}
_variant_durak_seq_map: dict[tuple[str, int], int] = {}
_route_dir_durak_seq_map: dict[tuple[str, str, int], int] = {}
_route_dir_durak_canonical_keys: set[tuple[str, str, int]] = set()
_variant_seq_codes: dict[str, dict[int, str]] = {}
_variant_stop_seq_tuples: dict[str, tuple[str, ...]] = {}
_canonical_dir_stop_seq_tuples: dict[tuple[str, str], tuple[str, ...]] = {}
_mutation_gen: int = 0

# Recent trickle attempts (hat_kodu -> monotonic ts) so empty/retired routes do not hot-loop
_trickle_attempted: dict[str, float] = {}
_TRICKLE_ATTEMPT_COOLDOWN_S = 21600.0


def _norm_code(raw: Any) -> str:
    if not raw:
        return ""
    return turkish_upper(str(raw).strip())


def _norm_dir(raw: Any) -> str:
    if not raw:
        return ""
    d = str(raw).strip().upper()
    if d in ("0", "G", "119"):
        return "G"
    if d in ("1", "D", "120"):
        return "D"
    return d


def _is_canonical_variant(variant_upper: str) -> bool:
    return variant_upper.endswith("_D0") or variant_upper.endswith("_G0")


def _open_route_conn(target: str, *, uri: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(
        target,
        uri=uri,
        timeout=30.0,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000;")
    return conn


def _init_route_schema(conn: sqlite3.Connection, *, is_memory: bool) -> None:
    with conn:
        if not is_memory:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS route_catalog (
                hat_kodu TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                hat_id INTEGER,
                updated_at REAL NOT NULL
            );
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS route_variants (
                variant_code TEXT PRIMARY KEY,
                hat_kodu TEXT NOT NULL,
                direction INTEGER NOT NULL,
                direction_name TEXT,
                full_name TEXT,
                depar_no INTEGER,
                hat_id INTEGER,
                updated_at REAL NOT NULL
            );
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rv_hat ON route_variants(hat_kodu);")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS route_stops (
                hat_kodu TEXT NOT NULL,
                variant_code TEXT NOT NULL,
                direction TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                stop_code TEXT NOT NULL,
                stop_name TEXT NOT NULL,
                latitude REAL,
                longitude REAL,
                district TEXT,
                durak_id INTEGER,
                updated_at REAL NOT NULL,
                PRIMARY KEY (variant_code, direction, sequence)
            );
            """
        )
        stop_cols = {
            str(r["name"]) for r in conn.execute("PRAGMA table_info(route_stops);").fetchall()
        }
        if "durak_id" not in stop_cols:
            conn.execute("ALTER TABLE route_stops ADD COLUMN durak_id INTEGER;")
            conn.execute("DELETE FROM route_stops;")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rs_hat ON route_stops(hat_kodu);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rs_durak_id ON route_stops(durak_id);")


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
    global _primary_conn, _initialized, _is_memory, _active_path, _fallback_reason  # noqa: PLW0603
    conn = getattr(_local, "conn", None)
    if conn is not None and getattr(_local, "conn_gen", -1) == _conn_gen:
        return conn

    with _init_lock:
        conn = getattr(_local, "conn", None)
        if conn is not None and getattr(_local, "conn_gen", -1) == _conn_gen:
            return conn

        db_target = settings.route_cache_path
        if not _initialized:
            _is_memory = db_target == ":memory:"
            _active_path = ":memory:" if _is_memory else None
            _fallback_reason = "configured_memory" if _is_memory else None

        new_conn: sqlite3.Connection | None = None
        if _is_memory:
            uri_target = (
                "file:route_cache_mem?mode=memory&cache=shared"
                if db_target == ":memory:"
                else "file:route_cache_fallback?mode=memory&cache=shared"
            )
            new_conn = _open_route_conn(uri_target, uri=True)
            if not _initialized:
                _init_route_schema(new_conn, is_memory=True)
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
                new_conn = _open_route_conn(str(p), uri=False)
                if not _initialized:
                    _init_route_schema(new_conn, is_memory=False)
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
                new_conn = _open_route_conn(
                    "file:route_cache_fallback?mode=memory&cache=shared", uri=True
                )
                if not _initialized:
                    _init_route_schema(new_conn, is_memory=True)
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


def _clear_memory_mirrors() -> None:
    global _mutation_gen  # noqa: PLW0603
    with _mem_lock:
        _mutation_gen += 1
        _hat_id_by_route.clear()
        _route_name_by_route.clear()
        _routes_with_stops.clear()
        _variant_direction_name.clear()
        _variant_stop_map.clear()
        _variant_dir_stop_map.clear()
        _route_dir_stop_map.clear()
        _route_dir_canonical_keys.clear()
        _durak_id_stop_map.clear()
        _variant_durak_seq_map.clear()
        _route_dir_durak_seq_map.clear()
        _route_dir_durak_canonical_keys.clear()
        _variant_seq_codes.clear()
        _variant_stop_seq_tuples.clear()
        _canonical_dir_stop_seq_tuples.clear()
        _trickle_attempted.clear()


def close_all_connections() -> None:
    """Close and release all active SQLite connections across worker threads."""
    global _primary_conn, _initialized, _is_memory, _active_path, _fallback_reason, _conn_gen  # noqa: PLW0603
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

    _clear_memory_mirrors()


# Alias matching stop_cache.py naming convention
close_connection = close_all_connections


def clear_cache() -> None:
    """Delete all rows from route_cache tables and clear in-memory mirrors."""

    def _op(conn: sqlite3.Connection) -> None:
        with conn:
            conn.execute("DELETE FROM route_catalog;")
            conn.execute("DELETE FROM route_variants;")
            conn.execute("DELETE FROM route_stops;")

    _execute_with_reconnect(_op, write=True)
    _clear_memory_mirrors()


# ---------------------------------------------------------------------------
# Thread-safe O(1) in-memory lookups
# ---------------------------------------------------------------------------


def get_cached_hat_id(hat_kodu: str) -> int | None:
    """Return cached numeric ntcapi HAT_ID for *hat_kodu* in O(1), or None."""
    key = _norm_code(hat_kodu)
    if not key:
        return None
    with _mem_lock:
        return _hat_id_by_route.get(key)


def get_cached_route_name(hat_kodu: str) -> str | None:
    """Return cached route display name for *hat_kodu* in O(1), or None."""
    key = _norm_code(hat_kodu)
    if not key:
        return None
    with _mem_lock:
        return _route_name_by_route.get(key)


def has_route_stops_in_memory(hat_kodu: str) -> bool:
    """Return True if at least one stop row for *hat_kodu* is indexed in RAM."""
    key = _norm_code(hat_kodu)
    if not key:
        return False
    with _mem_lock:
        return key in _routes_with_stops


def get_cached_variant_direction_name(variant_code: str | None) -> str | None:
    """Return cached directional ``direction_name`` for *variant_code* in O(1), or None."""
    key = _norm_code(variant_code)
    if not key:
        return None
    with _mem_lock:
        return _variant_direction_name.get(key)


def resolve_variant_stop_full(
    variant_code: str | None,
    sequence: int | None,
    hat_kodu: str | None = None,
    direction: str | None = None,
) -> tuple[str, str, float | None, float | None] | None:
    """Resolve ``(stop_code, stop_name, latitude, longitude)`` in O(1) RAM time.

    Non-canonical depar variants (not ending with ``_D0`` / ``_G0``) match strictly
    against their own variant key and never fall back to the canonical route stop map.
    """
    if sequence is None:
        return None
    try:
        seq = int(sequence)
    except (TypeError, ValueError):
        return None

    v_norm = _norm_code(variant_code)
    d_norm = _norm_dir(direction)
    h_norm = _norm_code(hat_kodu)

    with _mem_lock:
        if v_norm and d_norm:
            hit = _variant_dir_stop_map.get((v_norm, d_norm, seq))
            if hit is not None:
                return hit
        if v_norm:
            hit = _variant_stop_map.get((v_norm, seq))
            if hit is not None:
                return hit
        if h_norm and d_norm and (not v_norm or _is_canonical_variant(v_norm)):
            hit = _route_dir_stop_map.get((h_norm, d_norm, seq))
            if hit is not None:
                return hit
    return None


def resolve_variant_stop(
    variant_code: str | None,
    sequence: int | None,
    hat_kodu: str | None = None,
    direction: str | None = None,
) -> tuple[str, str] | None:
    """Resolve ``(stop_code, stop_name)`` for a bus stop-sequence in O(1) RAM time."""
    hit = resolve_variant_stop_full(
        variant_code,
        sequence,
        hat_kodu=hat_kodu,
        direction=direction,
    )
    if hit is None:
        return None
    return (hit[0], hit[1])


def resolve_bus_stop_context(
    variant_code: str | None,
    sequence: int | None,
    *,
    durak_id: int | None = None,
    hat_kodu: str | None = None,
    direction: str | None = None,
) -> (
    tuple[
        str,
        str,
        float | None,
        float | None,
        int | None,
        tuple[str, float | None, float | None] | None,
    ]
    | None
):
    """Resolve current stop and immediate next stop for a bus in O(1) RAM time.

    Matches by exact IETT internal ``durak_id`` first (immune to variant/sequence
    shifts), falling back to ``(variant_code, sequence)`` when ``durak_id`` is
    unavailable or unknown. Returns
    ``(stop_code, stop_name, lat, lon, resolved_seq, next_stop)`` where
    ``next_stop`` is ``(next_stop_code, next_lat, next_lon)`` or ``None``.
    """
    v_norm = _norm_code(variant_code)
    d_norm = _norm_dir(direction)
    h_norm = _norm_code(hat_kodu)
    seq_opt = _safe_int_opt(sequence)
    did_opt = _safe_durak_id_opt(durak_id)

    with _mem_lock:
        curr: tuple[str, str, float | None, float | None] | None = None
        resolved_seq: int | None = None

        if did_opt is not None:
            true_seq: int | None = None
            if v_norm:
                true_seq = _variant_durak_seq_map.get((v_norm, did_opt))
            if (
                true_seq is None
                and h_norm
                and d_norm
                and (not v_norm or _is_canonical_variant(v_norm))
            ):
                true_seq = _route_dir_durak_seq_map.get((h_norm, d_norm, did_opt))

            if true_seq is not None:
                curr = resolve_variant_stop_full(
                    variant_code,
                    true_seq,
                    hat_kodu=hat_kodu,
                    direction=direction,
                )
                if curr is None:
                    curr = _durak_id_stop_map.get(did_opt)
                resolved_seq = true_seq
            else:
                curr = _durak_id_stop_map.get(did_opt)
                if curr is not None:
                    resolved_seq = seq_opt

        if curr is None and seq_opt is not None:
            curr = resolve_variant_stop_full(
                variant_code,
                seq_opt,
                hat_kodu=hat_kodu,
                direction=direction,
            )
            if curr is not None:
                resolved_seq = seq_opt

        if curr is None:
            return None

        next_stop: tuple[str, float | None, float | None] | None = None
        if resolved_seq is not None:
            next_hit = resolve_variant_stop_full(
                variant_code,
                resolved_seq + 1,
                hat_kodu=hat_kodu,
                direction=direction,
            )
            if next_hit is not None:
                next_stop = (next_hit[0], next_hit[2], next_hit[3])

        return (curr[0], curr[1], curr[2], curr[3], resolved_seq, next_stop)


def classify_true_depar(
    variant_code: str | None,
    *,
    hat_kodu: str | None = None,
    direction: str | None = None,
) -> bool | None:
    """Classify whether *variant_code* diverges from its canonical ``_D0``/``_G0`` stop list.

    Returns ``False`` for canonical variants or non-canonical variants whose ordered
    stop-code sequence matches the canonical baseline, ``True`` when the stop list
    differs (short-turn, detour, or alternate stops), and ``None`` when cold/unknown.
    """
    v_norm = _norm_code(variant_code)
    if not v_norm:
        return None
    if _is_canonical_variant(v_norm):
        return False

    h_norm = _norm_code(hat_kodu)
    if not h_norm and "_" in v_norm:
        h_norm = v_norm.split("_", 1)[0]

    d_norm = _norm_dir(direction)
    if not d_norm and "_" in v_norm:
        for part in v_norm.split("_")[1:]:
            if part in ("G", "D"):
                d_norm = part
                break

    with _mem_lock:
        var_tuple = _variant_stop_seq_tuples.get(v_norm)
        canon_tuple = (
            _canonical_dir_stop_seq_tuples.get((h_norm, d_norm)) if (h_norm and d_norm) else None
        )
        if not var_tuple or not canon_tuple or "" in var_tuple or "" in canon_tuple:
            return None
        return var_tuple != canon_tuple


def _refresh_variant_stop_seq_tuples(touched: dict[str, tuple[str, str]]) -> None:
    """Rebuild O(1) stop-code sequence tuples for *touched* variants (caller holds ``_mem_lock``)."""
    for v_norm, (h_norm, d_norm) in touched.items():
        seq_map = _variant_seq_codes.get(v_norm)
        if not seq_map:
            _variant_stop_seq_tuples.pop(v_norm, None)
            continue
        ordered = tuple(
            scode for _, scode in sorted(seq_map.items(), key=lambda pair: (pair[0], pair[1]))
        )
        _variant_stop_seq_tuples[v_norm] = ordered
        if h_norm and d_norm and _is_canonical_variant(v_norm):
            _canonical_dir_stop_seq_tuples[(h_norm, d_norm)] = ordered


def _index_stop_in_memory(
    hat_norm: str,
    variant_norm: str,
    dir_norm: str,
    seq: int,
    stop_code: str,
    stop_name: str,
    latitude: float | None = None,
    longitude: float | None = None,
    durak_id: int | None = None,
) -> None:
    if not stop_code and not stop_name:
        return
    if hat_norm:
        _routes_with_stops.add(hat_norm)
    existing: tuple[str, str, float | None, float | None] | None = None
    if variant_norm and dir_norm:
        existing = _variant_dir_stop_map.get((variant_norm, dir_norm, seq))
    if existing is None and variant_norm:
        existing = _variant_stop_map.get((variant_norm, seq))
    if existing is not None and existing[0] == stop_code:
        if latitude is None:
            latitude = existing[2]
        if longitude is None:
            longitude = existing[3]
    entry = (stop_code, stop_name, latitude, longitude)
    if variant_norm:
        _variant_stop_map[(variant_norm, seq)] = entry
        if dir_norm:
            _variant_dir_stop_map[(variant_norm, dir_norm, seq)] = entry
        _variant_seq_codes.setdefault(variant_norm, {})[seq] = stop_code
    if hat_norm and dir_norm:
        rd_key = (hat_norm, dir_norm, seq)
        is_canon = _is_canonical_variant(variant_norm)
        if is_canon or rd_key not in _route_dir_canonical_keys:
            _route_dir_stop_map[rd_key] = entry
            if is_canon:
                _route_dir_canonical_keys.add(rd_key)
    if durak_id is not None and durak_id > 0:
        existing_did = _durak_id_stop_map.get(durak_id)
        if existing_did is not None and existing_did[0] == stop_code:
            did_lat = latitude if latitude is not None else existing_did[2]
            did_lon = longitude if longitude is not None else existing_did[3]
            _durak_id_stop_map[durak_id] = (stop_code, stop_name, did_lat, did_lon)
        else:
            _durak_id_stop_map[durak_id] = entry
        if variant_norm:
            _variant_durak_seq_map[(variant_norm, durak_id)] = seq
        if hat_norm and dir_norm:
            rdd_key = (hat_norm, dir_norm, durak_id)
            is_canon = _is_canonical_variant(variant_norm)
            if is_canon or rdd_key not in _route_dir_durak_canonical_keys:
                _route_dir_durak_seq_map[rdd_key] = seq
                if is_canon:
                    _route_dir_durak_canonical_keys.add(rdd_key)


def preload_in_memory() -> dict[str, int]:
    """Load persisted catalog, variant hat_ids, and variant stops into O(1) RAM mirrors."""

    def _op(
        conn: sqlite3.Connection,
    ) -> tuple[list[sqlite3.Row], list[sqlite3.Row], list[sqlite3.Row]]:
        cat_rows = conn.execute("SELECT hat_kodu, name, hat_id FROM route_catalog;").fetchall()
        var_rows = conn.execute(
            "SELECT variant_code, hat_kodu, direction_name, hat_id FROM route_variants;"
        ).fetchall()
        stop_rows = conn.execute(
            "SELECT hat_kodu, variant_code, direction, sequence, stop_code, stop_name, latitude, longitude, durak_id FROM route_stops;"
        ).fetchall()
        return cat_rows, var_rows, stop_rows

    cat_rows: list[sqlite3.Row] = []
    var_rows: list[sqlite3.Row] = []
    stop_rows: list[sqlite3.Row] = []
    for attempt in range(3):
        with _mem_lock:
            gen_before = _mutation_gen

        cat_rows, var_rows, stop_rows = _execute_with_reconnect(_op, write=True)

        new_hat_ids: dict[str, int] = {}
        new_names: dict[str, str] = {}
        new_routes_with_stops: set[str] = set()
        new_var_dir_names: dict[str, str] = {}
        new_v_stops: dict[tuple[str, int], tuple[str, str, float | None, float | None]] = {}
        new_vd_stops: dict[tuple[str, str, int], tuple[str, str, float | None, float | None]] = {}
        new_rd_stops: dict[tuple[str, str, int], tuple[str, str, float | None, float | None]] = {}
        new_rd_canon: set[tuple[str, str, int]] = set()
        new_durak_id_stops: dict[int, tuple[str, str, float | None, float | None]] = {}
        new_v_durak_seq: dict[tuple[str, int], int] = {}
        new_rd_durak_seq: dict[tuple[str, str, int], int] = {}
        new_rd_durak_canon: set[tuple[str, str, int]] = set()
        new_v_seq_codes: dict[str, dict[int, str]] = {}
        new_v_meta: dict[str, tuple[str, str]] = {}

        for row in cat_rows:
            hk = _norm_code(row["hat_kodu"])
            if not hk:
                continue
            name = str(row["name"] or "").strip()
            if name:
                new_names[hk] = name
            hid = row["hat_id"]
            if hid is not None:
                try:
                    new_hat_ids[hk] = int(hid)
                except (TypeError, ValueError):
                    pass

        for row in var_rows:
            hk = _norm_code(row["hat_kodu"])
            vc = _norm_code(row["variant_code"])
            dname = str(row["direction_name"] or "").strip()
            if vc and dname:
                new_var_dir_names[vc] = dname
            if not hk:
                continue
            hid = row["hat_id"]
            if hid is not None:
                try:
                    new_hat_ids[hk] = int(hid)
                except (TypeError, ValueError):
                    pass
            if dname and hk not in new_names:
                new_names[hk] = dname

        for row in stop_rows:
            hk = _norm_code(row["hat_kodu"])
            vc = _norm_code(row["variant_code"])
            dn = _norm_dir(row["direction"])
            try:
                seq = int(row["sequence"])
            except (TypeError, ValueError):
                continue
            scode = str(row["stop_code"] or "").strip()
            sname = str(row["stop_name"] or "").strip()
            if not scode and not sname:
                continue
            lat = _safe_float_opt(row["latitude"])
            lon = _safe_float_opt(row["longitude"])
            did = _safe_durak_id_opt(row["durak_id"])
            entry = (scode, sname, lat, lon)
            if hk:
                new_routes_with_stops.add(hk)
            if vc:
                new_v_stops[(vc, seq)] = entry
                if dn:
                    new_vd_stops[(vc, dn, seq)] = entry
                new_v_seq_codes.setdefault(vc, {})[seq] = scode
                if hk and dn:
                    new_v_meta[vc] = (hk, dn)
            if hk and dn:
                rd_key = (hk, dn, seq)
                is_canon = _is_canonical_variant(vc)
                if is_canon or rd_key not in new_rd_canon:
                    new_rd_stops[rd_key] = entry
                    if is_canon:
                        new_rd_canon.add(rd_key)
            if did is not None:
                existing_did = new_durak_id_stops.get(did)
                if existing_did is not None and existing_did[0] == scode:
                    did_lat = lat if lat is not None else existing_did[2]
                    did_lon = lon if lon is not None else existing_did[3]
                    new_durak_id_stops[did] = (scode, sname, did_lat, did_lon)
                else:
                    new_durak_id_stops[did] = entry
                if vc:
                    new_v_durak_seq[(vc, did)] = seq
                if hk and dn:
                    rdd_key = (hk, dn, did)
                    is_canon = _is_canonical_variant(vc)
                    if is_canon or rdd_key not in new_rd_durak_canon:
                        new_rd_durak_seq[rdd_key] = seq
                        if is_canon:
                            new_rd_durak_canon.add(rdd_key)

        new_v_seq_tuples: dict[str, tuple[str, ...]] = {}
        new_canon_seq_tuples: dict[tuple[str, str], tuple[str, ...]] = {}
        for vc, seq_map in new_v_seq_codes.items():
            if not seq_map:
                continue
            ordered = tuple(
                scode for _, scode in sorted(seq_map.items(), key=lambda pair: (pair[0], pair[1]))
            )
            new_v_seq_tuples[vc] = ordered
            meta = new_v_meta.get(vc)
            if meta is not None and _is_canonical_variant(vc):
                new_canon_seq_tuples[meta] = ordered

        with _mem_lock:
            if _mutation_gen != gen_before:
                if attempt < 2:
                    continue
                break
            _hat_id_by_route.clear()
            _hat_id_by_route.update(new_hat_ids)
            _route_name_by_route.clear()
            _route_name_by_route.update(new_names)
            _routes_with_stops.clear()
            _routes_with_stops.update(new_routes_with_stops)
            _variant_direction_name.clear()
            _variant_direction_name.update(new_var_dir_names)
            _variant_stop_map.clear()
            _variant_stop_map.update(new_v_stops)
            _variant_dir_stop_map.clear()
            _variant_dir_stop_map.update(new_vd_stops)
            _route_dir_stop_map.clear()
            _route_dir_stop_map.update(new_rd_stops)
            _route_dir_canonical_keys.clear()
            _route_dir_canonical_keys.update(new_rd_canon)
            _durak_id_stop_map.clear()
            _durak_id_stop_map.update(new_durak_id_stops)
            _variant_durak_seq_map.clear()
            _variant_durak_seq_map.update(new_v_durak_seq)
            _route_dir_durak_seq_map.clear()
            _route_dir_durak_seq_map.update(new_rd_durak_seq)
            _route_dir_durak_canonical_keys.clear()
            _route_dir_durak_canonical_keys.update(new_rd_durak_canon)
            _variant_seq_codes.clear()
            _variant_seq_codes.update(new_v_seq_codes)
            _variant_stop_seq_tuples.clear()
            _variant_stop_seq_tuples.update(new_v_seq_tuples)
            _canonical_dir_stop_seq_tuples.clear()
            _canonical_dir_stop_seq_tuples.update(new_canon_seq_tuples)
            break

    return {
        "catalog": len(cat_rows),
        "variants": len(var_rows),
        "stops": len(stop_rows),
    }


def get_cache_stats() -> dict[str, Any]:
    """Return read-only diagnostics for the persistent route SQLite cache."""

    def _op(conn: sqlite3.Connection) -> tuple[int, int, int, int, int]:
        cat_cnt = int(conn.execute("SELECT COUNT(*) FROM route_catalog;").fetchone()[0])
        var_cnt = int(conn.execute("SELECT COUNT(*) FROM route_variants;").fetchone()[0])
        stop_cnt = int(conn.execute("SELECT COUNT(*) FROM route_stops;").fetchone()[0])
        routes_var = int(
            conn.execute("SELECT COUNT(DISTINCT hat_kodu) FROM route_variants;").fetchone()[0]
        )
        routes_stop = int(
            conn.execute("SELECT COUNT(DISTINCT hat_kodu) FROM route_stops;").fetchone()[0]
        )
        return cat_cnt, var_cnt, stop_cnt, routes_var, routes_stop

    cat_cnt, var_cnt, stop_cnt, routes_var, routes_stop = _execute_with_reconnect(_op, write=False)
    with _init_lock:
        is_mem = _is_memory
        active_path = _active_path
        fallback_reason = _fallback_reason
    with _mem_lock:
        mem_hat_ids = len(_hat_id_by_route)
        mem_names = len(_route_name_by_route)
        mem_stops = len(_variant_stop_map)

    return {
        "configured_path": settings.route_cache_path,
        "active_path": active_path or (":memory:" if is_mem else settings.route_cache_path),
        "is_memory": is_mem,
        "fallback_reason": fallback_reason,
        "catalog_count": cat_cnt,
        "variant_count": var_cnt,
        "stop_row_count": stop_cnt,
        "routes_with_variants": routes_var,
        "routes_with_stops": routes_stop,
        "memory_hat_ids": mem_hat_ids,
        "memory_route_names": mem_names,
        "memory_variant_stops": mem_stops,
    }


get_cache_info = get_cache_stats


# ---------------------------------------------------------------------------
# Non-destructive COALESCE upserts & TTL-aware readers
# ---------------------------------------------------------------------------

_UPSERT_CATALOG_SQL = """
    INSERT INTO route_catalog (hat_kodu, name, hat_id, updated_at)
    VALUES (?, ?, ?, ?)
    ON CONFLICT(hat_kodu) DO UPDATE SET
        name = CASE WHEN excluded.name != '' THEN excluded.name ELSE route_catalog.name END,
        hat_id = COALESCE(excluded.hat_id, route_catalog.hat_id),
        updated_at = excluded.updated_at;
"""

_UPSERT_VARIANT_SQL = """
    INSERT INTO route_variants (
        variant_code, hat_kodu, direction, direction_name, full_name, depar_no, hat_id, updated_at
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(variant_code) DO UPDATE SET
        hat_kodu = CASE WHEN excluded.hat_kodu != '' THEN excluded.hat_kodu ELSE route_variants.hat_kodu END,
        direction = excluded.direction,
        direction_name = COALESCE(NULLIF(excluded.direction_name, ''), route_variants.direction_name),
        full_name = COALESCE(NULLIF(excluded.full_name, ''), route_variants.full_name),
        depar_no = COALESCE(excluded.depar_no, route_variants.depar_no),
        hat_id = COALESCE(excluded.hat_id, route_variants.hat_id),
        updated_at = excluded.updated_at;
"""

_UPSERT_STOP_SQL = """
    INSERT INTO route_stops (
        hat_kodu, variant_code, direction, sequence, stop_code, stop_name,
        latitude, longitude, district, durak_id, updated_at
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(variant_code, direction, sequence) DO UPDATE SET
        hat_kodu = CASE WHEN excluded.hat_kodu != '' THEN excluded.hat_kodu ELSE route_stops.hat_kodu END,
        stop_code = CASE WHEN excluded.stop_code != '' THEN excluded.stop_code ELSE route_stops.stop_code END,
        stop_name = CASE WHEN excluded.stop_name != '' THEN excluded.stop_name ELSE route_stops.stop_name END,
        latitude = COALESCE(excluded.latitude, route_stops.latitude),
        longitude = COALESCE(excluded.longitude, route_stops.longitude),
        district = COALESCE(NULLIF(excluded.district, ''), route_stops.district),
        durak_id = COALESCE(excluded.durak_id, route_stops.durak_id),
        updated_at = excluded.updated_at;
"""


def _safe_int_opt(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _safe_durak_id_opt(val: Any) -> int | None:
    parsed = _safe_int_opt(val)
    if parsed is not None and parsed > 0:
        return parsed
    return None


def _safe_float_opt(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def upsert_catalog(routes: list[dict[str, Any]], *, updated_at: float | None = None) -> int:
    """Persist full or partial route catalog entries with non-destructive COALESCE."""
    if not routes:
        return 0
    now = time.time() if updated_at is None else float(updated_at)
    rows: list[tuple[str, str, int | None, float]] = []
    for item in routes:
        code = _norm_code(item.get("hat_kodu"))
        if not code:
            continue
        name = str(item.get("name") or "").strip()
        hat_id = _safe_int_opt(item.get("hat_id"))
        rows.append((code, name, hat_id, now))

    if not rows:
        return 0

    def _op(conn: sqlite3.Connection) -> None:
        with conn:
            conn.executemany(_UPSERT_CATALOG_SQL, rows)

    _execute_with_reconnect(_op, write=True)

    global _mutation_gen  # noqa: PLW0603
    with _mem_lock:
        _mutation_gen += 1
        for code, name, hat_id, _ in rows:
            if name:
                _route_name_by_route[code] = name
            if hat_id is not None:
                _hat_id_by_route[code] = hat_id
    return len(rows)


def get_catalog(*, max_age_seconds: float | None = None) -> list[dict[str, Any]]:
    """Return cached route catalog rows, optionally enforcing *max_age_seconds*."""

    def _op(conn: sqlite3.Connection) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT hat_kodu, name, hat_id, updated_at FROM route_catalog ORDER BY hat_kodu ASC;"
        ).fetchall()

    rows = _execute_with_reconnect(_op, write=False)
    if not rows:
        return []
    if max_age_seconds is not None:
        latest = max(float(r["updated_at"]) for r in rows)
        if (time.time() - latest) > float(max_age_seconds):
            return []
    return [{"hat_kodu": str(r["hat_kodu"]), "name": str(r["name"])} for r in rows]


def get_catalog_count() -> int:
    def _op(conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT COUNT(*) FROM route_catalog;").fetchone()
        return int(row[0]) if row is not None else 0

    return _execute_with_reconnect(_op, write=False)


def upsert_route_variants(
    hat_kodu: str,
    variants: list[dict[str, Any]],
    *,
    updated_at: float | None = None,
) -> int:
    """Persist route metadata variants for *hat_kodu* and update O(1) RAM mirrors."""
    hk = _norm_code(hat_kodu)
    if not hk or not variants:
        return 0
    now = time.time() if updated_at is None else float(updated_at)
    rows: list[tuple[str, str, int, str | None, str | None, int | None, int | None, float]] = []
    first_hat_id: int | None = None
    first_dir_name: str | None = None

    for item in variants:
        vcode = str(item.get("variant_code") or "").strip()
        if not vcode:
            continue
        direction = _safe_int_opt(item.get("direction"))
        if direction is None:
            direction = 0
        dir_name = str(item.get("direction_name") or "").strip() or None
        full_name = str(item.get("full_name") or "").strip() or None
        depar_no = _safe_int_opt(item.get("depar_no"))
        hat_id = _safe_int_opt(item.get("hat_id"))
        if hat_id is not None and first_hat_id is None:
            first_hat_id = hat_id
        if dir_name and first_dir_name is None:
            first_dir_name = dir_name
        rows.append((vcode, hk, direction, dir_name, full_name, depar_no, hat_id, now))

    if not rows:
        return 0

    def _op(conn: sqlite3.Connection) -> None:
        with conn:
            conn.executemany(_UPSERT_VARIANT_SQL, rows)
            if first_hat_id is not None:
                conn.execute(
                    "UPDATE route_catalog SET hat_id = COALESCE(?, hat_id) WHERE hat_kodu = ?;",
                    (first_hat_id, hk),
                )

    _execute_with_reconnect(_op, write=True)

    global _mutation_gen  # noqa: PLW0603
    with _mem_lock:
        _mutation_gen += 1
        if first_hat_id is not None:
            _hat_id_by_route[hk] = first_hat_id
        if first_dir_name and hk not in _route_name_by_route:
            _route_name_by_route[hk] = first_dir_name
        for vcode, _, _, dir_name, _, _, _, _ in rows:
            vc_norm = _norm_code(vcode)
            if vc_norm and dir_name:
                _variant_direction_name[vc_norm] = dir_name
    return len(rows)


def get_route_variants(
    hat_kodu: str, *, max_age_seconds: float | None = None
) -> list[dict[str, Any]]:
    """Return cached route metadata variants for *hat_kodu*."""
    hk = _norm_code(hat_kodu)
    if not hk:
        return []

    def _op(conn: sqlite3.Connection) -> list[sqlite3.Row]:
        return conn.execute(
            """
            SELECT variant_code, hat_kodu, direction, direction_name, full_name,
                   depar_no, hat_id, updated_at
            FROM route_variants
            WHERE hat_kodu = ?
            ORDER BY direction ASC, COALESCE(depar_no, 0) ASC, variant_code ASC;
            """,
            (hk,),
        ).fetchall()

    rows = _execute_with_reconnect(_op, write=False)
    if not rows:
        return []
    if max_age_seconds is not None:
        latest = max(float(r["updated_at"]) for r in rows)
        if (time.time() - latest) > float(max_age_seconds):
            return []
    return [
        {
            "direction_name": str(r["direction_name"] or ""),
            "full_name": str(r["full_name"] or ""),
            "variant_code": str(r["variant_code"]),
            "direction": int(r["direction"]),
            "depar_no": int(r["depar_no"] or 0),
            "hat_id": r["hat_id"],
        }
        for r in rows
    ]


def upsert_route_stops(
    hat_kodu: str,
    stops: list[dict[str, Any]],
    *,
    updated_at: float | None = None,
) -> int:
    """Persist ordered route stops for *hat_kodu* and update O(1) RAM lookup tables."""
    hk = _norm_code(hat_kodu)
    if not hk or not stops:
        return 0
    now = time.time() if updated_at is None else float(updated_at)
    rows: list[
        tuple[
            str,
            str,
            str,
            int,
            str,
            str,
            float | None,
            float | None,
            str | None,
            int | None,
            float,
        ]
    ] = []
    mem_entries: list[
        tuple[str, str, str, int, str, str, float | None, float | None, int | None]
    ] = []

    for item in stops:
        variant_raw = str(item.get("variant_code") or item.get("route_code") or hk).strip()
        if not variant_raw:
            variant_raw = hk
        dir_norm = _norm_dir(item.get("direction") or item.get("direction_letter") or "G") or "G"
        seq = _safe_int_opt(item.get("sequence"))
        if seq is None:
            continue
        stop_code = str(item.get("stop_code") or "").strip()
        stop_name = str(item.get("stop_name") or "").strip()
        if not stop_code and not stop_name:
            continue
        lat = _safe_float_opt(
            item.get("latitude") if item.get("latitude") is not None else item.get("lat")
        )
        lon = _safe_float_opt(
            item.get("longitude") if item.get("longitude") is not None else item.get("lon")
        )
        district = str(item.get("district") or "").strip() or None
        durak_id = _safe_durak_id_opt(item.get("durak_id"))
        rows.append(
            (
                hk,
                variant_raw,
                dir_norm,
                seq,
                stop_code,
                stop_name,
                lat,
                lon,
                district,
                durak_id,
                now,
            )
        )
        mem_entries.append(
            (hk, _norm_code(variant_raw), dir_norm, seq, stop_code, stop_name, lat, lon, durak_id)
        )

    if not rows:
        return 0

    def _op(conn: sqlite3.Connection) -> None:
        with conn:
            conn.executemany(_UPSERT_STOP_SQL, rows)

    _execute_with_reconnect(_op, write=True)

    global _mutation_gen  # noqa: PLW0603
    with _mem_lock:
        _mutation_gen += 1
        touched_variants: dict[str, tuple[str, str]] = {}
        for h_n, v_n, d_n, seq, scode, sname, lat, lon, durak_id in mem_entries:
            _index_stop_in_memory(h_n, v_n, d_n, seq, scode, sname, lat, lon, durak_id)
            if v_n:
                touched_variants[v_n] = (h_n, d_n)
        if touched_variants:
            _refresh_variant_stop_seq_tuples(touched_variants)
    return len(rows)


def replace_route_data(
    hat_kodu: str,
    *,
    variants: list[dict[str, Any]] | None = None,
    stops: list[dict[str, Any]] | None = None,
    updated_at: float | None = None,
) -> tuple[int, int]:
    """Atomically replace persisted variants and/or stops for *hat_kodu* in one transaction.

    Only sections passed as non-empty validated lists are replaced, so an upstream failure
    in one source never wipes existing disk fallback rows. Obsolete variants/stops that
    disappeared upstream are purged from both SQLite and O(1) in-memory lookup mirrors.
    """
    hk = _norm_code(hat_kodu)
    if not hk:
        return (0, 0)

    now = time.time() if updated_at is None else float(updated_at)

    var_rows: list[tuple[str, str, int, str | None, str | None, int | None, int | None, float]] = []
    first_hat_id: int | None = None
    first_dir_name: str | None = None
    if variants:
        for item in variants:
            vcode = str(item.get("variant_code") or "").strip()
            if not vcode:
                continue
            direction = _safe_int_opt(item.get("direction"))
            if direction is None:
                direction = 0
            dir_name = str(item.get("direction_name") or "").strip() or None
            full_name = str(item.get("full_name") or "").strip() or None
            depar_no = _safe_int_opt(item.get("depar_no"))
            hat_id = _safe_int_opt(item.get("hat_id"))
            if hat_id is not None and first_hat_id is None:
                first_hat_id = hat_id
            if dir_name and first_dir_name is None:
                first_dir_name = dir_name
            var_rows.append((vcode, hk, direction, dir_name, full_name, depar_no, hat_id, now))

    stop_rows: list[
        tuple[
            str,
            str,
            str,
            int,
            str,
            str,
            float | None,
            float | None,
            str | None,
            int | None,
            float,
        ]
    ] = []
    mem_entries: list[
        tuple[str, str, str, int, str, str, float | None, float | None, int | None]
    ] = []
    if stops:
        has_null_coords = False
        for item in stops:
            variant_raw = str(item.get("variant_code") or item.get("route_code") or hk).strip()
            if not variant_raw:
                variant_raw = hk
            dir_norm = (
                _norm_dir(item.get("direction") or item.get("direction_letter") or "G") or "G"
            )
            seq = _safe_int_opt(item.get("sequence"))
            if seq is None:
                continue
            stop_code = str(item.get("stop_code") or "").strip()
            stop_name = str(item.get("stop_name") or "").strip()
            if not stop_code and not stop_name:
                continue
            lat = _safe_float_opt(
                item.get("latitude") if item.get("latitude") is not None else item.get("lat")
            )
            lon = _safe_float_opt(
                item.get("longitude") if item.get("longitude") is not None else item.get("lon")
            )
            if lat is None or lon is None:
                has_null_coords = True
            district = str(item.get("district") or "").strip() or None
            durak_id = _safe_durak_id_opt(item.get("durak_id"))
            stop_rows.append(
                (
                    hk,
                    variant_raw,
                    dir_norm,
                    seq,
                    stop_code,
                    stop_name,
                    lat,
                    lon,
                    district,
                    durak_id,
                    now,
                )
            )
            mem_entries.append(
                (
                    hk,
                    _norm_code(variant_raw),
                    dir_norm,
                    seq,
                    stop_code,
                    stop_name,
                    lat,
                    lon,
                    durak_id,
                )
            )
        if has_null_coords:
            stop_rows = []
            mem_entries = []

    if not var_rows and not stop_rows:
        return (0, 0)

    def _op(conn: sqlite3.Connection) -> tuple[set[str], set[str], set[int]]:
        old_stop_variants: set[str] = set()
        old_meta_variants: set[str] = set()
        old_durak_ids: set[int] = set()
        if stop_rows:
            for r in conn.execute(
                "SELECT DISTINCT variant_code, durak_id FROM route_stops WHERE hat_kodu = ?;",
                (hk,),
            ).fetchall():
                vc = _norm_code(r["variant_code"])
                if vc:
                    old_stop_variants.add(vc)
                did = _safe_durak_id_opt(r["durak_id"])
                if did is not None:
                    old_durak_ids.add(did)
        if var_rows:
            for r in conn.execute(
                "SELECT variant_code FROM route_variants WHERE hat_kodu = ?;", (hk,)
            ).fetchall():
                vc = _norm_code(r["variant_code"])
                if vc:
                    old_meta_variants.add(vc)

        with conn:
            if var_rows:
                conn.execute("DELETE FROM route_variants WHERE hat_kodu = ?;", (hk,))
                conn.executemany(_UPSERT_VARIANT_SQL, var_rows)
                if first_hat_id is not None:
                    conn.execute(
                        "UPDATE route_catalog SET hat_id = COALESCE(?, hat_id) WHERE hat_kodu = ?;",
                        (first_hat_id, hk),
                    )
            if stop_rows:
                conn.execute("DELETE FROM route_stops WHERE hat_kodu = ?;", (hk,))
                conn.executemany(_UPSERT_STOP_SQL, stop_rows)

        evict_durak_ids: set[int] = set()
        if stop_rows and old_durak_ids:
            new_durak_ids = {did for _, _, _, _, _, _, _, _, did in mem_entries if did is not None}
            removed_candidates = old_durak_ids - new_durak_ids
            if removed_candidates:
                placeholders = ",".join("?" for _ in removed_candidates)
                still_present = {
                    int(r["durak_id"])
                    for r in conn.execute(
                        f"SELECT DISTINCT durak_id FROM route_stops WHERE durak_id IN ({placeholders});",
                        tuple(removed_candidates),
                    ).fetchall()
                    if r["durak_id"] is not None
                }
                evict_durak_ids = removed_candidates - still_present
        return old_stop_variants, old_meta_variants, evict_durak_ids

    old_stop_variants, old_meta_variants, evict_durak_ids = _execute_with_reconnect(_op, write=True)

    global _mutation_gen  # noqa: PLW0603
    with _mem_lock:
        _mutation_gen += 1
        if var_rows:
            if first_hat_id is not None:
                _hat_id_by_route[hk] = first_hat_id
            if first_dir_name:
                _route_name_by_route[hk] = first_dir_name
            for old_vc in old_meta_variants:
                _variant_direction_name.pop(old_vc, None)
            for vcode, _, _, dir_name, _, _, _, _ in var_rows:
                vc_norm = _norm_code(vcode)
                if vc_norm and dir_name:
                    _variant_direction_name[vc_norm] = dir_name
        if stop_rows:
            for did in evict_durak_ids:
                _durak_id_stop_map.pop(did, None)
            new_variants = {v_n for _, v_n, _, _, _, _, _, _, _ in mem_entries if v_n}
            purge_variants = old_stop_variants | old_meta_variants | new_variants
            for k in [k for k in _variant_stop_map if k[0] in purge_variants]:
                _variant_stop_map.pop(k, None)
            for k in [k for k in _variant_dir_stop_map if k[0] in purge_variants]:
                _variant_dir_stop_map.pop(k, None)
            for k in [k for k in _variant_durak_seq_map if k[0] in purge_variants]:
                _variant_durak_seq_map.pop(k, None)
            for k in [k for k in _route_dir_stop_map if k[0] == hk]:
                _route_dir_stop_map.pop(k, None)
            for k in [k for k in _route_dir_canonical_keys if k[0] == hk]:
                _route_dir_canonical_keys.discard(k)
            for k in [k for k in _route_dir_durak_seq_map if k[0] == hk]:
                _route_dir_durak_seq_map.pop(k, None)
            for k in [k for k in _route_dir_durak_canonical_keys if k[0] == hk]:
                _route_dir_durak_canonical_keys.discard(k)
            for v_p in purge_variants:
                _variant_seq_codes.pop(v_p, None)
                _variant_stop_seq_tuples.pop(v_p, None)
            for k in [k for k in _canonical_dir_stop_seq_tuples if k[0] == hk]:
                _canonical_dir_stop_seq_tuples.pop(k, None)
            touched_variants: dict[str, tuple[str, str]] = {}
            for h_n, v_n, d_n, seq, scode, sname, lat, lon, durak_id in mem_entries:
                _index_stop_in_memory(h_n, v_n, d_n, seq, scode, sname, lat, lon, durak_id)
                if v_n:
                    touched_variants[v_n] = (h_n, d_n)
            if touched_variants:
                _refresh_variant_stop_seq_tuples(touched_variants)

    return (len(var_rows), len(stop_rows))


def get_route_stops(hat_kodu: str, *, max_age_seconds: float | None = None) -> list[dict[str, Any]]:
    """Return cached ordered stops for *hat_kodu* in RouteStop dict shape."""
    hk = _norm_code(hat_kodu)
    if not hk:
        return []

    def _op(conn: sqlite3.Connection) -> list[sqlite3.Row]:
        return conn.execute(
            """
            SELECT hat_kodu, variant_code, direction, sequence, stop_code, stop_name,
                   latitude, longitude, district, durak_id, updated_at
            FROM route_stops
            WHERE hat_kodu = ?
            ORDER BY direction ASC, variant_code ASC, sequence ASC;
            """,
            (hk,),
        ).fetchall()

    rows = _execute_with_reconnect(_op, write=False)
    if not rows:
        return []
    if max_age_seconds is not None:
        latest = max(float(r["updated_at"]) for r in rows)
        if (time.time() - latest) > float(max_age_seconds):
            return []
    with _mem_lock:
        if hk not in _routes_with_stops:
            touched_variants: dict[str, tuple[str, str]] = {}
            for r in rows:
                v_n = _norm_code(r["variant_code"])
                d_n = _norm_dir(r["direction"])
                _index_stop_in_memory(
                    hk,
                    v_n,
                    d_n,
                    int(r["sequence"]),
                    str(r["stop_code"] or "").strip(),
                    str(r["stop_name"] or "").strip(),
                    _safe_float_opt(r["latitude"]),
                    _safe_float_opt(r["longitude"]),
                    _safe_durak_id_opt(r["durak_id"]),
                )
                if v_n:
                    touched_variants[v_n] = (hk, d_n)
            if touched_variants:
                _refresh_variant_stop_seq_tuples(touched_variants)
    return [
        {
            "route_code": str(r["variant_code"]),
            "direction": str(r["direction"]),
            "sequence": int(r["sequence"]),
            "stop_code": str(r["stop_code"]),
            "stop_name": str(r["stop_name"]),
            "latitude": r["latitude"],
            "longitude": r["longitude"],
            "district": r["district"],
        }
        for r in rows
    ]


def get_route_updated_at(hat_kodu: str) -> float | None:
    """Return the most recent SQLite ``updated_at`` epoch for *hat_kodu*, or None."""
    hk = _norm_code(hat_kodu)
    if not hk:
        return None

    def _op(conn: sqlite3.Connection) -> float | None:
        timestamps: list[float] = []
        for sql in (
            "SELECT MAX(updated_at) FROM route_variants WHERE hat_kodu = ?;",
            "SELECT MAX(updated_at) FROM route_stops WHERE hat_kodu = ?;",
            "SELECT updated_at FROM route_catalog WHERE hat_kodu = ?;",
        ):
            row = conn.execute(sql, (hk,)).fetchone()
            if row is not None and row[0] is not None:
                timestamps.append(float(row[0]))
        return max(timestamps) if timestamps else None

    return _execute_with_reconnect(_op, write=False)


def get_next_route_to_warm(
    ttl_seconds: float,
    *,
    exclude: set[str] | None = None,
) -> str | None:
    """Pick 1 route from ``route_catalog`` missing or expired in variants/stops."""
    cutoff = time.time() - max(0.0, float(ttl_seconds))

    def _op(conn: sqlite3.Connection) -> list[sqlite3.Row]:
        return conn.execute(
            """
            SELECT c.hat_kodu
            FROM route_catalog c
            LEFT JOIN (
                SELECT hat_kodu, MAX(updated_at) AS max_u
                FROM route_variants
                GROUP BY hat_kodu
            ) rv ON rv.hat_kodu = c.hat_kodu
            LEFT JOIN (
                SELECT hat_kodu, MAX(updated_at) AS max_u
                FROM route_stops
                GROUP BY hat_kodu
            ) rs ON rs.hat_kodu = c.hat_kodu
            WHERE rv.max_u IS NULL OR rv.max_u < ?
               OR rs.max_u IS NULL OR rs.max_u < ?
            ORDER BY COALESCE(rv.max_u, 0) ASC, COALESCE(rs.max_u, 0) ASC, c.hat_kodu ASC
            LIMIT 50;
            """,
            (cutoff, cutoff),
        ).fetchall()

    rows = _execute_with_reconnect(_op, write=False)
    excluded = exclude or set()
    for row in rows:
        hk = str(row["hat_kodu"])
        if hk not in excluded:
            return hk
    return None


# ---------------------------------------------------------------------------
# Ultra-conservative idle background trickle warmer
# ---------------------------------------------------------------------------


async def _sleep_or_stop(seconds: float, stop_event: asyncio.Event | None) -> bool:
    """Sleep *seconds* or return True early if *stop_event* is set."""
    delay = max(0.0, float(seconds))
    if stop_event is None:
        await asyncio.sleep(delay)
        return False
    if stop_event.is_set():
        return True
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=delay)
        return True
    except TimeoutError:
        return stop_event.is_set()


def _is_upstream_block_error(exc: BaseException) -> bool:
    from app.services import ntcapi_client  # noqa: PLC0415

    if ntcapi_client.get_governor_status().get("cooldown_active"):
        return True
    rate_limit_cls = getattr(ntcapi_client, "NtcApiRateLimitError", None)
    if rate_limit_cls is not None and isinstance(exc, rate_limit_cls):
        return True
    if type(exc).__name__ == "NtcApiRateLimitError":
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("429", "403", "blocked", "cooldown", "rate limit"))


async def route_trickle_loop(stop_event: asyncio.Event | None = None) -> None:
    """Ultra-conservative idle warmer for ``data/routes.db``.

    Sleeps a random jitter interval (default 240-420s), checks that the ntcapi
    governor is quiet (``in_window_requests <= 2`` and ``not cooldown_active``),
    warms at most 1 missing/expired route's metadata + stops, and sleeps 6 hours
    immediately upon any 429/403 / rate-limit / cooldown signal.
    """
    if not settings.enable_route_cache_trickle:
        return

    from app.deps import get_session  # noqa: PLC0415
    from app.services import normalizers, ntcapi_client  # noqa: PLC0415
    from app.services.iett_client import IettClient  # noqa: PLC0415

    while stop_event is None or not stop_event.is_set():
        min_s = max(0.0, float(settings.route_cache_trickle_min_seconds))
        max_s = max(min_s, float(settings.route_cache_trickle_max_seconds))
        jitter_s = random.uniform(min_s, max_s)
        if await _sleep_or_stop(jitter_s, stop_event):
            return

        if not settings.enable_route_cache_trickle:
            return

        gov = ntcapi_client.get_governor_status()
        if gov.get("cooldown_active"):
            block_s = max(1.0, float(settings.route_cache_trickle_block_sleep_seconds))
            logger.info("route_trickle: ntcapi cooldown active; sleeping %.0fs", block_s)
            if await _sleep_or_stop(block_s, stop_event):
                return
            continue

        if int(gov.get("in_window_requests", 0)) > 2:
            continue

        try:
            session = get_session()
            cat_count = await asyncio.to_thread(get_catalog_count)
            if cat_count == 0:
                client = IettClient(session)
                items = await client.get_all_routes()
                if items:
                    await asyncio.to_thread(upsert_catalog, [r.model_dump() for r in items])
                if ntcapi_client.get_governor_status().get("cooldown_active"):
                    block_s = max(1.0, float(settings.route_cache_trickle_block_sleep_seconds))
                    if await _sleep_or_stop(block_s, stop_event):
                        return
                    continue

            now_mono = time.monotonic()
            with _mem_lock:
                expired_attempts = [
                    k
                    for k, ts in _trickle_attempted.items()
                    if (now_mono - ts) >= _TRICKLE_ATTEMPT_COOLDOWN_S
                ]
                for k in expired_attempts:
                    _trickle_attempted.pop(k, None)
                recent_exclude = set(_trickle_attempted.keys())

            target_route = await asyncio.to_thread(
                get_next_route_to_warm,
                float(settings.route_cache_ttl_seconds),
                exclude=recent_exclude,
            )
            if not target_route:
                continue

            with _mem_lock:
                if len(_trickle_attempted) >= 2000:
                    _trickle_attempted.clear()
                _trickle_attempted[target_route] = now_mono

            raw_meta = await ntcapi_client.get_route_metadata(target_route, session)
            if raw_meta:
                await asyncio.to_thread(upsert_route_variants, target_route, raw_meta)

            if ntcapi_client.get_governor_status().get("cooldown_active"):
                block_s = max(1.0, float(settings.route_cache_trickle_block_sleep_seconds))
                if await _sleep_or_stop(block_s, stop_event):
                    return
                continue

            raw_g = await ntcapi_client.get_route_stops(target_route, "G", session)
            raw_d = await ntcapi_client.get_route_stops(target_route, "D", session)
            canonical = [
                normalizers.route_stops.from_ntcapi_route_processed(r) for r in raw_g + raw_d
            ]
            dumped = [
                {
                    "route_code": c.get("route_code") or target_route,
                    "direction": c.get("direction") or "G",
                    "sequence": c.get("sequence") or 0,
                    "stop_code": c.get("stop_code") or "",
                    "stop_name": c.get("stop_name") or "",
                    "latitude": c.get("lat"),
                    "longitude": c.get("lon"),
                    "district": c.get("district"),
                    "durak_id": c.get("durak_id"),
                }
                for c in canonical
                if c.get("stop_code")
            ]
            if dumped and not any(
                s.get("latitude") is None or s.get("longitude") is None for s in dumped
            ):
                await asyncio.to_thread(upsert_route_stops, target_route, dumped)
            logger.debug("route_trickle: warmed route %s (%d stops)", target_route, len(dumped))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if _is_upstream_block_error(exc):
                block_s = max(1.0, float(settings.route_cache_trickle_block_sleep_seconds))
                logger.warning(
                    "route_trickle: upstream block/rate-limit detected (%s); sleeping %.0fs",
                    exc,
                    block_s,
                )
                if await _sleep_or_stop(block_s, stop_event):
                    return
            else:
                logger.debug("route_trickle: iteration skipped due to error: %s", exc)
