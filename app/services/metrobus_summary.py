"""Metrobüs 34xx schedule microbundler & departure frequency grouping algorithm.

Merges cached schedules across the 10 active 34xx Istanbul Metrobüs lines and summarizes:
- Contiguous headway bands per line (e.g., 10:00-16:00 every 5 min, 16:00-19:30 every 3 min)
- Corridor operating time regimes (which lines run in each time window and their combined headway)
- Merged deduplicated corridor announcements
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import re
from collections.abc import Sequence
from typing import Any

from app.routers import routes as routes_router
from app.services.cache import SkipCache, cache_get_or_fetch
from app.utils.search_normalize import turkish_upper

logger = logging.getLogger(__name__)

METROBUS_LINE_CODES: tuple[str, ...] = (
    "34G",
    "34BZ",
    "34AS",
    "34C",
    "34Z",
    "34B",
    "34",
    "34A",
    "34T",
    "34U",
)

_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})")
_MAX_INTERVAL_GAP_MIN = 20
_ROLLOVER_CUTOFF_MIN = 4 * 60 + 30
_EVENING_THRESHOLD_MIN = 18 * 60
_MORNING_THRESHOLD_MIN = 5 * 60
_TR_TZ = datetime.timezone(datetime.timedelta(hours=3))

# Natural Istanbul corridor operating windows used to group which 34xx lines run together.
# Night window covers core 01:00–05:00 so post-midnight evening tail trips (00:00–00:59)
# belong to late-evening (20:00–01:00) instead of inflating night active lines.
_CORRIDOR_WINDOWS: tuple[tuple[str, str, int, int, bool], ...] = (
    ("night", "Gece İşletmesi", 60, 5 * 60, True),
    ("morning-peak", "Sabah", 5 * 60, 10 * 60, False),
    ("daytime", "Gündüz", 10 * 60, 16 * 60, False),
    ("evening-peak", "Akşam Yoğun", 16 * 60, 20 * 60, False),
    ("late-evening", "Akşam / Geç Saat", 20 * 60, 25 * 60, False),
)


def parse_time_to_minutes(hhmm: str) -> int | None:
    m = _TIME_RE.match(hhmm.strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def format_minutes_hhmm(total_minutes: int) -> str:
    norm = total_minutes % 1440
    return f"{norm // 60:02d}:{norm % 60:02d}"


def _allowed_spread(min_gap: int) -> int:
    if min_gap <= 6:
        return 1
    if min_gap <= 11:
        return 2
    if min_gap <= 15:
        return 3
    return 4


def _median_int(sorted_nums: Sequence[int]) -> int:
    n = len(sorted_nums)
    if n == 0:
        return 0
    mid = n // 2
    if n % 2 == 1:
        return sorted_nums[mid]
    return round((sorted_nums[mid - 1] + sorted_nums[mid]) / 2)


def _should_apply_midnight_rollover(raw_minutes: Sequence[int]) -> bool:
    if len(raw_minutes) < 2:
        return False
    has_late = any(m >= _EVENING_THRESHOLD_MIN for m in raw_minutes)
    has_early = any(m < _ROLLOVER_CUTOFF_MIN for m in raw_minutes)
    if not (has_late and has_early):
        return False
    has_predawn_bridge = any(2 * 60 + 30 <= m < _MORNING_THRESHOLD_MIN for m in raw_minutes)
    return not has_predawn_bridge


def _service_clock(raw: Sequence[int], now: int | None) -> tuple[list[int], int | None]:
    """Keep the evening tail and the clock on the same side of midnight."""
    rollover = _should_apply_midnight_rollover(raw)

    def adjust(m: int) -> int:
        return m + 1440 if rollover and m < _ROLLOVER_CUTOFF_MIN else m

    return sorted(map(adjust, raw)), adjust(now % 1440) if now is not None else None


def _build_band_dict(minutes: list[int], gaps: list[int]) -> dict[str, Any]:
    times = [format_minutes_hhmm(m) for m in minutes]
    if len(minutes) < 3 or not gaps:
        return {
            "kind": "exact",
            "start_time": times[0],
            "end_time": times[-1],
            "min_interval_min": None,
            "max_interval_min": None,
            "median_interval_min": None,
            "trip_count": len(minutes),
            "times": times,
        }
    sorted_gaps = sorted(gaps)
    if sorted_gaps[-1] > _MAX_INTERVAL_GAP_MIN:
        return {
            "kind": "exact",
            "start_time": times[0],
            "end_time": times[-1],
            "min_interval_min": None,
            "max_interval_min": None,
            "median_interval_min": None,
            "trip_count": len(minutes),
            "times": times,
        }
    return {
        "kind": "interval",
        "start_time": times[0],
        "end_time": times[-1],
        "min_interval_min": sorted_gaps[0],
        "max_interval_min": sorted_gaps[-1],
        "median_interval_min": _median_int(sorted_gaps),
        "trip_count": len(minutes),
        "times": times,
    }


def group_departure_frequencies(
    departure_times: Sequence[str],
    *,
    now_minutes: int | None = None,
    next_limit: int = 1,
) -> dict[str, Any]:
    """Group raw HH:MM departures into contiguous headway bands."""
    raw_unique = sorted({m for t in departure_times if (m := parse_time_to_minutes(t)) is not None})
    if not raw_unique:
        return {
            "bands": [],
            "first_departure": None,
            "last_departure": None,
            "next_departure": None,
            "upcoming_departures": [],
            "total_departures": 0,
        }

    minutes, adj_now = _service_clock(raw_unique, now_minutes)
    gaps = [minutes[i + 1] - minutes[i] for i in range(len(minutes) - 1)]

    raw_segments: list[tuple[list[int], list[int]]] = []
    seg_start = 0
    while seg_start < len(minutes):
        if seg_start == len(minutes) - 1:
            raw_segments.append(([minutes[seg_start]], []))
            break

        first_gap = gaps[seg_start]
        if first_gap > _MAX_INTERVAL_GAP_MIN:
            end_idx = seg_start
            while end_idx + 1 < len(minutes) and gaps[end_idx] > _MAX_INTERVAL_GAP_MIN:
                end_idx += 1
            raw_segments.append((minutes[seg_start : end_idx + 1], gaps[seg_start:end_idx]))
            seg_start = end_idx + 1
            continue

        min_g = first_gap
        max_g = first_gap
        end_idx = seg_start + 1

        while end_idx < len(minutes) - 1:
            next_gap = gaps[end_idx]
            if next_gap > _MAX_INTERVAL_GAP_MIN:
                break
            cand_min = min(min_g, next_gap)
            cand_max = max(max_g, next_gap)
            if cand_max - cand_min <= _allowed_spread(cand_min):
                min_g, max_g = cand_min, cand_max
                end_idx += 1
                continue
            after_gap = gaps[end_idx + 1] if end_idx + 1 < len(gaps) else None
            if (
                after_gap is not None
                and min_g <= after_gap <= max_g
                and cand_max - cand_min <= _allowed_spread(cand_min) + 1
            ):
                min_g, max_g = cand_min, cand_max
                end_idx += 1
                continue
            break

        raw_segments.append((minutes[seg_start : end_idx + 1], gaps[seg_start:end_idx]))
        if end_idx < len(minutes) - 1 and gaps[end_idx] <= _MAX_INTERVAL_GAP_MIN:
            seg_start = end_idx
        else:
            seg_start = end_idx + 1

    # Pass 2: merge tiny transition fragments when compatible with neighbor
    merged: list[tuple[list[int], list[int]]] = []
    for seg_mins, seg_gaps in raw_segments:
        if merged and merged[-1][1] and seg_gaps and merged[-1][0][-1] == seg_mins[0]:
            combined_gaps = [*merged[-1][1], *seg_gaps]
            c_min, c_max = min(combined_gaps), max(combined_gaps)
            is_tiny = len(seg_mins) <= 2 or len(merged[-1][0]) <= 2
            if c_max <= _MAX_INTERVAL_GAP_MIN and (
                c_max - c_min <= _allowed_spread(c_min)
                or (is_tiny and c_max - c_min <= _allowed_spread(c_min) + 1)
            ):
                merged[-1] = ([*merged[-1][0], *seg_mins[1:]], combined_gaps)
                continue
        merged.append((list(seg_mins), list(seg_gaps)))

    bands = [_build_band_dict(m_list, g_list) for m_list, g_list in merged]

    upcoming: list[str] = []
    if adj_now is not None:
        for m in minutes:
            if m >= adj_now:
                upcoming.append(format_minutes_hhmm(m))
                if len(upcoming) >= next_limit:
                    break

    return {
        "bands": bands,
        "first_departure": format_minutes_hhmm(minutes[0]),
        "last_departure": format_minutes_hhmm(minutes[-1]),
        "next_departure": upcoming[0] if upcoming else None,
        "upcoming_departures": upcoming,
        "total_departures": len(departure_times),
    }


def current_istanbul_day_and_minutes() -> tuple[str, int, str]:
    now_tr = datetime.datetime.now(_TR_TZ)
    weekday = now_tr.weekday()  # Mon=0 .. Sun=6
    day_type = "P" if weekday == 6 else "C" if weekday == 5 else "H"
    return day_type, now_tr.hour * 60 + now_tr.minute, now_tr.strftime("%H:%M")


def _extract_primary_direction_times(
    departures: Sequence[dict[str, Any]],
    day_type: str,
) -> list[str]:
    """Select one canonical direction (G, falling back to D) to measure real per-direction headway."""
    want = turkish_upper(day_type)
    day_rows = [d for d in departures if turkish_upper(str(d.get("day_type") or "")) == want]
    if not day_rows:
        return []
    g_times = [
        str(d.get("departure_time") or "")
        for d in day_rows
        if turkish_upper(str(d.get("direction") or "")) == "G"
    ]
    if g_times:
        return g_times
    return [str(d.get("departure_time") or "") for d in day_rows]


async def build_metrobus_summary(day_type: str | None = None) -> dict[str, Any]:
    """Microbundle all 34xx schedules and announcements into a compact cached corridor summary."""
    default_day, now_min, server_time = current_istanbul_day_and_minutes()
    effective_day = turkish_upper((day_type or default_day).strip())
    if effective_day not in {"H", "C", "P"}:
        effective_day = default_day

    cache_key = f"metrobus:summary:base:{effective_day}"

    async def _compute_base() -> dict[str, Any]:
        sem = asyncio.Semaphore(4)
        failed_lines: list[str] = []

        async def _load_line(code: str) -> tuple[str, list[str]]:
            async with sem:
                try:
                    raw = await routes_router.fetch_route_schedule_data(code)
                    rows = [dict(r) for r in (raw or [])]
                    return code, _extract_primary_direction_times(rows, effective_day)
                except Exception as exc:
                    failed_lines.append(code)
                    logger.warning(
                        "metrobus microbundler failed for %s: %s", code, type(exc).__name__
                    )
                    return code, []

        line_results, announcements_res = await asyncio.gather(
            asyncio.gather(*(_load_line(code) for code in METROBUS_LINE_CODES)),
            routes_router.fetch_filtered_announcements(set(METROBUS_LINE_CODES)),
            return_exceptions=True,
        )

        per_line_times: list[tuple[str, list[str]]] = (
            list(line_results) if not isinstance(line_results, BaseException) else []
        )
        raw_anns = announcements_res if not isinstance(announcements_res, BaseException) else []
        dedup_anns: list[dict[str, Any]] = []
        seen_ann_keys: set[tuple[str, str]] = set()
        for a in raw_anns:
            d = dict(a)
            sig = (str(d.get("type") or ""), str(d.get("message") or ""))
            if sig not in seen_ann_keys:
                seen_ann_keys.add(sig)
                dedup_anns.append(d)

        lines_base: list[dict[str, Any]] = []
        parsed_minutes_by_line: dict[str, list[int]] = {}
        for code, times in per_line_times:
            grouped = group_departure_frequencies(times)
            mins = sorted({m for t in times if (m := parse_time_to_minutes(t)) is not None})
            parsed_minutes_by_line[code] = mins
            has_night = any(0 <= m < 5 * 60 for m in mins)
            lines_base.append(
                {
                    "route_code": code,
                    "first_departure": grouped["first_departure"],
                    "last_departure": grouped["last_departure"],
                    "total_departures": grouped["total_departures"],
                    "is_night_service": has_night,
                    "bands": grouped["bands"],
                    "_minutes": mins,
                }
            )

        # Build corridor operating regimes dynamically from real schedules
        regimes_base: list[dict[str, Any]] = []
        for reg_id, label, win_start, win_end, is_night in _CORRIDOR_WINDOWS:
            active_lines: list[str] = []
            line_frequencies: list[dict[str, Any]] = []
            combined_times: list[int] = []
            per_line_medians: list[int] = []
            min_trips_required = 4 if is_night else 2
            for code in METROBUS_LINE_CODES:
                mins = parsed_minutes_by_line.get(code, [])
                if win_end > 1440:
                    # Late-evening wraps 00:00..(win_end-1440) as 1440..win_end
                    wrap_cutoff = win_end - 1440
                    in_win = sorted(
                        m + 1440 if m < wrap_cutoff else m
                        for m in mins
                        if m >= win_start or m < wrap_cutoff
                    )
                else:
                    in_win = [m for m in mins if win_start <= m < win_end]
                if len(in_win) >= min_trips_required:
                    active_lines.append(code)
                    combined_times.extend(in_win)
                    gaps = [in_win[i + 1] - in_win[i] for i in range(len(in_win) - 1)]
                    pos_gaps = sorted(g for g in gaps if g > 0)
                    if pos_gaps:
                        p20_l = pos_gaps[max(0, int(len(pos_gaps) * 0.2))]
                        p80_l = pos_gaps[min(len(pos_gaps) - 1, int(len(pos_gaps) * 0.8))]
                        l_min = max(1, p20_l)
                        l_max = max(l_min, min(p80_l, 30))
                        per_line_medians.append(_median_int(pos_gaps))
                    else:
                        l_min = None
                        l_max = None
                    line_frequencies.append(
                        {
                            "route_code": code,
                            "min_interval_min": l_min,
                            "max_interval_min": l_max,
                            "trip_count": len(in_win),
                        }
                    )
            if not active_lines:
                continue

            # Effective corridor headway: combined distinct minutes sorted
            combined_sorted = sorted(set(combined_times))
            comb_gaps = [
                combined_sorted[i + 1] - combined_sorted[i]
                for i in range(len(combined_sorted) - 1)
                if combined_sorted[i + 1] - combined_sorted[i] > 0
            ]
            if comb_gaps:
                sorted_cg = sorted(comb_gaps)
                p20 = sorted_cg[max(0, int(len(sorted_cg) * 0.2))]
                p80 = sorted_cg[min(len(sorted_cg) - 1, int(len(sorted_cg) * 0.8))]
                min_iv = max(1, p20)
                max_iv = max(min_iv, min(p80, 20))
            elif per_line_medians:
                min_iv = min(per_line_medians)
                max_iv = max(per_line_medians)
            else:
                min_iv = None
                max_iv = None

            regimes_base.append(
                {
                    "id": reg_id,
                    "label": label,
                    "start_time": format_minutes_hhmm(win_start),
                    "end_time": format_minutes_hhmm(win_end),
                    "_win_start": win_start,
                    "_win_end": win_end,
                    "active_lines": active_lines,
                    "line_frequencies": line_frequencies,
                    "min_interval_min": min_iv,
                    "max_interval_min": max_iv,
                    "is_night": is_night,
                }
            )

        summary = {
            "day_type": effective_day,
            "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "regimes_base": regimes_base,
            "lines_base": lines_base,
            "announcements": dedup_anns[:20],
            "announcements_degraded": isinstance(announcements_res, BaseException),
            "failed_lines": sorted(failed_lines),
        }
        # A partial response must not replace a good cached timetable during refresh.
        if (
            failed_lines
            or isinstance(line_results, BaseException)
            or isinstance(announcements_res, BaseException)
        ):
            raise SkipCache(summary)
        return summary

    base = await cache_get_or_fetch(
        cache_key,
        600,
        _compute_base,
        stale_ttl=3600,
        jitter=True,
    )

    def _in_window(win_start: int, win_end: int) -> bool:
        if win_end > 1440:
            return now_min >= win_start or now_min < (win_end - 1440)
        return win_start <= now_min < win_end

    # Stamp live `is_active_now` & `next_departure` using current Istanbul clock (0 upstream cost)
    regimes_out = [
        {
            "id": r["id"],
            "label": r["label"],
            "start_time": r["start_time"],
            "end_time": r["end_time"],
            "active_lines": r["active_lines"],
            "line_frequencies": r["line_frequencies"],
            "min_interval_min": r["min_interval_min"],
            "max_interval_min": r["max_interval_min"],
            "is_night": r["is_night"],
            "is_active_now": effective_day == default_day
            and _in_window(r["_win_start"], r["_win_end"]),
        }
        for r in base["regimes_base"]
    ]

    lines_out = []
    for entry in base["lines_base"]:
        mins, clock = _service_clock(
            entry["_minutes"], now_min if effective_day == default_day else None
        )
        next_dep: str | None = None
        if clock is not None:
            next_dep = next((format_minutes_hhmm(m) for m in mins if m >= clock), None)
        active_now = bool(mins and clock is not None and mins[0] <= clock <= mins[-1])
        lines_out.append(
            {
                "route_code": entry["route_code"],
                "first_departure": entry["first_departure"],
                "last_departure": entry["last_departure"],
                "total_departures": entry["total_departures"],
                "active_now": active_now,
                "next_departure": next_dep,
                "is_night_service": entry["is_night_service"],
                "bands": entry["bands"],
            }
        )

    return {
        "day_type": base["day_type"],
        "generated_at": base["generated_at"],
        "server_time": server_time,
        "regimes": regimes_out,
        "lines": lines_out,
        "announcements": base["announcements"],
        "announcements_degraded": base["announcements_degraded"],
        "failed_lines": base["failed_lines"],
    }
