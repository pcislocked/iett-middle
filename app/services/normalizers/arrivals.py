"""Arrival normalizers — raw API item → CanonicalArrival.

Sources:
  ntcapi ybs          — ``from_ntcapi_ybs(item)``
  IETT HTML scrape    — ``from_iett_html(item)``  (item is Arrival.model_dump())
"""

from __future__ import annotations

import re
from typing import Any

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
        usb/wifi/klima/engelli → amenities
    """
    lat, lon = _parse_son_konum(item.get("son_konum"))
    return CanonicalArrival(
        route_code=_safe_text(item.get("hatkodu")),
        destination=clean_destination(
            _safe_text(item.get("hattip")) or _safe_text(item.get("hatadi"))
        ),
        eta_minutes=_safe_int(item.get("dakika")),
        eta_raw=_safe_text(item.get("saat")),
        kapino=_normalize_kapino(item.get("kapino")),
        plate=None,  # enriched by caller from fleet store
        lat=lat,
        lon=lon,
        speed_kmh=_safe_int(item.get("son_hiz")),
        last_seen_ts=item.get("son_konum_saati") or None,
        amenities=Amenities(
            usb=_safe_bool(item.get("usb")),
            wifi=_safe_bool(item.get("wifi")),
            ac=_safe_bool(item.get("klima")),
            accessible=_safe_bool(item.get("engelli")),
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
        amenities=Amenities(usb=None, wifi=None, ac=None, accessible=None),
        _source="iett_html",
    )


# ---------------------------------------------------------------------------
# Helpers (module-private)
# ---------------------------------------------------------------------------


def _safe_text(value: Any) -> str:
    """Convert a string or bounded finite non-zero scalar to stripped text, else ''."""
    import math

    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, int):
        if value == 0 or not (-10_000_000 <= value <= 10_000_000):
            return ""
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value) or value == 0.0 or not (-10_000_000 <= value <= 10_000_000):
            return ""
        return str(int(value)) if value.is_integer() else str(value)
    return ""


def _safe_int(value: Any) -> int | None:
    import math

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if -10_000_000 <= value <= 10_000_000 else None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        try:
            iv = int(value)
        except (ValueError, OverflowError):
            return None
        return iv if -10_000_000 <= iv <= 10_000_000 else None
    if isinstance(value, str):
        s = value.strip()
        if not s or len(s) > 32:
            return None
        try:
            iv = int(s)
            return iv if -10_000_000 <= iv <= 10_000_000 else None
        except ValueError:
            try:
                f = float(s)
                if not math.isfinite(f):
                    return None
                iv = int(f)
                return iv if -10_000_000 <= iv <= 10_000_000 else None
            except (ValueError, OverflowError):
                return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _safe_bool(value: Any) -> bool | None:
    """Convert finite 0/1 int/float/string flag to bool, or None if absent/invalid."""
    import math

    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value) if -10_000_000 <= value <= 10_000_000 else None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        try:
            iv = int(value)
        except (ValueError, OverflowError):
            return None
        return bool(iv) if -10_000_000 <= iv <= 10_000_000 else None
    if isinstance(value, str):
        s = value.strip()
        if not s or len(s) > 32:
            return None
        sl = s.lower()
        if sl in ("true", "yes"):
            return True
        if sl in ("false", "no"):
            return False
        try:
            iv = int(s)
            return bool(iv) if -10_000_000 <= iv <= 10_000_000 else None
        except ValueError:
            try:
                f = float(s)
                if not math.isfinite(f):
                    return None
                iv = int(f)
                return bool(iv) if -10_000_000 <= iv <= 10_000_000 else None
            except (ValueError, OverflowError):
                return None
    try:
        iv = int(value)
        return bool(iv) if -10_000_000 <= iv <= 10_000_000 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_son_konum(value: Any) -> tuple[float | None, float | None]:
    """Parse ntcapi ``son_konum`` string into ``(lat, lon)``.

    Upstream currently emits longitude-first and latitude-second values,
    historically as ``"lon,lat"`` and now also as ``"lon;lat"``.
    We return ``(lat, lon)`` in the conventional order.
    """
    import math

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
        if not (math.isfinite(lat) and math.isfinite(lon)):
            return None, None
        return lat, lon
    except (IndexError, ValueError, OverflowError):
        return None, None


def _normalize_kapino(raw: Any) -> str | None:
    """Ensure kapino is a valid alphanumeric string following the X-ZZZZ pattern if applicable."""
    if not isinstance(raw, str):
        return None
    k = raw.strip()
    if not k or not re.sub(r"[^A-Z0-9]", "", k.upper()):
        return None
    m = re.match(r"^([A-Za-z]{1,2})(\d+)$", k)
    if m:
        return f"{m.group(1).upper()}-{m.group(2)}"
    return k.upper()
