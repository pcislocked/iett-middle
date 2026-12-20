"""Shared FastAPI dependencies and in-memory stores.

Import from here, never from main.py, to avoid circular imports.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections import deque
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

from app.models.stop import NearbyStop
from app.services.normalizers.plate import normalize_plate
from app.utils.search_normalize import compact_key, extract_search_keys, score_match, tokenize

logger = logging.getLogger(__name__)


def get_real_ip(request: Request) -> str:
    """Extract real client IP from headers.

    WARNING: This assumes the app is fronted by a trusted proxy (like Cloudflare or Nginx)
    that sanitizes and overrides CF-Connecting-IP/X-Forwarded-For headers. If exposed
    directly to the public internet, this is vulnerable to client-side IP spoofing.
    """
    if cf_ip := request.headers.get("CF-Connecting-IP"):
        return cf_ip.split(",")[0].strip()
    if xfwd := request.headers.get("X-Forwarded-For"):
        return xfwd.split(",")[0].strip()
    return request.client.host if request.client else "127.0.0.1"


limiter = Limiter(key_func=get_real_ip, default_limits=["120/minute"])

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
_fleet_update_gen: int = 0
_full_snapshot_gen: int = 0
_kapino_update_gen: dict[str, int] = {}


_known_plate_mappings: dict[str, str] = {}


def get_fleet_generation() -> int:
    """Return the current monotonic fleet update generation counter."""
    return _fleet_update_gen


def clear_fleet_store() -> None:
    """Clear all in-memory fleet state (used for test teardown)."""
    global _fleet_updated_at, _fleet_updated_at_mono, _fleet_update_gen, _full_snapshot_gen
    _fleet_updated_at = _fleet_updated_at_mono = None
    _fleet_update_gen = 0
    _full_snapshot_gen = 0
    _fleet.clear()
    _clean_fleet.clear()
    _plate_fleet.clear()
    _trail.clear()
    _kapino_last_route.clear()
    _kapino_updated_at.clear()
    _kapino_update_gen.clear()
    _known_plate_mappings.clear()


def get_fleet_snapshot() -> list[dict[str, Any]]:
    """Return current fleet as a list of dicts (thread-safe read)."""
    return list(_fleet.values())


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
                if bus:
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

            veh = await asyncio.to_thread(vehicle_cache.get_vehicle, clean_q)
            if veh:
                canonical_clean = veh.get("clean_kapino")
                if canonical_clean:
                    for b in snapshot:
                        k = str(b.get("kapino") or "")
                        if re.sub(r"[^A-Z0-9]", "", k.upper()) == canonical_clean:
                            return b, b.get("kapino")
        except Exception:
            pass
        return None, None

    bus = _clean_fleet.get(clean_q) or _plate_fleet.get(clean_q)
    if bus:
        return bus, bus.get("kapino")

    try:
        from app.services import vehicle_cache

        veh = await asyncio.to_thread(vehicle_cache.get_vehicle, clean_q)
        if veh:
            canonical_clean = veh.get("clean_kapino")
            if canonical_clean:
                bus = _clean_fleet.get(canonical_clean)
                if bus:
                    return bus, bus.get("kapino")
    except Exception:
        pass

    return None, None


def get_trail(kapino: str) -> list[dict[str, Any]]:
    return list(_trail.get(kapino, deque()))


def get_fleet_updated_at() -> datetime | None:
    return _fleet_updated_at


def get_buses_by_route(hat_kodu: str) -> list[dict[str, Any]]:
    """Return all fleet buses whose route_code matches hat_kodu (case-insensitive, prefix-tolerant)."""
    upper = hat_kodu.upper()
    result = []
    for b in get_fleet_snapshot():
        rc = (b.get("route_code") or "").upper().strip()
        if not rc:
            continue
        # exact match OR variant suffixes like "14M_D", "14M_G", "14M D"
        if rc == upper or rc.startswith(upper + "_") or rc.startswith(upper + " "):
            result.append(b)
    return result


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
    p = _fleet.get(kapino, {}).get("plate")
    if p:
        return p

    clean_k = re.sub(r"[^A-Z0-9]", "", kapino.upper())
    if clean_k:
        bus = _clean_fleet.get(clean_k)
        if bus and bus.get("plate"):
            return bus["plate"]

        if clean_k in _known_plate_mappings:
            return _known_plate_mappings[clean_k]

        from app.services import vehicle_cache  # noqa: PLC0415

        veh = vehicle_cache.get_vehicle(clean_k)
        if veh and veh.get("plate"):
            return veh["plate"]

    return None


async def get_plate_by_kapino_async(kapino: str) -> str | None:
    """Non-blocking variant of get_plate_by_kapino that offloads SQLite cache misses via asyncio.to_thread."""
    if not kapino:
        return None
    p = _fleet.get(kapino, {}).get("plate")
    if p:
        return p

    clean_k = re.sub(r"[^A-Z0-9]", "", kapino.upper())
    if clean_k:
        bus = _clean_fleet.get(clean_k)
        if bus and bus.get("plate"):
            return bus["plate"]

        if clean_k in _known_plate_mappings:
            return _known_plate_mappings[clean_k]

        from app.services import vehicle_cache  # noqa: PLC0415

        veh = await asyncio.to_thread(vehicle_cache.get_vehicle, clean_k)
        if veh and veh.get("plate"):
            return veh["plate"]

    return None


_MAX_KNOWN_PLATE_MAPPINGS = 20_000


def record_plate_mapping(kapino: str, plate: str) -> None:
    """Record a known kapino <-> plate pair into in-memory fleet and persistent cache."""
    if not kapino or not plate:
        return
    norm_p = normalize_plate(plate) or plate.strip()
    clean_k = re.sub(r"[^A-Z0-9]", "", kapino.upper())
    clean_p = re.sub(r"[^A-Z0-9]", "", norm_p.upper())
    if not clean_k or not clean_p:
        return

    if (
        len(_known_plate_mappings) >= _MAX_KNOWN_PLATE_MAPPINGS
        and clean_k not in _known_plate_mappings
    ):
        # Evict oldest 10% insertion-ordered entries to guarantee bounded memory
        for old_k in list(_known_plate_mappings.keys())[: _MAX_KNOWN_PLATE_MAPPINGS // 10]:
            _known_plate_mappings.pop(old_k, None)

    _known_plate_mappings[clean_k] = norm_p

    # Only mutate in-memory fleet dicts if the bus is already present with valid coordinates;
    # never insert coordinate-less partial dicts into _fleet (which would break BusPosition validation).
    if clean_k in _clean_fleet:
        _clean_fleet[clean_k]["plate"] = norm_p
        _plate_fleet[clean_p] = _clean_fleet[clean_k]

    if kapino in _fleet:
        _fleet[kapino]["plate"] = norm_p
        if clean_k not in _clean_fleet:
            _clean_fleet[clean_k] = _fleet[kapino]
            _plate_fleet[clean_p] = _fleet[kapino]

    try:
        from app.services import vehicle_cache  # noqa: PLC0415

        try:
            loop = asyncio.get_running_loop()
            loop.run_in_executor(
                None,
                vehicle_cache.upsert_vehicle,
                kapino,
                norm_p,
            )
        except RuntimeError:
            vehicle_cache.upsert_vehicle(door_number=kapino, plate=norm_p)
    except Exception as exc:
        logger.debug("Failed to persist plate mapping to sqlite: %s", exc)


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


def _parse_tz_offset(tz_str: str | None) -> timezone | Any:
    if not tz_str:
        return _ISTANBUL_TZ
    if tz_str == "Z":
        return UTC
    sign = 1 if tz_str[0] == "+" else -1
    digits = tz_str[1:].replace(":", "")
    hours = int(digits[:2])
    mins = int(digits[2:4])
    return timezone(timedelta(minutes=sign * (hours * 60 + mins)))


def _parse_observation_ts(raw: Any) -> tuple[str, float] | None:
    """Parse an IETT observation timestamp into ('epoch', utc_seconds) or ('tod', istanbul_tod_seconds)."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None

    # 1. Full ISO-8601 date+time strings (e.g. 2026-12-20T14:58:23+0000, 2026-12-20 17:58:00+03:00)
    if len(s) >= 10 and s[4:5] == "-" and s[7:8] == "-":
        try:
            iso = s.replace("Z", "+00:00") if s.endswith("Z") else s
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_ISTANBUL_TZ)
            return ("epoch", dt.timestamp())
        except ValueError:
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
                hh, mm, ss = int(m.group(4)), int(m.group(5)), int(m.group(6) or 0)
                frac = float(f"0.{m.group(7)}") if m.group(7) else 0.0
                tz = _parse_tz_offset(m.group(8))
                dt = datetime(year, month, day, hh, mm, ss, tzinfo=tz)
                return ("epoch", dt.timestamp() + frac)
            except ValueError:
                return None

    # 3. Time-only strings (optionally carrying a timezone offset such as 14:58:23+0000)
    m_tod = _TIME_ONLY_RE.match(s)
    if m_tod:
        hh, mm, ss = int(m_tod.group(1)), int(m_tod.group(2)), int(m_tod.group(3) or 0)
        if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
            return None
        frac = float(f"0.{m_tod.group(4)}") if m_tod.group(4) else 0.0
        secs = hh * 3600.0 + mm * 60.0 + ss + frac
        tz_str = m_tod.group(5)
        if tz_str:
            tz = _parse_tz_offset(tz_str)
            offset = tz.utcoffset(datetime(2026, 1, 1))
            offset_sec = offset.total_seconds() if offset is not None else 0.0
            # Normalize into Istanbul (UTC+3) wall-clock seconds for consistent comparison
            secs = (secs - offset_sec + 3 * 3600.0) % 86400.0
        return ("tod", secs)

    return None


