"""Arrival normalizers — raw API item → CanonicalArrival.

Sources:
  ntcapi ybs          — ``from_ntcapi_ybs(item)``
  IETT HTML scrape    — ``from_iett_html(item)``  (item is Arrival.model_dump())
"""

from __future__ import annotations

import re
from typing import Any, Literal

from app.models.canonical import Amenities, CanonicalArrival


def clean_destination(raw: Any) -> str:
    """Normalize destination string: collapse multiple whitespace, standardize ' - ' separator.

    Examples:
        "VADİ -  TAKSİM" -> "VADİ - TAKSİM"
        "VADİ -" -> "VADİ -"
        "- TAKSİM" -> "- TAKSİM"
        " - " -> ""
    """
    if not raw:
        return ""
    s = re.sub(r"\s+", " ", str(raw)).strip()
    if not s or s == "-":
        return ""
    s = re.sub(r"(\s*-\s*)+", " - ", s).strip()
    if s == "-":
        return ""
    return s


def is_destination_incomplete(raw: Any) -> bool:
    """Return True if destination is empty, only hyphens, or has trailing/leading hyphens (truncated).

    Examples:
        "" -> True
        "VADİ -" -> True
        "- TAKSİM" -> True
        "VADİ" -> False (single-segment destination is valid)
        "VADİ - TAKSİM" -> False
    """
    if not raw:
        return True
    s = str(raw).strip()
    if not s or s == "-":
        return True
    if s.endswith("-") or s.startswith("-"):
        return True
    return False


def from_ntcapi_ybs(item: dict[str, Any]) -> CanonicalArrival:
    """Normalise one record from the ntcapi ``ybs`` stop-arrivals response.

    Field mapping::

        hatkodu          → route_code
        hattip / hatadi  → destination
        dakika           → eta_minutes  (int or None)
        saat             → eta_raw
        kapino           → kapino
        son_konum        → "lon,lat" string  →  lat, lon  (NOTE: swapped!)
        son_hiz          → speed_kmh
        son_konum_saati  → last_seen_ts
        guzergah         → route_variant
        tahmintipi       → prediction_type (1 → "live", 0 → "scheduled")
        stopOrder        → stop_order
        usb/wifi/klima/engelli/bisiklet → amenities
    """
    lat, lon = _parse_son_konum(item.get("son_konum"))
    route_variant = str(item.get("guzergah") or "").strip() or None
    hattip_clean = clean_destination(item.get("hattip") or "")
    hatadi_clean = clean_destination(item.get("hatadi") or "")
    if hattip_clean and not is_destination_incomplete(hattip_clean):
        destination = hattip_clean
        destination_is_directional = True
    elif hatadi_clean:
        destination = hatadi_clean
        destination_is_directional = False
    else:
        destination = hattip_clean
        destination_is_directional = False
    return CanonicalArrival(
        route_code=str(item.get("hatkodu") or ""),
        destination=destination,
        eta_minutes=_safe_int(item.get("dakika")),
        eta_raw=str(item.get("saat") or ""),
        kapino=_normalize_kapino(item.get("kapino")),
        plate=None,  # enriched by caller from fleet store
        lat=lat,
        lon=lon,
        speed_kmh=_safe_int(item.get("son_hiz")),
        last_seen_ts=item.get("son_konum_saati") or None,
        route_variant=route_variant,
        prediction_type=_parse_prediction_type(item.get("tahmintipi")),
        stop_order=_safe_int(item.get("stopOrder")),
        data_source="ntcapi_ybs",
        destination_is_directional=destination_is_directional,
        amenities=Amenities(
            usb=_safe_bool(item.get("usb")),
            wifi=_safe_bool(item.get("wifi")),
            ac=_safe_bool(item.get("klima")),
            accessible=_safe_bool(item.get("engelli")),
            bicycle=_safe_bool(item.get("bisiklet")),
        ),
        _source="ntcapi_ybs",
    )


def from_iett_html(item: dict[str, Any]) -> CanonicalArrival:
    """Normalise one Arrival model_dump() from the IETT HTML parser.

    The HTML source never provides live position or amenity data —
    positional fields are set to None and ``amenities`` is an ``Amenities``
    instance with all flags set to None.
    """
    return CanonicalArrival(
        route_code=str(item.get("route_code") or ""),
        destination=clean_destination(item.get("destination") or ""),
        eta_minutes=item.get("eta_minutes"),
        eta_raw=str(item.get("eta_raw") or ""),
        kapino=_normalize_kapino(item.get("kapino")),
        plate=None,
        lat=item.get("lat"),
        lon=item.get("lon"),
        speed_kmh=item.get("speed_kmh"),
        last_seen_ts=item.get("last_seen_ts"),
        route_variant=None,
        prediction_type=None,
        stop_order=None,
        data_source="iett_html",
        destination_is_directional=False,
        amenities=Amenities(usb=None, wifi=None, ac=None, accessible=None, bicycle=None),
        _source="iett_html",
    )


# ---------------------------------------------------------------------------
# Helpers (module-private)
# ---------------------------------------------------------------------------


def _parse_prediction_type(value: Any) -> Literal["live", "scheduled"] | None:
    """Map ntcapi ybs ``tahmintipi`` flag (1/'1' -> 'live', 0/'0' -> 'scheduled')."""
    if value is None or isinstance(value, bool):
        return None
    s = str(value).strip()
    if s == "1":
        return "live"
    if s == "0":
        return "scheduled"
    return None


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_bool(value: Any) -> bool | None:
    """Convert 0/1 int flag to bool, or None if absent."""
    if value is None:
        return None
    try:
        return bool(int(value))
    except (TypeError, ValueError):
        return None


def _parse_son_konum(value: Any) -> tuple[float | None, float | None]:
    """Parse ntcapi ``son_konum`` string into ``(lat, lon)``.

    Upstream currently emits longitude-first and latitude-second values,
    historically as ``"lon,lat"`` and now also as ``"lon;lat"``.
    We return ``(lat, lon)`` in the conventional order.
    """
    if not value:
        return None, None
    try:
        text = str(value).strip()
        if not text:
            return None, None

        # ntcapi uses both comma and semicolon separators in production.
        parts = re.split(r"[;,]", text)
        if len(parts) < 2:
            return None, None

        lon = float(parts[0].strip())
        lat = float(parts[1].strip())
        return lat, lon
    except (IndexError, ValueError):
        return None, None


def _normalize_kapino(raw: Any) -> str | None:
    """Ensure kapino follows the X-ZZZZ pattern if applicable."""
    k = str(raw or "").strip()
    if not k:
        return None
    m = re.match(r"^([A-Za-z]{1,2})(\d+)$", k)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    return k
