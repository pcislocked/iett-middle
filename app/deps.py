"""Shared FastAPI dependencies and in-memory stores.

Import from here, never from main.py, to avoid circular imports.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import re
import time
from collections import OrderedDict, deque
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import aiohttp

if TYPE_CHECKING:
    from app.models.bus import BusPosition
from fastapi import Request
from slowapi import Limiter

from app.config import settings
from app.models.stop import NearbyStop
from app.services.normalizers.plate import normalize_plate
from app.utils.search_normalize import compact_key, extract_search_keys, score_match, tokenize

logger = logging.getLogger(__name__)


def _peer_in_networks(
    host: str | None, networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
) -> bool:
    if not host or "%" in host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(addr in net for net in networks)


def _is_trusted_proxy_peer(host: str | None) -> bool:
    if host == "testclient":
        return not settings.trusted_proxy_ips.strip()
    return _peer_in_networks(host, settings.effective_trusted_proxy_networks)


def is_trusted_pwa_proxy_peer(host: str | None) -> bool:
    if not settings.trusted_pwa_proxy_ips.strip():
        return _is_trusted_proxy_peer(host)
    return _peer_in_networks(host, settings.effective_trusted_pwa_proxy_networks)


def get_real_ip(request: Request) -> str:
    """Only accept a single CF address or the original client address from XFF."""
    peer_host = request.client.host if request.client else None
    if _is_trusted_proxy_peer(peer_host):
        for candidate in (
            request.headers.get("CF-Connecting-IP", ""),
            request.headers.get("X-Forwarded-For", "").partition(",")[0],
        ):
            if candidate and "%" not in candidate:
                try:
                    return str(ipaddress.ip_address(candidate.strip()))
                except ValueError:
                    continue
    return peer_host or "unknown"


get_trusted_client_ip = get_real_ip


def get_client_country(request: Request) -> str:
    if _is_trusted_proxy_peer(request.client.host if request.client else None):
        country = request.headers.get("CF-IPCountry", "").strip()
        if re.fullmatch("[a-zA-Z]{2}", country) and country.upper() != "XX":
            return country.upper()
    return "UNKNOWN"


def get_rate_limit_key(request: Request) -> str:
    key = getattr(request.state, "rate_limit_key", None)
    return key if isinstance(key, str) and key.strip() else get_real_ip(request)


# Parameterized endpoints share one bucket per principal or anonymous IP.
limiter = Limiter(key_func=get_rate_limit_key, default_limits=["1200/minute"], key_style="endpoint")

_MAX_TRACKED_CARDINALITY_IPS = 4096
_route_buses_cardinality: OrderedDict[str, dict[str, float]] = OrderedDict()
_route_buses_principal_cardinality: OrderedDict[str, dict[str, float]] = OrderedDict()


def reset_route_cardinality_tracker() -> None:
    _route_buses_cardinality.clear()
    _route_buses_principal_cardinality.clear()


def check_routes_cardinality(
    key: str,
    routes: Sequence[str],
    *,
    limit: int | None = None,
    window_seconds: float | None = None,
) -> bool:
    """Atomically admit all *routes* for *key* within the sliding distinct-route window."""
    if limit is None:
        limit = settings.route_buses_distinct_limit
    window = (
        settings.route_buses_distinct_window_seconds if window_seconds is None else window_seconds
    )
    unique_routes = tuple(dict.fromkeys(r for r in routes if r))
    if limit <= 0 or window <= 0 or not unique_routes:
        return True

    tracker = (
        _route_buses_principal_cardinality
        if key.startswith(("key:", "grace:"))
        else _route_buses_cardinality
    )
    now = time.monotonic()
    if key not in tracker:
        if len(tracker) >= _MAX_TRACKED_CARDINALITY_IPS:
            tracker.popitem(last=False)
        tracker[key] = {}
    seen = tracker[key]
    tracker.move_to_end(key)
    for code in [code for code, ts in seen.items() if now - ts >= window]:
        del seen[code]
    unseen = [code for code in unique_routes if code not in seen]
    if len(seen) + len(unseen) > limit:
        return False
    for code in unique_routes:
        seen[code] = now
    return True


def check_route_buses_cardinality(
    key: str, hat_kodu: str, *, limit: int | None = None, window_seconds: float | None = None
) -> bool:
    """Track a sliding window of distinct routes, isolating principals from IP churn."""
    return check_routes_cardinality(key, (hat_kodu,), limit=limit, window_seconds=window_seconds)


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
_route_name_cache: dict[str, str] = {}
_last_fleet_eviction_mono: float = 0.0


_known_plate_mappings: dict[str, str] = {}


def clear_fleet_store() -> None:
    """Clear all in-memory fleet state (used for test teardown)."""
    global _fleet_updated_at, _fleet_updated_at_mono, _last_fleet_eviction_mono
    _fleet_updated_at = _fleet_updated_at_mono = None
    _last_fleet_eviction_mono = 0.0
    _fleet.clear()
    _clean_fleet.clear()
    _plate_fleet.clear()
    _trail.clear()
    _kapino_last_route.clear()
    _kapino_updated_at.clear()
    _route_name_cache.clear()
    _known_plate_mappings.clear()


def get_route_name_in_memory(route_code: str) -> str | None:
    """O(1) lookup of a cached route display name learned from fleet updates."""
    if not route_code:
        return None
    return _route_name_cache.get(route_code.strip().upper())


def update_route_name_in_memory(route_code: str, name: str | None) -> None:
    """Update or clear a route's in-memory display name mirror."""
    if not route_code:
        return
    key = route_code.strip().upper()
    cleaned = name.strip() if isinstance(name, str) else ""
    if cleaned:
        if len(_route_name_cache) < 5000 or key in _route_name_cache:
            _route_name_cache[key] = cleaned
    else:
        _route_name_cache.pop(key, None)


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

        # Check persistent cache via non-blocking O(1) memory mirror
        try:
            from app.services import vehicle_cache

            veh = vehicle_cache.get_vehicle_fast(clean_q)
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

    # Check persistent cache via non-blocking O(1) memory mirror
    try:
        from app.services import vehicle_cache

        veh = vehicle_cache.get_vehicle_fast(clean_q)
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

        veh = vehicle_cache.get_vehicle_fast(clean_k)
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