def _is_strictly_older_observation(candidate_ts: Any, current_ts: Any) -> bool:
    """Return True if candidate_ts is strictly older than current_ts across dates, offsets, and midnight rollover."""
    cand = _parse_observation_ts(candidate_ts)
    cur = _parse_observation_ts(current_ts)
    if cand is None or cur is None:
        return False

    c_kind, c_val = cand
    cur_kind, cur_val = cur

    if c_kind == "epoch" and cur_kind == "epoch":
        return c_val < cur_val

    # Convert epoch side to Istanbul time-of-day seconds when comparing against time-only strings
    if c_kind == "epoch":
        dt_c = datetime.fromtimestamp(c_val, tz=_ISTANBUL_TZ)
        c_tod = dt_c.hour * 3600.0 + dt_c.minute * 60.0 + dt_c.second + dt_c.microsecond / 1e6
    else:
        c_tod = c_val

    if cur_kind == "epoch":
        dt_cur = datetime.fromtimestamp(cur_val, tz=_ISTANBUL_TZ)
        cur_tod = (
            dt_cur.hour * 3600.0 + dt_cur.minute * 60.0 + dt_cur.second + dt_cur.microsecond / 1e6
        )
    else:
        cur_tod = cur_val

    # Circular signed difference handling midnight rollover explicitly (12h half-circle):
    # e.g. cur=00:01 (60s), cand=23:59 (86340s) -> delta = 120s in (0, 43200) -> candidate IS older.
    # e.g. cur=23:59 (86340s), cand=00:01 (60s) -> delta = 86280s -> candidate is NEWER (False).
    delta = (cur_tod - c_tod) % 86400.0
    return 0.0 < delta < 12 * 3600.0


