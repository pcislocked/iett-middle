"""Scraper for the official IETT website to extract footnote mappings.

Fetches the rendered timetable HTML from iett.istanbul and extracts
the ``(-1)``, ``(-2)`` etc. footnote indicators next to departure times.
Results are aggressively cached for 24 hours.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from typing import Any

import aiohttp
from bs4 import BeautifulSoup

from app.config import settings
from app.services.cache import cache_get_or_fetch
from app.utils.http import read_bounded_text

logger = logging.getLogger(__name__)

# 24-hour cache — timetable footnotes change very rarely
_CACHE_TTL = 86400

_scraper_sem_loop: asyncio.AbstractEventLoop | None = None
_scraper_sem: asyncio.Semaphore | None = None


def _get_scraper_sem() -> asyncio.Semaphore:
    global _scraper_sem, _scraper_sem_loop  # noqa: PLW0603
    loop = asyncio.get_running_loop()
    if _scraper_sem is None or _scraper_sem_loop is not loop:
        _scraper_sem = asyncio.Semaphore(2)
        _scraper_sem_loop = loop
    return _scraper_sem


_FOOTNOTES_EMPTY_MARKERS = (
    "sefer bulunamadı",
    "sefer bulunamadi",
    "kayıt bulunamadı",
    "kayit bulunamadi",
    "hareket saati bulunamadı",
)
_ANNOUNCEMENTS_EMPTY_MARKERS = (
    "duyuru bulunamadı",
    "duyuru bulunamadi",
    "kayıt bulunamadı",
    "kayit bulunamadi",
)


_NON_VISIBLE_TAGS = frozenset({"script", "style", "noscript", "template"})
_DEPARTURE_CELL_RE = re.compile(r"^((?:[01]\d|2[0-3]):[0-5]\d)(?:\s*\((-\d+)\))?$")
_VALID_HOST_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_VALID_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_BAD_PERCENT_ESCAPE_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_HTML_ERROR_WORDS_RE = re.compile(
    r"(?:"
    r"\b(?:400|401|403|404|429|500|502|503|504)\b"
    r"|\b(?:error|unavailable|bad gateway|gateway timeout|timeout|timed out|exception|failed|forbidden|denied)\b"
    r"|\bhata\w*"
    r"|\bal[ıi]namad[ıi]\b"
    r"|\bula[şs][ıi]lamad[ıi]\b"
    r"|\bbak[ıi]m\w*"
    r"|\bba[şs]ar[ıi]s[ıi]z\b"
    r"|\bhizmet\s+d[ıi][şs][ıi]\b"
    r")",
    re.IGNORECASE,
)


def _contains_html_error_marker(text: str) -> bool:
    return bool(text and _HTML_ERROR_WORDS_RE.search(text))


def _validate_announcement_href(href: str) -> tuple[str, str]:
    """Validate announcement href URL syntax and return (resolved_url, item_id) or ('', '')."""
    from urllib.parse import unquote, urlsplit  # noqa: PLC0415

    if (
        not href
        or href.startswith(("#", "//"))
        or "\\" in href
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in href)
        or _BAD_PERCENT_ESCAPE_RE.search(href)
    ):
        return "", ""

    try:
        parsed = urlsplit(href)
    except ValueError:
        return "", ""

    scheme = parsed.scheme.lower()
    if scheme in ("http", "https"):
        if (
            not parsed.netloc
            or "@" in parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
        ):
            return "", ""
        host = parsed.hostname
        if not host or not _VALID_HOST_RE.fullmatch(host):
            return "", ""
        try:
            port = parsed.port
        except ValueError:
            return "", ""
        if port is not None and not (1 <= port <= 65535):
            return "", ""
        resolved_url = href
    elif scheme == "" and not parsed.netloc:
        resolved_url = (
            f"{IETT_BASE_URL}{href}" if href.startswith("/") else f"{IETT_BASE_URL}/{href}"
        )
    else:
        return "", ""

    path_part = parsed.path.rstrip("/")
    cand_id = path_part.split("/")[-1] if path_part else ""
    if not cand_id or _BAD_PERCENT_ESCAPE_RE.search(cand_id):
        return "", ""
    decoded_id = unquote(cand_id)
    if (
        not decoded_id
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in decoded_id)
        or not _VALID_ITEM_ID_RE.fullmatch(decoded_id)
    ):
        return "", ""
    return resolved_url, decoded_id


def _extract_visible_text_lower(soup: BeautifulSoup) -> str:
    """Return lowercased visible text excluding script/style/noscript/template elements."""
    from bs4 import Comment, NavigableString  # noqa: PLC0415

    parts: list[str] = []
    for node in soup.descendants:
        if isinstance(node, Comment):
            continue
        if isinstance(node, NavigableString):
            parent = node.parent
            hidden = False
            while parent is not None:
                if getattr(parent, "name", None) in _NON_VISIBLE_TAGS:
                    hidden = True
                    break
                parent = parent.parent
            if not hidden:
                txt = str(node).strip()
                if txt:
                    parts.append(txt)
    return " ".join(parts).lower()


def _parse_footnotes_html(
    html: str, *, strict: bool = False
) -> dict[str, dict[str, dict[str, str]]]:
    from app.services.iett_client import IettApiError  # noqa: PLC0415

    soup = BeautifulSoup(html, "lxml")
    tables = soup.select("table.line-table")

    mapping: dict[str, dict[str, dict[str, str]]] = defaultdict(lambda: defaultdict(dict))
    has_valid_schedule_table = False

    for table in tables:
        th = table.select_one("th.routedetailstartend")
        if not th:
            continue
        direction_name = th.get_text(strip=True).upper()

        tbody = table.select_one("tbody")
        if not tbody:
            continue

        for row in tbody.select("tr"):
            cells = row.select("td")
            if not cells:
                continue

            day_mapping = {0: "H", 1: "C", 2: "P"}
            for col_idx, td in enumerate(cells):
                if col_idx not in day_mapping:
                    continue
                day_type = day_mapping[col_idx]

                text = td.get_text(strip=True)
                if not text:
                    continue

                # Parse exact departure cell "06:10 (-1)" or "06:10" (00:00-23:59 only)
                match = _DEPARTURE_CELL_RE.fullmatch(text)
                if match:
                    has_valid_schedule_table = True
                    time_str = match.group(1)
                    note_id = match.group(2)
                    if note_id:
                        mapping[direction_name][day_type][time_str] = note_id

    if strict and not has_valid_schedule_table:
        visible_lower = _extract_visible_text_lower(soup)
        if (
            _contains_html_error_marker(visible_lower)
            or len(visible_lower) > 200
            or not any(m in visible_lower for m in _FOOTNOTES_EMPTY_MARKERS)
        ):
            raise IettApiError("Unrecognized IETT footnotes HTML payload")

    return {k: {d: dict(t) for d, t in v.items()} for k, v in mapping.items()}


async def _fetch_official_footnotes(
    hat_kodu: str,
    session: aiohttp.ClientSession,
    *,
    raise_on_error: bool = False,
) -> dict[str, dict[str, dict[str, str]]]:
    """POST to IETT and parse the scheduled departure HTML.

    Returns mapping:  html_direction_name -> day_type -> "HH:MM" -> note_id
    Example: {"KÖPRÜBAŞI KALKIŞ": {"H": {"06:10": "-1", ...}}, ...}
    """
    from app.services.iett_client import IettApiError  # noqa: PLC0415

    url = "https://iett.istanbul/tr/RouteStation/GetScheduledDepartureTimes"
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": settings.user_agent(via_proxy=False),
        **settings.contact_headers(),
    }
    data = {"hCode": hat_kodu}

    try:
        async with _get_scraper_sem():
            async with session.post(
                url,
                headers=headers,
                data=data,
                timeout=aiohttp.ClientTimeout(total=6.0, connect=2.0, sock_connect=2.0),
            ) as resp:
                if resp.status != 200:
                    logger.warning("IETT scraper HTTP %s for %s", resp.status, hat_kodu)
                    if raise_on_error:
                        raise IettApiError(f"IETT footnotes HTTP {resp.status} for {hat_kodu}")
                    return {}
                html = await read_bounded_text(resp, errors="strict")
    except IettApiError:
        raise
    except Exception as exc:
        logger.warning("IETT scraper network error for %s: %s", hat_kodu, exc)
        if raise_on_error:
            raise IettApiError(f"IETT footnotes fetch failed for {hat_kodu}: {exc}") from exc
        return {}

    if not html:
        if raise_on_error:
            raise IettApiError(f"IETT footnotes HTML empty for {hat_kodu}")
        return {}

    if not raise_on_error and len(html) < 50:
        return {}

    return await asyncio.to_thread(_parse_footnotes_html, html, strict=raise_on_error)


async def get_official_footnotes(
    hat_kodu: str, session: aiohttp.ClientSession
) -> dict[str, dict[str, dict[str, str]]]:
    """Cached wrapper — fetches once and stores for 24 hours without overwriting stale on error."""
    from app.services.iett_client import IettApiError  # noqa: PLC0415

    key = f"official_notes:{hat_kodu}"

    async def _fetch() -> dict:
        return await _fetch_official_footnotes(hat_kodu, session, raise_on_error=True)

    try:
        result = await cache_get_or_fetch(
            key, _CACHE_TTL, _fetch, stale_ttl=_CACHE_TTL, jitter=True
        )
    except IettApiError:
        return {}
    return result if isinstance(result, dict) else {}


def match_footnote(
    notes_dict: dict[str, dict[str, dict[str, str]]],
    metadata: list[dict],
    direction: str,
    day_type: str,
    departure_time: str,
) -> str | None:
    """Find the official footnote ID for a specific departure.

    The HTML uses direction labels like "KÖPRÜBAŞI KALKIŞ".
    Metadata has direction_name like "KÖPRÜBAŞI - ÜSKÜDAR CAMİİ ÖNÜ".
    We match by checking if the first part of metadata direction_name
    appears in the HTML direction label.

    Args:
        notes_dict: scraped {html_dir -> {day_type -> {time -> note_id}}}
        metadata: list of route metadata dicts
        direction: "G" or "D"
        day_type: "H", "C", or "P"
        departure_time: "HH:MM"

    Returns:
        The note_id string (e.g. "-1") or None
    """
    if not notes_dict or not metadata:
        return None

    # Build candidate start-names for this direction letter
    candidate_starts: list[str] = []
    for m in metadata:
        d_int = m.get("direction")
        letter = "D" if d_int == 1 else "G"
        if letter != direction:
            continue
        dn = (m.get("direction_name") or "").upper().strip()
        if not dn:
            continue
        # direction_name is "STOP_A - STOP_B", departure is FROM STOP_A
        first_part = dn.split(" - ")[0].strip()
        if first_part:
            candidate_starts.append(first_part)

    # Try to find a matching HTML direction
    for html_dir, day_dict in notes_dict.items():
        html_dir_upper = html_dir.upper()
        matched = any(start in html_dir_upper for start in candidate_starts)
        if not matched:
            continue
        if day_type in day_dict and departure_time in day_dict[day_type]:
            return day_dict[day_type][departure_time]

    # Fallback: if time is unique across ALL directions for this day_type
    all_matches: list[str] = []
    for day_dict in notes_dict.values():
        if day_type in day_dict and departure_time in day_dict[day_type]:
            all_matches.append(day_dict[day_type][departure_time])
    if len(all_matches) == 1:
        return all_matches[0]

    return None


IETT_BASE_URL = "https://iett.istanbul"
IETT_ANNOUNCEMENT_URL = "https://iett.istanbul/tr/Announcement"


def _parse_official_announcements_html(
    html: str, page: int, *, strict: bool = False
) -> dict[str, Any]:
    from app.services.iett_client import IettApiError  # noqa: PLC0415

    soup = BeautifulSoup(html, "html.parser")

    # Check total items input if present
    total_items = 0
    total_el = soup.select_one("input#totalItems")
    if total_el is not None:
        raw_total = str(total_el.get("value") or "").strip()
        if raw_total:
            try:
                parsed_total = int(raw_total)
            except ValueError as exc:
                if strict:
                    raise IettApiError("Invalid totalItems in IETT announcements HTML") from exc
                parsed_total = 0
            if parsed_total < 0:
                if strict:
                    raise IettApiError("Negative totalItems in IETT announcements HTML")
                parsed_total = 0
            total_items = parsed_total
        elif strict:
            raise IettApiError("Empty totalItems in IETT announcements HTML")

    rows = soup.select("a.mini-news-row")

    items: list[dict[str, str]] = []
    for a in rows:
        href = str(a.get("href", "")).strip()
        date_el = a.select_one(".date")
        info_el = a.select_one(".info")

        title = info_el.get_text(strip=True) if info_el else ""
        date_str = date_el.get_text(strip=True) if date_el else ""

        url, item_id = _validate_announcement_href(href)

        if title and url and item_id:
            items.append(
                {
                    "id": item_id,
                    "title": title,
                    "date": date_str,
                    "url": url,
                }
            )

    if strict:
        if rows and not items:
            raise IettApiError("Malformed IETT official announcements rows")
        if page == 0 and total_items > 0 and not items:
            raise IettApiError(
                "Contradictory IETT official announcements payload: totalItems > 0 with no rows"
            )
        if not items:
            visible_lower = _extract_visible_text_lower(soup)
            if _contains_html_error_marker(visible_lower):
                raise IettApiError("Unrecognized IETT official announcements HTML payload")
            if total_el is None:
                if len(visible_lower) > 200 or not any(
                    m in visible_lower for m in _ANNOUNCEMENTS_EMPTY_MARKERS
                ):
                    raise IettApiError("Unrecognized IETT official announcements HTML payload")
            elif visible_lower and (
                len(visible_lower) > 200
                or not any(m in visible_lower for m in _ANNOUNCEMENTS_EMPTY_MARKERS)
            ):
                raise IettApiError("Unrecognized IETT official announcements HTML payload")

    if total_items == 0 and items:
        total_items = len(items)

    return {
        "page": page,
        "total_items": total_items,
        "items": items,
    }


async def fetch_official_announcements(
    page: int = 0,
    session: aiohttp.ClientSession | None = None,
    *,
    raise_on_error: bool = False,
) -> dict[str, Any]:
    """Fetch official announcements from iett.istanbul via AJAX form endpoint.

    POST https://iett.istanbul/tr/Announcement with Page={page}&lngid=1.
    """
    from app.services.iett_client import IettApiError  # noqa: PLC0415

    payload = {"Page": str(page), "lngid": "1"}
    headers = {
        "User-Agent": settings.user_agent(via_proxy=False),
        **settings.contact_headers(),
        "X-Requested-With": "XMLHttpRequest",
    }

    close_session_at_end = False
    active_session: aiohttp.ClientSession
    if session is None:
        connector = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
        active_session = aiohttp.ClientSession(connector=connector)
        close_session_at_end = True
    else:
        active_session = session

    try:
        timeout = aiohttp.ClientTimeout(total=6.0, connect=2.0, sock_connect=2.0)
        async with _get_scraper_sem():
            async with active_session.post(
                IETT_ANNOUNCEMENT_URL,
                data=payload,
                headers=headers,
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    logger.warning("iett.istanbul announcements returned HTTP %s", resp.status)
                    if raise_on_error:
                        raise IettApiError(
                            f"iett.istanbul announcements returned HTTP {resp.status}"
                        )
                    return {"page": page, "total_items": 0, "items": []}
                html = await read_bounded_text(resp, errors="strict")

        return await asyncio.to_thread(
            _parse_official_announcements_html, html, page, strict=raise_on_error
        )
    except IettApiError:
        raise
    except Exception as exc:
        logger.warning("Failed to fetch/parse official announcements: %s", exc)
        if raise_on_error:
            raise IettApiError(f"Failed to fetch/parse official announcements: {exc}") from exc
        return {"page": page, "total_items": 0, "items": []}
    finally:
        if close_session_at_end:
            await active_session.close()