_ISTANBUL_TZ = timezone(timedelta(hours=3))


def _parse_last_seen_epoch(
    raw: Any, *, anchor_epoch: float | None = None
) -> tuple[float | None, bool]:
    """Parse an IETT bus `last_seen` timestamp into `(utc_epoch, is_time_only)`.

    Time-only strings ("HH:MM:SS" / "HH:MM") represent live observations that cannot
    originate hours in the future: we select the latest Istanbul calendar-day candidate
    `<= anchor_epoch + 300s` (5-min clock-skew margin), handling both 23:59 <-> 00:01
    midnight rollovers and >12h FiloDurum outages cleanly.
    """
    if not raw or not isinstance(raw, str):
        return None, False
    s = raw.strip()
    if not s:
        return None, False
    if len(s) <= 8 and ":" in s and "-" not in s and "/" not in s:
        parts = s.split(":")
        try:
            hh = int(parts[0])
            mm = int(parts[1])
            ss = int(parts[2]) if len(parts) >= 3 else 0
            anchor = anchor_epoch if anchor_epoch is not None else time.time()
            anchor_dt = datetime.fromtimestamp(anchor, _ISTANBUL_TZ)
            base_day = anchor_dt.replace(hour=hh, minute=mm, second=ss, microsecond=0)
            candidates = (
                base_day - timedelta(days=1),
                base_day,
                base_day + timedelta(days=1),
            )
            not_future = [dt for dt in candidates if dt.timestamp() <= anchor + 300.0]
            best = max(not_future, key=lambda dt: dt.timestamp()) if not_future else candidates[0]
            return best.timestamp(), True
        except (ValueError, IndexError):
            return None, False
    try:
        dt = datetime.fromisoformat(s.replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_ISTANBUL_TZ)
        return dt.timestamp(), False
    except ValueError:
        return None, False