def reconcile_partial_fleet_buses(
    buses: list[BusPosition],
    expected_gen: int,
) -> list[BusPosition]:
    """Project route-bus observations against the latest accepted in-memory fleet state.

    Ensures route responses stay consistent with accepted observations when a newer full
    snapshot updated or removed a vehicle while async plate enrichment was in flight.
    """
    from app.models.bus import BusPosition as BusPositionModel  # noqa: PLC0415

    result_by_kapino: dict[str, BusPosition] = {}
    for b in buses:
        k = b.kapino
        cur = _fleet.get(k)
        if cur is None:
            if _full_snapshot_gen > expected_gen:
                # Omitted by a newer full snapshot -> do not return removed bus
                continue
            result_by_kapino[k] = b
            continue
        result_by_kapino[k] = BusPositionModel.model_validate(cur)
    return list(result_by_kapino.values())


def update_fleet(
    buses: list[BusPosition],
    is_full_snapshot: bool = True,
    *,
    expected_gen: int | None = None,
) -> None:  # noqa: C901
    """Called by the background poller or route enrichment. Updates fleet dict and trail deques."""
    global _fleet_updated_at, _fleet_updated_at_mono, _fleet_update_gen, _full_snapshot_gen  # noqa: PLW0603
    from app.config import settings  # noqa: PLC0415

    # Max trail entries = (trail_minutes * 60) / poll_interval, rounded up
    max_entries = max(
        2,
        int(settings.fleet_trail_minutes * 60 / settings.fleet_poll_interval) + 1,
    )

    _fleet_update_gen += 1
    current_gen = _fleet_update_gen
    accepted_plate_updates: list[tuple[str, str]] = []

    for b in buses:
        k = b.kapino
        prev = _fleet.get(k)

        # Prevent delayed non-full enrichment (e.g. waiting on async plate lookup) from
        # resurrecting vehicles removed by a newer full snapshot or overwriting newer observations.
        if not is_full_snapshot:
            if prev is None and expected_gen is not None and _full_snapshot_gen > expected_gen:
                continue
            if prev is not None:
                prev_gen = _kapino_update_gen.get(k, 0)
                # Distinguish competing generations from multiple records for the same bus within this batch
                superseded_by_gen = (
                    expected_gen is not None
                    and prev_gen > expected_gen
                    and prev_gen != current_gen
                )
                older_ts = _is_strictly_older_observation(b.last_seen, prev.get("last_seen"))
                if superseded_by_gen or older_ts:
                    if b.plate and not prev.get("plate"):
                        prev["plate"] = b.plate
                        accepted_plate_updates.append((k, b.plate))
                    continue

        prev_lat = prev.get("latitude") if prev is not None else None
        prev_lon = prev.get("longitude") if prev is not None else None
        # Append previous position to trail when bus actually moved
        if (
            prev is not None
            and prev_lat is not None
            and prev_lon is not None
            and (prev_lat != b.latitude or prev_lon != b.longitude)
        ):
            if k not in _trail:
                _trail[k] = deque(maxlen=max_entries)
            _trail[k].append(
                {
                    "lat": prev_lat,
                    "lon": prev_lon,
                    "ts": prev.get("last_seen", ""),
                }
            )
        elif k not in _trail:
            _trail[k] = deque(maxlen=max_entries)
        dumped = b.model_dump()
        if prev is not None:
            if not dumped.get("plate") and prev.get("plate"):
                dumped["plate"] = prev["plate"]
            if not is_full_snapshot:
                for field in (
                    "speed",
                    "operator",
                    "route_name",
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
        _fleet[k] = dumped
        _kapino_update_gen[k] = current_gen
        if dumped.get("plate"):
            accepted_plate_updates.append((k, str(dumped["plate"])))
        # Persist last known route even when bus later goes offline / parks
        if b.route_code:
            _kapino_last_route[k.upper()] = b.route_code.strip().upper()

        _kapino_updated_at[k] = time.monotonic()

    # Evict buses not seen in 24 hours (86400 seconds)
    now = time.monotonic()
    expired = [k for k, ts in _kapino_updated_at.items() if now - ts > 86400]
    for k in expired:
        _kapino_updated_at.pop(k, None)
        _kapino_update_gen.pop(k, None)
        _fleet.pop(k, None)
        _trail.pop(k, None)
        _kapino_last_route.pop(k.upper(), None)
        clean_exp = re.sub(r"[^A-Z0-9]", "", k.upper())
        if clean_exp:
            _known_plate_mappings.pop(clean_exp, None)

    if is_full_snapshot:
        current_kapinos = {b.kapino for b in buses}
        for k in list(_fleet.keys()):
            if k not in current_kapinos:
                _fleet.pop(k, None)

        _full_snapshot_gen = current_gen
        _fleet_updated_at = datetime.now(UTC)
        _fleet_updated_at_mono = now

    # Rebuild O(1) clean lookup dictionaries
    new_clean_fleet: dict[str, dict[str, Any]] = {}
    new_plate_fleet: dict[str, dict[str, Any]] = {}
    for k, b_dict in _fleet.items():
        clean_k = re.sub(r"[^A-Z0-9]", "", k.upper())
        if clean_k:
            new_clean_fleet[clean_k] = b_dict
        pl = b_dict.get("plate")
        if pl:
            clean_pl = re.sub(r"[^A-Z0-9]", "", str(pl).upper())
            if clean_pl:
                new_plate_fleet[clean_pl] = b_dict

    # Mutate in place so callers importing _clean_fleet by reference see live updates.
    _clean_fleet.clear()
    _clean_fleet.update(new_clean_fleet)
    _plate_fleet.clear()
    _plate_fleet.update(new_plate_fleet)

    # Populate persistent vehicle cache ONLY with accepted kapino <-> plate mappings
    new_pairs: list[dict[str, Any]] = []
    for k, raw_plate in accepted_plate_updates:
        if not raw_plate:
            continue
        clean_k = re.sub(r"[^A-Z0-9]", "", k.upper())
        clean_p = re.sub(r"[^A-Z0-9]", "", raw_plate.upper())
        norm_p = normalize_plate(raw_plate) or raw_plate
        if clean_k and clean_p and _known_plate_mappings.get(clean_k) != norm_p:
            _known_plate_mappings[clean_k] = norm_p
            new_pairs.append({"door_number": k, "plate": norm_p})

    if new_pairs:
        from app.services import vehicle_cache  # noqa: PLC0415

        try:
            loop = asyncio.get_running_loop()
            loop.run_in_executor(None, vehicle_cache.upsert_vehicles_batch, new_pairs)
        except RuntimeError:
            vehicle_cache.upsert_vehicles_batch(new_pairs)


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


def clear_stop_store() -> None:
    """Clear in-memory stop state (used for test teardown)."""
    global _stop_index_updated_at, _full_stop_catalog_loaded  # noqa: PLW0603
    _stop_index.clear()
    _stop_by_code.clear()
    _stop_search_entries.clear()
    _stop_index_updated_at = None
    _full_stop_catalog_loaded = False


def record_stops_batch(items: list[dict[str, Any]], persist: bool = True) -> None:
    """Record discovered stops into in-memory store and persist asynchronously to SQLite stop cache."""
    global _stop_index_updated_at  # noqa: PLW0603
    if not items:
        return

    cleaned_items: list[dict[str, Any]] = []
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

        district = item.get("district") or item.get("ilce")
        direction = item.get("direction")
        if direction and str(direction).strip().upper() in ("G", "D"):
            direction = None

        fiziki = item.get("fiziki_durum")
        akilli = item.get("akilli_durak")
        durak_tipi = item.get("durak_tipi")
        engelli = item.get("engelli_kullanim")

        cleaned = {
            "stop_code": code,
            "stop_name": name,
            "latitude": float(lat) if lat is not None else None,
            "longitude": float(lon) if lon is not None else None,
            "district": str(district).strip() if district else None,
            "direction": str(direction).strip() if direction else None,
            "fiziki_durum": str(fiziki).strip() if fiziki else None,
            "akilli_durak": akilli if isinstance(akilli, bool) else None,
            "durak_tipi": str(durak_tipi).strip() if durak_tipi else None,
            "engelli_kullanim": str(engelli).strip() if engelli else None,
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
            from app.services import stop_cache  # noqa: PLC0415

            try:
                loop = asyncio.get_running_loop()
                loop.run_in_executor(None, stop_cache.upsert_stops_batch, items_to_persist)
            except RuntimeError:
                stop_cache.upsert_stops_batch(items_to_persist)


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