def _is_partial_observation_stale(prev_last_seen: Any, incoming_last_seen: Any) -> bool:
    """Return True if a partial update must NOT overwrite *prev*'s coordinates/movement.

    - Explicitly dated timestamps are compared strictly (any older timestamp is rejected, even >12h).
    - Time-only timestamps are anchored to `max(time.time(), prev_ts)` (not >5 min in future) so
      both midnight rollovers (23:59 vs 00:01) and live YBS updates during >12h FiloDurum outages
      resolve to the right Istanbul calendar day.
    - Unverifiable/missing incoming timestamps cannot overwrite a timestamped existing position.
    """
    prev_ts, _ = _parse_last_seen_epoch(prev_last_seen)
    if prev_ts is None:
        return False
    anchor = max(time.time(), prev_ts)
    incoming_ts, _ = _parse_last_seen_epoch(incoming_last_seen, anchor_epoch=anchor)
    if incoming_ts is None:
        # Unverifiable partial observation: metadata enrichment only, never overwrite position.
        return True
    return incoming_ts < prev_ts


_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]")

_PreparedFleetItem = tuple[
    str,  # kapino
    str,  # kapino_upper
    str,  # clean_kapino
    dict[str, Any],  # dumped BusPosition dict
    float,  # latitude
    float,  # longitude
    str | None,  # route_code
    str | None,  # raw_plate
    str | None,  # norm_plate
    str,  # clean_plate
]


def _clean_alnum(raw: str) -> str:
    """Fast ASCII A-Z0-9 key normalizer avoiding regex overhead for already-clean strings."""
    upper = raw.upper()
    if upper.isalnum() and upper.isascii():
        return upper
    return _NON_ALNUM_RE.sub("", upper)


def _prepare_fleet_batch(buses: list[BusPosition]) -> list[_PreparedFleetItem]:
    """CPU-bound snapshot preparation safe to run in a worker thread (touches no shared state)."""
    prepared: list[_PreparedFleetItem] = []
    for b in buses:
        k = b.kapino
        k_upper = k.upper()
        clean_k = _clean_alnum(k)
        dumped = b.model_dump()
        raw_plate = b.plate
        if raw_plate:
            norm_p = normalize_plate(raw_plate) or raw_plate
            clean_p = _clean_alnum(raw_plate)
        else:
            norm_p = None
            clean_p = ""
        prepared.append(
            (
                k,
                k_upper,
                clean_k,
                dumped,
                b.latitude,
                b.longitude,
                b.route_code,
                raw_plate,
                norm_p,
                clean_p,
            )
        )
    return prepared


def _apply_prepared_fleet(
    prepared: list[_PreparedFleetItem], is_full_snapshot: bool = True
) -> None:  # noqa: C901
    """Apply pre-serialized fleet records atomically on the event loop thread."""
    global _fleet_updated_at, _fleet_updated_at_mono, _last_fleet_eviction_mono  # noqa: PLW0603
    from app.config import settings  # noqa: PLC0415

    # Max trail entries = (trail_minutes * 60) / poll_interval, rounded up
    max_entries = max(
        2,
        int(settings.fleet_trail_minutes * 60 / settings.fleet_poll_interval) + 1,
    )

    touched_kapinos: list[tuple[str, str]] = []
    old_plates: dict[str, str] = {}
    clean_kapino_by_k: dict[str, str] = {}
    clean_plate_by_k: dict[str, str] = {}

    for (
        k,
        k_upper,
        clean_k,
        dumped,
        b_lat,
        b_lon,
        b_route_code,
        _raw_plate,
        _norm_p,
        clean_p,
    ) in prepared:
        prev = _fleet.get(k)
        clean_kapino_by_k[k] = clean_k

        # Freshness guard for partial updates (e.g. ntcapi_ybs stop arrival harvesting):
        # never overwrite a newer/timestamped fleet position with an older or unverifiable
        # observation, while still allowing missing plate or amenity fields to be backfilled.
        if not is_full_snapshot and prev is not None:
            if _is_partial_observation_stale(prev.get("last_seen"), dumped.get("last_seen")):
                updated_prev = dict(prev)
                changed = False
                if not updated_prev.get("plate") and dumped.get("plate"):
                    updated_prev["plate"] = dumped["plate"]
                    if clean_p:
                        clean_plate_by_k[k] = clean_p
                    changed = True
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
                    if updated_prev.get(field) is None and dumped.get(field) is not None:
                        updated_prev[field] = dumped[field]
                        changed = True
                if changed:
                    _fleet[k] = updated_prev
                    touched_kapinos.append((k, clean_k))
                continue

        if prev is not None and prev.get("plate"):
            old_plates[k] = str(prev["plate"])

        prev_lat = prev.get("latitude") if prev is not None else None
        prev_lon = prev.get("longitude") if prev is not None else None
        # Append previous position to trail when bus actually moved
        if (
            prev is not None
            and prev_lat is not None
            and prev_lon is not None
            and (prev_lat != b_lat or prev_lon != b_lon)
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
        if prev is not None:
            if not dumped.get("plate") and prev.get("plate"):
                dumped["plate"] = prev["plate"]
            current_route = (dumped.get("route_code") or "").strip().upper()
            previous_route = (prev.get("route_code") or "").strip().upper()
            current_direction = (dumped.get("direction_letter") or "").strip().upper()
            previous_direction = (prev.get("direction_letter") or "").strip().upper()
            same_trip_identity = bool(
                current_route and previous_route and current_route == previous_route
            )
            if same_trip_identity and current_direction and previous_direction:
                same_trip_identity = current_direction == previous_direction
            if (
                dumped.get("route_variant") is None
                and prev.get("route_variant") is not None
                and same_trip_identity
            ):
                # Some SOAP/YBS partial payloads omit guzergahkodu. Preserve the
                # last variant only while the vehicle remains on the same route
                # and direction, so a reassignment cannot carry stale trip data.
                dumped["route_variant"] = prev["route_variant"]
            current_variant = (dumped.get("route_variant") or "").strip().upper()
            previous_variant = (prev.get("route_variant") or "").strip().upper()
            if (
                dumped.get("is_true_depar") is None
                and prev.get("is_true_depar") is not None
                and same_trip_identity
                and current_variant
                and current_variant == previous_variant
            ):
                dumped["is_true_depar"] = prev["is_true_depar"]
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
        if dumped.get("is_true_depar") is None and dumped.get("route_variant"):
            from app.services import route_cache  # noqa: PLC0415

            classified_depar = route_cache.classify_true_depar(
                dumped.get("route_variant"),
                hat_kodu=dumped.get("route_code"),
                direction=dumped.get("direction_letter"),
            )
            if classified_depar is not None:
                dumped["is_true_depar"] = classified_depar
        if clean_p and dumped.get("plate") == _raw_plate:
            clean_plate_by_k[k] = clean_p
        _fleet[k] = dumped
        touched_kapinos.append((k, clean_k))
        # Persist last known route even when bus later goes offline / parks
        if b_route_code:
            rc_upper = b_route_code.strip().upper()
            _kapino_last_route[k_upper] = rc_upper
            rname = dumped.get("route_name")
            if isinstance(rname, str) and rname.strip() and len(_route_name_cache) < 5000:
                _route_name_cache[rc_upper] = rname.strip()

        _kapino_updated_at[k] = time.monotonic()

    # Evict buses not seen in 24 hours (86400 seconds).
    # Only scan the entire fleet on full snapshots or at most once per 60s during partial updates.
    now = time.monotonic()
    expired: list[str] = []
    if is_full_snapshot or (now - _last_fleet_eviction_mono) >= 60.0:
        _last_fleet_eviction_mono = now
        expired = [k for k, ts in _kapino_updated_at.items() if now - ts > 86400]
        for k in expired:
            _kapino_updated_at.pop(k, None)
            _fleet.pop(k, None)
            _trail.pop(k, None)
            _kapino_last_route.pop(k.upper(), None)
            clean_exp = _clean_alnum(k)
            if clean_exp:
                _known_plate_mappings.pop(clean_exp, None)

    if is_full_snapshot:
        current_kapinos = {item[0] for item in prepared}
        for k in list(_fleet.keys()):
            if k not in current_kapinos:
                _fleet.pop(k, None)

        _fleet_updated_at = datetime.now(UTC)
        _fleet_updated_at_mono = now

    if not is_full_snapshot and not expired:
        # O(M) incremental index update for partial harvests (avoids O(N_fleet) regex rebuilds).
        for k, clean_k in touched_kapinos:
            b_dict = _fleet.get(k)
            if b_dict is None:
                continue
            if clean_k:
                _clean_fleet[clean_k] = b_dict
            prev_pl = old_plates.get(k)
            new_pl = b_dict.get("plate")
            if prev_pl and prev_pl != new_pl:
                clean_old = _clean_alnum(prev_pl)
                if clean_old and _plate_fleet.get(clean_old, {}).get("kapino") == k:
                    _plate_fleet.pop(clean_old, None)
            if new_pl:
                clean_pl = clean_plate_by_k.get(k) or _clean_alnum(str(new_pl))
                if clean_pl:
                    _plate_fleet[clean_pl] = b_dict
    else:
        # Rebuild O(1) clean lookup dictionaries using pre-normalized keys.
        new_clean_fleet: dict[str, dict[str, Any]] = {}
        new_plate_fleet: dict[str, dict[str, Any]] = {}
        for k, b_dict in _fleet.items():
            clean_k = clean_kapino_by_k.get(k) or _clean_alnum(k)
            if clean_k:
                new_clean_fleet[clean_k] = b_dict
            pl = b_dict.get("plate")
            if pl:
                clean_pl = clean_plate_by_k.get(k)
                if not clean_pl:
                    clean_pl = _clean_alnum(str(pl))
                if clean_pl:
                    new_plate_fleet[clean_pl] = b_dict

        # Mutate in place so callers importing _clean_fleet by reference see live updates.
        _clean_fleet.clear()
        _clean_fleet.update(new_clean_fleet)
        _plate_fleet.clear()
        _plate_fleet.update(new_plate_fleet)

    # Populate persistent vehicle cache only with new or changed kapino <-> plate pairs
    new_pairs: list[dict[str, Any]] = []
    for k, _k_upper, clean_k, _dumped, _lat, _lon, _rc, raw_plate, norm_p, clean_p in prepared:
        if not raw_plate or not norm_p or clean_plate_by_k.get(k) != clean_p:
            continue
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


def update_fleet(buses: list[BusPosition], is_full_snapshot: bool = True) -> None:
    """Called by partial harvesters or tests synchronously. Updates fleet dict and trail deques."""
    prepared = _prepare_fleet_batch(buses)
    _apply_prepared_fleet(prepared, is_full_snapshot=is_full_snapshot)


_DEFAULT_UPDATE_FLEET = update_fleet


async def update_fleet_async(buses: list[BusPosition], is_full_snapshot: bool = True) -> None:
    """Offload CPU-heavy full-snapshot serialization to a worker thread before atomic loop swap."""
    if update_fleet is not _DEFAULT_UPDATE_FLEET:
        if is_full_snapshot:
            update_fleet(buses)
        else:
            update_fleet(buses, is_full_snapshot=False)
        return
    if is_full_snapshot and len(buses) >= 100:
        prepared = await asyncio.to_thread(_prepare_fleet_batch, buses)
    else:
        prepared = _prepare_fleet_batch(buses)
    _apply_prepared_fleet(prepared, is_full_snapshot=is_full_snapshot)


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

_GRID_CELL_DEG = 0.01  # ~1.11 km lat x ~0.84 km lon in Istanbul
_METERS_PER_LAT_DEG = 111_000.0  # conservative lower bound so bounding box never misses edge stops
_MAX_GRID_QUERY_CELLS = 2500
_GridStopEntry = tuple[float, float, float, float, dict[str, Any]]
_stop_grid: dict[tuple[int, int], list[_GridStopEntry]] = {}


def _grid_cell(lat: float, lon: float) -> tuple[int, int]:
    return (math.floor(lat / _GRID_CELL_DEG), math.floor(lon / _GRID_CELL_DEG))


def _add_to_stop_grid(entry: dict[str, Any]) -> None:
    lat_raw = entry.get("latitude")
    lon_raw = entry.get("longitude")
    if lat_raw is None or lon_raw is None:
        return
    lat = float(lat_raw)
    lon = float(lon_raw)
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return
    phi = math.radians(lat)
    cell = _grid_cell(lat, lon)
    bucket = _stop_grid.get(cell)
    item: _GridStopEntry = (lat, lon, phi, math.cos(phi), entry)
    if bucket is None:
        _stop_grid[cell] = [item]
    else:
        bucket.append(item)


def _rebuild_stop_grid() -> None:
    _stop_grid.clear()
    for entry in _stop_index:
        _add_to_stop_grid(entry)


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
    _rebuild_stop_grid()
    _stop_index_updated_at = datetime.now(UTC)
    if _stop_by_code:
        _full_stop_catalog_loaded = True


def clear_stop_store() -> None:
    """Clear in-memory stop state (used for test teardown)."""
    global _stop_index_updated_at, _full_stop_catalog_loaded  # noqa: PLW0603
    _stop_index.clear()
    _stop_by_code.clear()
    _stop_search_entries.clear()
    _stop_grid.clear()
    _coalesced_stop_writes.clear()
    _stop_index_updated_at = None
    _full_stop_catalog_loaded = False


def _remove_from_stop_grid(stop_code: str, lat: float, lon: float) -> None:
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return
    cell = _grid_cell(lat, lon)
    bucket = _stop_grid.get(cell)
    if not bucket:
        return
    kept = [item for item in bucket if item[4].get("stop_code") != stop_code]
    if kept:
        _stop_grid[cell] = kept
    else:
        _stop_grid.pop(cell, None)


def record_stops_batch(
    items: list[dict[str, Any]],
    persist: bool = True,
    *,
    force_update: bool = False,
) -> None:
    """Record discovered stops into in-memory store and persist asynchronously to SQLite stop cache.

    When *force_update* is True (e.g. manual force-refresh), non-empty incoming fields overwrite
    existing in-memory fields, refresh search keys, and relocate the stop in ``_stop_grid`` if
    coordinates changed.
    """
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
            old_lat = existing.get("latitude")
            old_lon = existing.get("longitude")
            had_coords = old_lat is not None and old_lon is not None

            if name and (force_update or not existing.get("stop_name")):
                existing["stop_name"] = name
                _index_stop_search_entry(code, existing)
            elif not name and existing.get("stop_name"):
                cleaned["stop_name"] = existing["stop_name"]

            if cleaned["latitude"] is not None and (
                force_update or existing.get("latitude") is None
            ):
                existing["latitude"] = cleaned["latitude"]
            if cleaned["longitude"] is not None and (
                force_update or existing.get("longitude") is None
            ):
                existing["longitude"] = cleaned["longitude"]
            if cleaned["district"] and (force_update or not existing.get("district")):
                existing["district"] = cleaned["district"]
            if cleaned["direction"] and (force_update or not existing.get("direction")):
                existing["direction"] = cleaned["direction"]
            if cleaned["fiziki_durum"] and (force_update or not existing.get("fiziki_durum")):
                existing["fiziki_durum"] = cleaned["fiziki_durum"]
            if cleaned["akilli_durak"] is not None and (
                force_update or existing.get("akilli_durak") is None
            ):
                existing["akilli_durak"] = cleaned["akilli_durak"]
            if cleaned["durak_tipi"] and (force_update or not existing.get("durak_tipi")):
                existing["durak_tipi"] = cleaned["durak_tipi"]
            if cleaned["engelli_kullanim"] and (
                force_update or not existing.get("engelli_kullanim")
            ):
                existing["engelli_kullanim"] = cleaned["engelli_kullanim"]

            new_lat = existing.get("latitude")
            new_lon = existing.get("longitude")
            has_coords = new_lat is not None and new_lon is not None
            if not had_coords and has_coords:
                _stop_index.append(existing)
                _add_to_stop_grid(existing)
                _stop_index_updated_at = datetime.now(UTC)
            elif (
                force_update
                and old_lat is not None
                and old_lon is not None
                and has_coords
                and (old_lat != new_lat or old_lon != new_lon)
            ):
                _remove_from_stop_grid(code, float(old_lat), float(old_lon))
                _add_to_stop_grid(existing)
                _stop_index_updated_at = datetime.now(UTC)
        else:
            entry = cleaned.copy()
            _stop_by_code[code] = entry
            _index_stop_search_entry(code, entry)
            if entry["latitude"] is not None and entry["longitude"] is not None:
                _stop_index.append(entry)
                _add_to_stop_grid(entry)
                _stop_index_updated_at = datetime.now(UTC)

        cleaned_items.append(cleaned)

    if persist and cleaned_items:
        items_to_persist = [item for item in cleaned_items if item.get("stop_name")]
        if items_to_persist:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                from app.services import stop_cache  # noqa: PLC0415

                stop_cache.upsert_stops_batch(items_to_persist)
            else:
                _enqueue_coalesced_stop_writes(loop, items_to_persist)


_MAX_COALESCED_STOP_WRITES = 20_000
_coalesced_stop_writes: OrderedDict[str, dict[str, Any]] = OrderedDict()
_inflight_stop_persist_future: asyncio.Future[Any] | None = None
_inflight_stop_persist_loop_id: int | None = None
_pending_stop_persist_futures: set[asyncio.Future[Any]] = set()


def _schedule_next_stop_persist_batch(loop: asyncio.AbstractEventLoop) -> None:
    global _inflight_stop_persist_future, _inflight_stop_persist_loop_id  # noqa: PLW0603
    if not _coalesced_stop_writes:
        return
    loop_id = id(loop)
    if (
        _inflight_stop_persist_future is not None
        and not _inflight_stop_persist_future.done()
        and _inflight_stop_persist_loop_id == loop_id
    ):
        return

    from app.services import stop_cache  # noqa: PLC0415

    batch = list(_coalesced_stop_writes.values())
    _coalesced_stop_writes.clear()
    try:
        fut = loop.run_in_executor(None, stop_cache.upsert_stops_batch, batch)
    except RuntimeError:
        # Loop closing: persist synchronously so queued writes are not lost.
        stop_cache.upsert_stops_batch(batch)
        return

    _inflight_stop_persist_future = fut
    _inflight_stop_persist_loop_id = loop_id
    _pending_stop_persist_futures.add(fut)

    def _on_done(done_fut: asyncio.Future[Any]) -> None:
        global _inflight_stop_persist_future  # noqa: PLW0603
        _pending_stop_persist_futures.discard(done_fut)
        exc = None if done_fut.cancelled() else done_fut.exception()
        if exc is not None:
            logger.warning("Background stop_cache batch persistence failed: %s", exc)
        if _inflight_stop_persist_future is done_fut:
            _inflight_stop_persist_future = None
        if _coalesced_stop_writes and not loop.is_closed():
            _schedule_next_stop_persist_batch(loop)

    fut.add_done_callback(_on_done)


def _enqueue_coalesced_stop_writes(
    loop: asyncio.AbstractEventLoop,
    items: list[dict[str, Any]],
) -> None:
    cap = max(1, int(_MAX_COALESCED_STOP_WRITES))
    for item in items:
        code = str(item.get("stop_code") or item.get("dcode") or "").strip()
        if not code:
            continue
        existing = _coalesced_stop_writes.get(code)
        if existing is not None:
            for k, v in item.items():
                if v is not None:
                    existing[k] = v
            _coalesced_stop_writes.move_to_end(code)
        else:
            while len(_coalesced_stop_writes) >= cap:
                _coalesced_stop_writes.popitem(last=False)
            _coalesced_stop_writes[code] = dict(item)

    _schedule_next_stop_persist_batch(loop)


async def drain_pending_stop_persistence() -> None:
    """Await in-flight and coalesced background stop_cache writes before closing or force-refreshing SQLite."""
    loop = asyncio.get_running_loop()
    while True:
        if _coalesced_stop_writes:
            _schedule_next_stop_persist_batch(loop)
        pending = [f for f in list(_pending_stop_persist_futures) if not f.done()]
        if not pending and not _coalesced_stop_writes:
            break
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    _pending_stop_persist_futures.clear()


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


_STOP_HUB_KEYWORDS: tuple[str, ...] = (
    "peron",
    "rihtim",
    "iskele",
    "metro",
    "marmaray",
    "meydan",
    "merkez",
)


def search_stops_in_memory(query: str, limit: int = 30) -> list[dict[str, Any]]:
    """Search the in-memory stop catalogue with Turkish/district/hub relevance ranking."""
    by_code = _stop_by_code
    search_entries = _stop_search_entries
    q_compact = compact_key(query)
    if not q_compact or not by_code:
        return []
    q_tokens = tokenize(query)
    raw_matches: list[tuple[tuple[int, int, str, str], bool, bool, dict[str, Any]]] = []
    any_district_match = False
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
        if rank is None:
            continue
        c_dist = compact_key(str(entry.get("district") or ""))
        district_match = bool(
            c_dist
            and (
                c_dist == q_compact
                or c_dist.startswith(q_compact)
                or any(tok == c_dist for tok in q_tokens)
            )
        )
        if district_match:
            any_district_match = True
        is_hub = any(kw in c_name for kw in _STOP_HUB_KEYWORDS)
        raw_matches.append((rank, district_match, is_hub, entry))

    scored: list[tuple[tuple[int, int, int, int, str, str], dict[str, Any]]] = []
    for rank, district_match, is_hub, entry in raw_matches:
        tier, length, primary, secondary = rank
        if tier in (0, 1):
            # Exact / prefix stop-code matches always stay strictly first.
            eff_tier = tier
            dist_priority = 0
            hub_priority = 0
        elif any_district_match:
            # When query matches an Istanbul district (e.g. "Kadıköy", "Beşiktaş"),
            # prioritize central stops in that district over rural stops sharing the name.
            if district_match and tier in (2, 3):
                eff_tier = 2
                dist_priority = 0
            elif district_match:
                eff_tier = tier
                dist_priority = 0
            else:
                eff_tier = max(tier, 3)
                dist_priority = 1
            hub_priority = 0 if (tier == 2 or is_hub) else 1
        else:
            eff_tier = tier
            dist_priority = 0
            hub_priority = 0 if (tier == 2 or is_hub) else 1
        scored.append(((eff_tier, dist_priority, hub_priority, length, primary, secondary), entry))

    scored.sort(key=lambda pair: pair[0])
    return [entry for _, entry in scored[:limit]]


def get_nearby_stops(lat: float, lon: float, radius_m: float = 500.0) -> list[dict[str, Any]]:
    """Return stops within *radius_m* metres sorted by ascending distance.

    Uses a 0.01-degree 2D spatial grid pre-filter followed by exact Haversine,
    producing identical results to a full scan while cutting 15k-stop lookups to <0.5 ms.
    """
    if (
        math.isnan(radius_m)
        or radius_m < 0
        or not _stop_index
        or not (math.isfinite(lat) and math.isfinite(lon))
    ):
        return []

    phi1 = math.radians(lat)
    cos_phi1 = math.cos(phi1)
    out: list[dict[str, Any]] = []
    if _stop_grid and radius_m <= 50_000.0:
        safe_radius = radius_m * 1.01
        dlat = safe_radius / _METERS_PER_LAT_DEG
        dlon = safe_radius / (_METERS_PER_LAT_DEG * max(0.05, abs(cos_phi1)))

        gx_min = math.floor((lat - dlat) / _GRID_CELL_DEG)
        gx_max = math.floor((lat + dlat) / _GRID_CELL_DEG)
        gy_min = math.floor((lon - dlon) / _GRID_CELL_DEG)
        gy_max = math.floor((lon + dlon) / _GRID_CELL_DEG)
        cell_count = (gx_max - gx_min + 1) * (gy_max - gy_min + 1)
    else:
        dlat = dlon = 0.0
        gx_min = gx_max = gy_min = gy_max = 0
        cell_count = _MAX_GRID_QUERY_CELLS + 1

    if _stop_grid and cell_count <= _MAX_GRID_QUERY_CELLS:
        lat_min = lat - dlat
        lat_max = lat + dlat
        lon_min = lon - dlon
        lon_max = lon + dlon
        grid_get = _stop_grid.get
        for gx in range(gx_min, gx_max + 1):
            for gy in range(gy_min, gy_max + 1):
                bucket = grid_get((gx, gy))
                if not bucket:
                    continue
                for s_lat, s_lon, phi2, cos_phi2, s in bucket:
                    if s_lat < lat_min or s_lat > lat_max or s_lon < lon_min or s_lon > lon_max:
                        continue
                    dphi = phi2 - phi1
                    dlam = math.radians(s_lon - lon)
                    sin_dphi = math.sin(dphi * 0.5)
                    sin_dlam = math.sin(dlam * 0.5)
                    a = sin_dphi * sin_dphi + cos_phi1 * cos_phi2 * sin_dlam * sin_dlam
                    d = (
                        _R_EARTH
                        * 2
                        * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - min(1.0, a))))
                    )
                    if d <= radius_m:
                        out.append({**s, "distance_m": round(d, 1)})
    else:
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
