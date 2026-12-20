"""Pure parsing functions — no async, no HTTP, no HA.

All functions take raw text (XML/HTML string) and return typed lists.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, cast
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup

from app.models.bus import Arrival, BusPosition
from app.models.garage import Garage
from app.models.route import Announcement, ScheduledDeparture
from app.models.stop import NearbyStop, RouteStop, StopDetail
from app.services.normalizers.plate import normalize_plate

_TEMPURI = "http://tempuri.org/"

# Kapı no (internal bus ID) pattern: one or more capital letters, optional dash, one or more digits.
# Covers all observed formats: A-001, C-325, C-123456, M-999, C1753 etc. (not vehicle license plates)
_KAPINO_RE = re.compile(r"\b[A-Z]+-?\d+\b")
_CLEAN_ID_RE = re.compile(r"[^A-Z0-9]")


def _normalize_kapino(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    k = raw.strip()
    if not k or not is_utf8_encodable(k):
        return ""
    if not _CLEAN_ID_RE.sub("", k.upper()):
        return ""
    m = re.match(r"^([A-Za-z]{1,2})(\d+)$", k)
    if m:
        return f"{m.group(1).upper()}-{m.group(2)}"
    return k.upper()


class SoapPayloadError(ValueError):
    """Raised when a SOAP XML envelope or its embedded JSON payload is malformed."""


def validate_utf8_text(text: str, field_name: str = "text") -> str:
    """Reject lone Unicode surrogates or unencodable strings before caching or serialization."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise SoapPayloadError(f"Invalid Unicode surrogate in {field_name}") from exc
    return text


_ERROR_VALUE_KEYS = frozenset(
    {
        "error",
        "err",
        "hata",
        "exception",
        "fault",
        "faultstring",
        "faultcode",
        "errormessage",
        "error_message",
    }
)
_ERROR_CODE_KEYS = frozenset({"errorcode", "error_code"})
_STATUS_KEYS = frozenset(
    {"status", "state", "result", "statuscode", "status_code", "httpstatus", "http_status"}
)
_STATUS_ERROR_VALUES = frozenset({"error", "fail", "failed", "failure"})
_SUCCESS_BOOL_KEYS = frozenset({"success", "issuccess", "is_success", "ok"})
_MOBIETT_ANN_FIELDS = ("HAT", "BILGI", "GUNCELLEME_SAATI")


def is_utf8_encodable(value: Any) -> bool:
    """Return True iff value is not a string containing lone Unicode surrogates."""
    if not isinstance(value, str):
        return True
    try:
        value.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def has_upstream_error_indicator(obj: dict[str, Any]) -> bool:
    """Return True if an upstream JSON object carries an explicit nonempty error indicator."""
    for raw_key, val in obj.items():
        if not isinstance(raw_key, str):
            continue
        lk = raw_key.strip().lower()
        if lk in _ERROR_VALUE_KEYS:
            if val not in (None, False, "", [], {}):
                return True
        elif lk in _ERROR_CODE_KEYS:
            if val not in (None, False, "", 0, "0", [], {}):
                return True
        elif lk in _STATUS_KEYS:
            if isinstance(val, bool):
                if val is False:
                    return True
            elif isinstance(val, int) and val >= 400:
                return True
            elif isinstance(val, float) and math.isfinite(val) and val.is_integer() and val >= 400:
                return True
            elif isinstance(val, str):
                sv = val.strip().lower()
                if sv in _STATUS_ERROR_VALUES:
                    return True
                if len(sv) <= 8 and re.fullmatch(r"\d{3}(?:\.0+)?", sv):
                    code_num = int(sv.split(".", 1)[0])
                    if 400 <= code_num <= 599:
                        return True
        elif lk in _SUCCESS_BOOL_KEYS:
            if val is False:
                return True
            if isinstance(val, int) and val == 0:
                return True
            if isinstance(val, float) and math.isfinite(val) and val == 0.0:
                return True
            if isinstance(val, str) and val.strip().lower() in (
                "false",
                "0",
                "no",
                "fail",
                "failed",
                "error",
            ):
                return True
    return False


def _parse_bounded_int(raw: Any, *, max_val: int = 10_000_000) -> int | None:
    """Parse a finite bounded non-negative integer string/number without overflowing."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 <= raw <= max_val else None
    if isinstance(raw, float):
        if not math.isfinite(raw):
            return None
        try:
            iv = int(raw)
        except (ValueError, OverflowError):
            return None
        return iv if 0 <= iv <= max_val else None
    if isinstance(raw, str):
        s = raw.strip()
        if not s or len(s) > 12 or not s.isascii() or not s.isdigit():
            return None
        try:
            iv = int(s)
        except (ValueError, OverflowError):
            return None
        return iv if 0 <= iv <= max_val else None
    return None


def validate_mobiett_announcement_item(item: Any) -> dict[str, str]:
    """Validate and normalize a single Mobiett `duyuru` record, raising SoapPayloadError on corruption."""
    if not isinstance(item, dict):
        raise SoapPayloadError("Malformed Mobiett announcement entry (not an object)")
    if has_upstream_error_indicator(item):
        raise SoapPayloadError("Mobiett announcement entry contains upstream error indicator")
    if not any(field in item for field in _MOBIETT_ANN_FIELDS):
        raise SoapPayloadError("Unrecognized Mobiett announcement object (missing expected fields)")

    normalized: dict[str, str] = {}
    for field in _MOBIETT_ANN_FIELDS:
        val = item.get(field)
        if val is None:
            normalized[field] = ""
            continue
        if not isinstance(val, str):
            raise SoapPayloadError(f"Malformed Mobiett announcement field {field}")
        validate_utf8_text(val, field)
        normalized[field] = val
    return normalized


def is_valid_coordinates(lat: Any, lon: Any) -> tuple[float, float] | None:
    """Validate and coerce finite, non-(0,0), in-range WGS-84 coordinates."""
    if lat is None or lon is None or isinstance(lat, bool) or isinstance(lon, bool):
        return None
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (math.isfinite(lat_f) and math.isfinite(lon_f)):
        return None
    if (lat_f == 0.0 and lon_f == 0.0) or not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
        return None
    return (lat_f, lon_f)


def is_valid_bus_position(bus: Any) -> bool:
    """Return True iff bus is a serializable BusPosition with valid normalized kapino and coordinates."""
    if not isinstance(bus, BusPosition):
        return False
    if not isinstance(bus.kapino, str) or not bus.kapino.strip():
        return False
    if not _CLEAN_ID_RE.sub("", bus.kapino.upper()):
        return False
    if is_valid_coordinates(bus.latitude, bus.longitude) is None:
        return False
    # Inspect fields directly via __dict__ instead of model_dump() to keep 7k-bus warm polls fast
    for val in bus.__dict__.values():
        if isinstance(val, str) and not is_utf8_encodable(val):
            return False
    return True


def _extract_soap_json(xml_text: str, result_tag: str) -> list[dict[str, Any]]:
    """Extract and JSON-parse the payload embedded inside a SOAP XML element."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    el = root.find(f".//{{{_TEMPURI}}}{result_tag}")
    if el is None or not el.text:
        return []
    try:
        data: Any = json.loads(el.text)
    except json.JSONDecodeError:
        return []
    return cast(list[dict[str, Any]], data) if isinstance(data, list) else []


def _extract_soap_json_strict(xml_text: str, result_tag: str) -> list[dict[str, Any]]:
    """Strictly extract and JSON-parse a SOAP JSON list payload, raising SoapPayloadError on corruption."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise SoapPayloadError(f"Malformed SOAP XML for {result_tag}: {exc}") from exc
    el = root.find(f".//{{{_TEMPURI}}}{result_tag}")
    if el is None:
        raise SoapPayloadError(f"Missing SOAP result element {result_tag}")
    if not el.text or not el.text.strip():
        raise SoapPayloadError(f"Empty SOAP payload inside {result_tag}")
    try:
        data: Any = json.loads(el.text)
    except (ValueError, RecursionError) as exc:
        raise SoapPayloadError(f"Invalid embedded JSON inside {result_tag}: {exc}") from exc
    if not isinstance(data, list):
        raise SoapPayloadError(f"Expected JSON list inside {result_tag}, got {type(data).__name__}")
    return cast(list[dict[str, Any]], data)


# ---------------------------------------------------------------------------
# 1. Fleet parsers
# ---------------------------------------------------------------------------


def parse_all_fleet_xml(xml_text: str) -> list[BusPosition]:
    """Parse GetFiloAracKonum_json SOAP response.

    Keys are CAPITALISED in this endpoint.
    """
    records = _extract_soap_json(xml_text, "GetFiloAracKonum_jsonResult")
    result: list[BusPosition] = []
    for r in records:
        if not isinstance(r, dict):
            continue
        try:
            kapino = _normalize_kapino(r.get("KapiNo"))
            coords = is_valid_coordinates(r.get("Enlem"), r.get("Boylam"))
            if not kapino or coords is None:
                continue
            latitude, longitude = coords
            # IETT API uses Turkish dotless-ı: key may be "Hız", "HIZ", or "Hiz"
            speed_raw = next(
                (r[k] for k in ("Hiz", "H\u0131z", "HIZ", "hiz", "h\u0131z") if k in r),
                None,
            )
            speed = (
                int(float(speed_raw))
                if speed_raw is not None and not isinstance(speed_raw, bool)
                else None
            )
            last_seen_raw = r.get("Saat", "")
            last_seen = last_seen_raw if isinstance(last_seen_raw, str) else ""
            operator_raw = r.get("Operator")
            operator = operator_raw if isinstance(operator_raw, str) else None
            route_raw = r.get("HatKodu") or r.get("HATKODU") or r.get("hatkodu") or None
            route_code = route_raw if isinstance(route_raw, str) else None
            bus = BusPosition(
                kapino=kapino,
                plate=normalize_plate(r.get("Plaka")),
                latitude=latitude,
                longitude=longitude,
                speed=speed,
                operator=operator,
                last_seen=last_seen,
                route_code=route_code,
            )
            if is_valid_bus_position(bus):
                result.append(bus)
        except (TypeError, ValueError, OverflowError):
            continue
    return result


def parse_route_fleet_xml(xml_text: str) -> list[BusPosition]:
    """Parse GetHatOtoKonum_json SOAP response.

    Keys are lowercase in this endpoint (different from all-fleet!).
    """
    records = _extract_soap_json(xml_text, "GetHatOtoKonum_jsonResult")
    result: list[BusPosition] = []
    for r in records:
        if not isinstance(r, dict):
            continue
        try:
            kapino = _normalize_kapino(r.get("kapino"))
            coords = is_valid_coordinates(r.get("enlem"), r.get("boylam"))
            if not kapino or coords is None:
                continue
            latitude, longitude = coords
            guzergah_raw = r.get("guzergahkodu")
            guzergah = guzergah_raw if isinstance(guzergah_raw, str) else ""
            # Extract G/D from e.g. "14M_G_D0" or "14M_D_D0"
            direction_letter: str | None = None
            parts = guzergah.split("_")
            for p in parts:
                if p in ("G", "D"):
                    direction_letter = p
                    break
            last_seen_raw = r.get("son_konum_zamani", "")
            last_seen = last_seen_raw if isinstance(last_seen_raw, str) else ""
            bus = BusPosition(
                kapino=kapino,
                latitude=latitude,
                longitude=longitude,
                last_seen=last_seen,
                route_code=r.get("hatkodu") if isinstance(r.get("hatkodu"), str) else None,
                route_name=r.get("hatad") if isinstance(r.get("hatad"), str) else None,
                direction=r.get("yon") if isinstance(r.get("yon"), str) else None,
                direction_letter=direction_letter,
                nearest_stop=(
                    r.get("yakinDurakKodu") if isinstance(r.get("yakinDurakKodu"), str) else None
                ),
            )
            if is_valid_bus_position(bus):
                result.append(bus)
        except (TypeError, ValueError, OverflowError):
            continue
    return result


# ---------------------------------------------------------------------------
# 2. Stop arrivals (HTML)
# ---------------------------------------------------------------------------

_HTML_NON_VISIBLE_TAGS = frozenset({"script", "style", "noscript", "template"})
_STATION_EMPTY_MARKERS = (
    "yaklaşan araç bulunamadı",
    "yaklasan arac bulunamadi",
    "yaklaşan araç yok",
    "yaklasan arac yok",
    "araç bulunamadı",
    "arac bulunamadi",
    "otobüs bulunamadı",
    "otobus bulunamadi",
    "hat bulunamadı",
    "hat bulunamadi",
    "sefer bulunamadı",
    "sefer bulunamadi",
    "kayıt bulunamadı",
    "kayit bulunamadi",
    "durak bilgisi bulunamadı",
    "veri bulunamadı",
    "veri bulunamadi",
)
_STATION_HEADER_PHRASES = (
    "duraktan geçen otobüsler",
    "duraktan gecen otobusler",
    "varış süresi",
    "varis suresi",
    "hat kodu",
    "yaklaşan otobüsler",
    "yaklasan otobusler",
    "yaklaşan araçlar",
    "yaklasan araclar",
)
_STATION_ERROR_WORDS_RE = re.compile(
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


def _contains_station_error_marker(text: str) -> bool:
    return bool(text and _STATION_ERROR_WORDS_RE.search(text))


def _is_legitimate_empty_station_html(
    soup: BeautifulSoup, *, allow_station_header: bool = False
) -> bool:
    """Return True only when a recognized station HTML widget is genuinely empty or has an empty-state message."""
    from bs4 import Comment, NavigableString  # noqa: PLC0415

    # Recognize ONLY explicit legitimate IETT station header labels (never error text like "Hata" or "Durak bilgisi alınamadı")
    valid_header_nodes: set[int] = set()
    if allow_station_header:
        for hdr in soup.select(".content-header"):
            hdr_txt = " ".join(hdr.get_text(" ", strip=True).lower().split())
            if not hdr_txt or (
                not _contains_station_error_marker(hdr_txt)
                and any(phrase in hdr_txt for phrase in _STATION_HEADER_PHRASES)
            ):
                valid_header_nodes.add(id(hdr))

    parts: list[str] = []
    for node in soup.descendants:
        if isinstance(node, Comment):
            continue
        if isinstance(node, NavigableString):
            parent = node.parent
            skip = False
            while parent is not None:
                if getattr(parent, "name", None) in _HTML_NON_VISIBLE_TAGS or (
                    allow_station_header and id(parent) in valid_header_nodes
                ):
                    skip = True
                    break
                parent = parent.parent
            if not skip:
                txt = str(node).strip()
                if txt:
                    parts.append(txt)
    visible = " ".join(parts).lower()
    if _contains_station_error_marker(visible):
        return False
    if not visible:
        return True
    return len(visible) <= 200 and any(m in visible for m in _STATION_EMPTY_MARKERS)


def parse_stop_arrivals_html(html: str, *, strict: bool = False) -> list[Arrival]:
    """Parse GetStationInfo HTML fragment into Arrival list.

    When `strict=True`, distinguishes legitimate empty arrival fragments from
    full error pages or unrecognized service-unavailable HTML.
    """
    if strict and html is not None:
        validate_utf8_text(html, "GetStationInfo HTML")
    soup = BeautifulSoup(html, "html.parser")
    result: list[Arrival] = []
    rows = soup.select("div.line-item div.content:not(.content-header)")
    for item in rows:
        route_el = item.select_one("span")
        b = item.select_one("b")
        p = item.select_one("p")
        if not route_el or not b or not p:
            continue
        route_code = route_el.text.strip()
        eta_raw = b.text.strip()
        if not route_code or not eta_raw:
            continue
        eta_match = re.search(r"(\d+)\s*dk", eta_raw)
        eta_minutes: int | None = None
        if eta_match:
            eta_minutes = _parse_bounded_int(eta_match.group(1), max_val=100_000)
            if eta_minutes is None:
                continue
        kapino_m = _KAPINO_RE.search(item.get_text(" ", strip=True))
        try:
            result.append(
                Arrival(
                    route_code=route_code,
                    destination=p.text.replace(b.text, "").strip(),
                    eta_minutes=eta_minutes,
                    eta_raw=eta_raw,
                    kapino=_normalize_kapino(kapino_m.group(0)) if kapino_m else None,
                )
            )
        except (TypeError, ValueError, OverflowError):
            continue
    if result or not strict:
        return result

    stripped = html.strip()
    if not stripped:
        return []

    # Present arrival row containers that failed to yield any valid Arrival indicate malformed markup
    if rows:
        raise SoapPayloadError("Malformed arrival row markup in GetStationInfo HTML")

    # Recognized empty fragment from IETT RouteStation station-info widget
    if soup.select_one("div.line-list, div.line-item, div.content-header") is not None:
        if _is_legitimate_empty_station_html(soup, allow_station_header=True):
            return []
        raise SoapPayloadError("Non-empty error or unrecognized content inside GetStationInfo HTML")

    # Unrecognized non-empty HTML (e.g. HTTP 200 service-unavailable / WAF / error page)
    raise SoapPayloadError("Unrecognized GetStationInfo HTML payload (missing station markup)")


# ---------------------------------------------------------------------------
# 3. Routes through a stop (HTML)
# ---------------------------------------------------------------------------


def parse_routes_from_html(html: str, *, strict: bool = False) -> set[str]:
    """Parse GetRouteByStation HTML fragment — returns set of route codes.

    When `strict=True`, distinguishes legitimate empty route fragments from
    full error pages or unrecognized service-unavailable HTML.
    """
    if strict and html is not None:
        validate_utf8_text(html, "GetRouteByStation HTML")
    soup = BeautifulSoup(html, "html.parser")
    routes = {
        span.text.strip()
        for item in soup.select("div.line-item")
        for span in item.select("a > span:first-child")
        if span.text.strip()
    }
    if routes or not strict:
        return routes

    stripped = html.strip()
    if not stripped:
        return set()

    # Present line-item nodes that failed to produce any route code indicate malformed markup
    if soup.select("div.line-item"):
        raise SoapPayloadError("Malformed div.line-item markup in GetRouteByStation HTML")

    # Recognized empty fragment from IETT RouteStation widget
    if soup.select_one("div.line-list") is not None:
        if _is_legitimate_empty_station_html(soup, allow_station_header=False):
            return set()
        raise SoapPayloadError(
            "Non-empty error or unrecognized content inside GetRouteByStation HTML"
        )

    # Any non-empty unrecognized markup (e.g., HTTP 200 service-unavailable / WAF / HTML error shell)
    raise SoapPayloadError("Unrecognized GetRouteByStation HTML payload (missing line-list markup)")


# ---------------------------------------------------------------------------
# 4. Schedule
# ---------------------------------------------------------------------------


def parse_route_schedule_xml(xml_text: str) -> list[ScheduledDeparture]:
    """Parse GetPlanlananSeferSaati_json SOAP response."""
    records = _extract_soap_json(xml_text, "GetPlanlananSeferSaati_jsonResult")
    result: list[ScheduledDeparture] = []
    _day_norm = {
        "I": "H",
        "\u0130": "H",
        "i": "H",
        "\u0131": "H",
    }  # İş günü → H (Hafta içi)
    for r in records:
        try:
            raw_day: str = str(r.get("SGUNTIPI") or "")
            result.append(
                ScheduledDeparture(
                    route_code=r.get("SHATKODU", ""),
                    route_name=r.get("HATADI", ""),
                    route_variant=r.get("SGUZERAH", ""),
                    direction=r.get("SYON", ""),
                    day_type=_day_norm.get(raw_day, raw_day),
                    service_type=r.get("SSERVISTIPI", ""),
                    departure_time=r.get("DT", ""),
                )
            )
        except (TypeError, ValueError):
            continue
    return result


# ---------------------------------------------------------------------------
# 5. Announcements
# ---------------------------------------------------------------------------


def parse_announcements_xml(xml_text: str, *, strict: bool = False) -> list[Announcement]:
    """Parse GetDuyurular_json SOAP response."""
    records = (
        _extract_soap_json_strict(xml_text, "GetDuyurular_jsonResult")
        if strict
        else _extract_soap_json(xml_text, "GetDuyurular_jsonResult")
    )
    result: list[Announcement] = []
    for r in records:
        if not isinstance(r, dict):
            if strict:
                raise SoapPayloadError("Announcement entry in SOAP JSON is not an object")
            continue
        if strict:
            if has_upstream_error_indicator(r):
                raise SoapPayloadError("Announcement record contains upstream error indicator")
            raw_hatkodu = r.get("HATKODU")
            raw_mesaj = r.get("MESAJ")
            if not isinstance(raw_hatkodu, str) or not isinstance(raw_mesaj, str):
                raise SoapPayloadError(
                    "Announcement record missing required string fields HATKODU/MESAJ"
                )
            raw_hat = r.get("HAT")
            raw_tip = r.get("TIP")
            raw_upd = r.get("GUNCELLEME_SAATI")
            for field_name, field_val in (
                ("HAT", raw_hat),
                ("TIP", raw_tip),
                ("GUNCELLEME_SAATI", raw_upd),
            ):
                if field_val is not None and not isinstance(field_val, str):
                    raise SoapPayloadError(
                        f"Announcement record field {field_name} must be string or null"
                    )
            validate_utf8_text(raw_hatkodu, "HATKODU")
            validate_utf8_text(raw_mesaj, "MESAJ")
            if raw_hat is not None:
                validate_utf8_text(raw_hat, "HAT")
            if raw_tip is not None:
                validate_utf8_text(raw_tip, "TIP")
            if raw_upd is not None:
                validate_utf8_text(raw_upd, "GUNCELLEME_SAATI")
            try:
                result.append(
                    Announcement(
                        route_code=raw_hatkodu,
                        route_name=raw_hat or "",
                        type=raw_tip or "",
                        updated_at=raw_upd or "",
                        message=raw_mesaj,
                    )
                )
            except (TypeError, ValueError) as exc:
                raise SoapPayloadError(f"Malformed announcement record: {exc}") from exc
            continue
        try:
            result.append(
                Announcement(
                    route_code=r.get("HATKODU", ""),
                    route_name=r.get("HAT") or "",
                    type=r.get("TIP") or "",
                    updated_at=r.get("GUNCELLEME_SAATI") or "",
                    message=r.get("MESAJ", ""),
                )
            )
        except (TypeError, ValueError):
            continue
    return result


# ---------------------------------------------------------------------------
# 6. Route stops (pure XML — NOT soap-wrapped JSON)
# ---------------------------------------------------------------------------


def _findtext_multi(el: ET.Element, *candidates: str) -> str | None:
    """Return the first non-empty text from a list of candidate tag names (tries bare and ns-prefixed)."""
    for tag in candidates:
        for variant in (tag, f"{{{_TEMPURI}}}{tag}"):
            val = el.findtext(variant)
            if val and val.strip():
                return val.strip()
    return None


def parse_route_stops_xml(xml_text: str) -> list[RouteStop]:
    """Parse DurakDetay_GYY SOAP response.

    Returns real XML (NewDataSet/Table), NOT JSON-in-XML.
    The .NET DataSet serializer may or may not propagate the tempuri
    namespace into child elements, so we try both variants.
    Coordinate fields vary: XKOORDINATI/YKOORDINATI or XKOORT/YKOORT.
    X = longitude, Y = latitude.
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    ns = _TEMPURI
    # Collect Table elements — try ns-prefixed first, then bare
    tables = list(root.iter(f"{{{ns}}}Table")) or list(root.iter("Table"))
    result: list[RouteStop] = []
    for table in tables:
        try:
            x = _findtext_multi(table, "XKOORDINATI", "XKOORT", "CX")  # longitude
            y = _findtext_multi(table, "YKOORDINATI", "YKOORT", "CY")  # latitude
            if not x or not y:
                continue
            result.append(
                RouteStop(
                    route_code=_findtext_multi(table, "HATKODU") or "",
                    direction=_findtext_multi(table, "YON") or "",
                    sequence=int(_findtext_multi(table, "SIRANO", "SIRA") or 0),
                    stop_code=_findtext_multi(table, "DURAKKODU") or "",
                    stop_name=_findtext_multi(table, "DURAKADI") or "",
                    latitude=float(y),
                    longitude=float(x),
                    district=_findtext_multi(table, "ILCEADI"),
                )
            )
        except (TypeError, ValueError):
            continue
    return result


# ---------------------------------------------------------------------------
# 6.5. Route stops (HTML — GetStationForRoute)
# ---------------------------------------------------------------------------


def parse_route_stops_html(
    html: str, hat_kodu: str = "", *, strict: bool = False
) -> list[dict[str, Any]]:
    """Parse GetStationForRoute HTML fragment.

    Returns a single flat list of stop dicts collected from both direction
    columns in document order.  Each dict includes a ``direction`` field
    indicating which column (departure terminal name) the stop belongs to.
    Coordinates are NOT in the HTML — the caller (IettClient) enriches them
    from the in-memory stop index.

    When ``strict=True``, distinguishes recognized empty route-stops markup
    from HTTP 200 error/WAF HTML pages or malformed ``div.line-pass-item`` nodes.
    """
    if strict and html is not None:
        validate_utf8_text(html, "GetStationForRoute HTML")
    soup = BeautifulSoup(html, "html.parser")
    result: list[dict[str, Any]] = []
    for col in soup.select("div.col-md-6"):
        header_el = col.select_one("div.line-pass-header")
        if not header_el:
            continue
        header_text = header_el.get_text(strip=True)
        # "ŞAHİNKAYA GARAJI KALKIŞ" → "ŞAHİNKAYA GARAJI"
        direction = header_text.removesuffix(" KALKIŞ").strip()
        for item in col.select("div.line-pass-item"):
            a = item.select_one("a[href]")
            p = item.select_one("p")
            if not a or not p:
                continue
            href = str(a.get("href", ""))
            dkod_match = re.search(r"dkod=(\d+)", href)
            if not dkod_match:
                continue
            stop_code = dkod_match.group(1)
            span = p.select_one("span")
            district: str | None = None
            if span:
                district = span.get_text(strip=True).lstrip("- ").strip() or None
                span.decompose()
            full_text = p.get_text(strip=True)  # "1. STOP NAME"
            seq_match = re.match(r"^(\d+)\.\s*(.*)", full_text)
            if not seq_match:
                continue
            seq_num = _parse_bounded_int(seq_match.group(1), max_val=100_000)
            if seq_num is None:
                continue
            result.append(
                {
                    "route_code": hat_kodu,
                    "direction": direction,
                    "sequence": seq_num,
                    "stop_code": stop_code,
                    "stop_name": seq_match.group(2).strip(),
                    "district": district,
                }
            )
    if result or not strict:
        return result

    stripped = html.strip()
    if not stripped:
        return []
    if soup.select("div.line-pass-item"):
        raise SoapPayloadError("Malformed div.line-pass-item markup in GetStationForRoute HTML")
    if soup.select_one("div.line-pass, div.line-pass-list, div.line-pass-header") is not None:
        if _is_legitimate_empty_station_html(soup, allow_station_header=False):
            return []
        raise SoapPayloadError(
            "Non-empty error or unrecognized content inside GetStationForRoute HTML"
        )
    raise SoapPayloadError(
        "Unrecognized GetStationForRoute HTML payload (missing route stop markup)"
    )


# ---------------------------------------------------------------------------
# 7. Stop search (JSON — already dict from caller)
# ---------------------------------------------------------------------------


def parse_search_results(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse GetSearchItems JSON response — returns stops only."""
    return [
        {
            "dcode": str(item["Stationcode"]),
            "name": item["Name"],
            "path": item.get("Path"),
        }
        for item in raw.get("list", [])
        if "StationDetail" in (item.get("Path") or "")
    ]


def parse_route_search_results(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse GetSearchItems JSON response — returns routes only.

    Routes have Path=/RouteDetail and Stationcode=0.
    The route code is in the Code field (not wrapped in HTML for routes).
    """
    results: list[dict[str, Any]] = []
    for item in raw.get("list", []):
        path = item.get("Path") or ""
        if "RouteDetail" not in path:
            continue
        # Extract hat_kodu from Path: /RouteDetail?hkod=500T&...
        hat_kodu = item.get("Code", "").strip()
        # Code may contain HTML for stops but is plain text for routes
        if "<" in hat_kodu:
            continue
        results.append(
            {
                "hat_kodu": hat_kodu,
                "name": item.get("Name", ""),
            }
        )
    return results


# ---------------------------------------------------------------------------
# 8. Route metadata (GetAllRoute — JSON list)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 9. Garages (GetGaraj_json — HatDurakGuzergah.asmx)
# ---------------------------------------------------------------------------


def _coord_float(el: dict[str, Any], *keys: str) -> float | None:
    """Try multiple key names and return first parseable float."""
    for k in keys:
        raw = el.get(k)
        if raw is not None:
            try:
                v = float(str(raw).replace(",", "."))
                if v != 0.0:
                    return v
            except ValueError:
                continue
    return None


def parse_garages_xml(xml_text: str) -> list[Garage]:
    """Parse GetGaraj_json SOAP response."""
    records = _extract_soap_json(xml_text, "GetGaraj_jsonResult")
    result: list[Garage] = []
    for r in records:
        try:
            # Try various name key conventions
            name = (
                r.get("GarajAdi") or r.get("GarajAd") or r.get("GARAJ_ADI") or r.get("Adi") or ""
            ).strip()
            if not name:
                continue
            code = r.get("GarajKodu") or r.get("GarajNo") or r.get("GARAJ_KODU") or None
            if code:
                code = str(code).strip() or None
            # Coordinates: IETT sometimes uses Boylam/Enlem, sometimes KoordinatX/Y
            # X=longitude, Y=latitude
            lon = _coord_float(r, "KoordinatX", "Boylam", "X", "boylam")
            lat = _coord_float(r, "KoordinatY", "Enlem", "Y", "enlem")
            if lat is None or lon is None:
                continue
            result.append(Garage(code=code, name=name, latitude=lat, longitude=lon))
        except (TypeError, ValueError):
            continue
    return result


# ---------------------------------------------------------------------------
# 10. Stop detail (GetDurak_json — HatDurakGuzergah.asmx)
# ---------------------------------------------------------------------------


def parse_stop_detail_xml(xml_text: str, dcode: str) -> StopDetail | None:
    """Parse GetDurak_json SOAP response into a StopDetail."""
    records = _extract_soap_json(xml_text, "GetDurak_jsonResult")
    if not records:
        return None
    r = records[0]
    try:
        name = (
            r.get("DurakAdi") or r.get("DURAK_ADI") or r.get("Ad") or r.get("SDURAKADI") or ""
        ).strip()
        if not name:
            return None
        # Some responses use WKT KOORDINAT, others use separate KoordinatX/Y
        coord_str: str = str(r.get("KOORDINAT", ""))
        wkt_m = _POINT_RE.match(coord_str)
        if wkt_m:
            lon = float(wkt_m.group(1))
            lat = float(wkt_m.group(2))
        else:
            lon = _coord_float(r, "KoordinatX", "Boylam", "X", "boylam")
            lat = _coord_float(r, "KoordinatY", "Enlem", "Y", "enlem")
        return StopDetail(
            dcode=dcode,
            name=name,
            latitude=lat,
            longitude=lon,
            direction=((r.get("SYON") or "").strip() or None),
        )
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 11. All stops bulk dump (GetDurak_json — empty DurakKodu)
# ---------------------------------------------------------------------------

_POINT_RE = re.compile(r"POINT \(([\d.]+) ([\d.]+)\)")


def _clean_opt_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s or None


def _parse_akilli_flag(val: Any) -> bool | None:
    """Convert GetDurak_json AKILLI flag ('VAR'/'YOK'/bool/0/1) to bool | None."""
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        upper = val.strip().upper()
        if upper in ("VAR", "TRUE", "1", "EVET"):
            return True
        if upper in ("YOK", "FALSE", "0", "HAYIR"):
            return False
    return None


def _extract_stop_info_fields(r: dict[str, Any], dcode: str) -> dict[str, Any]:
    """Extract StopInfo-compatible physical metadata from a GetDurak_json record."""
    return {
        "dcode": dcode,
        "ilce": _clean_opt_str(r.get("ILCEADI")),
        "fiziki_durum": _clean_opt_str(r.get("FIZIKI")),
        "akilli_durak": _parse_akilli_flag(r.get("AKILLI")),
        "durak_tipi": _clean_opt_str(r.get("DURAK_TIPI")),
        "engelli_kullanim": _clean_opt_str(r.get("ENGELLIKULLANIM")),
    }


def parse_stop_info_soap_json(xml_text: str, dcode: str) -> dict[str, Any] | None:
    """Parse GetDurak_json SOAP response into StopInfo-compatible metadata dict."""
    records = _extract_soap_json(xml_text, "GetDurak_jsonResult")
    if not records:
        return None
    r = records[0]
    if not isinstance(r, dict):
        return None
    return _extract_stop_info_fields(r, dcode)


def parse_all_stops_json(xml_text: str) -> list[NearbyStop]:
    """Parse GetDurak_json (empty DurakKodu) → full stop catalogue.

    Each record has:
      SDURAKKODU  – int stop code
      SDURAKADI   – str stop name
      KOORDINAT   – WKT "POINT (lon lat)"
      ILCEADI     – district name
      SYON        – str direction/terminus label (optional, may be absent or blank)
    """
    records = _extract_soap_json(xml_text, "GetDurak_jsonResult")
    result: list[NearbyStop] = []
    for r in records:
        try:
            coord_str = r.get("KOORDINAT", "")
            m = _POINT_RE.match(coord_str)
            if not m:
                continue
            lon = float(m.group(1))
            lat = float(m.group(2))
            stop_code = str(r.get("SDURAKKODU", "")).strip()
            if not stop_code:
                continue
            stop = NearbyStop(
                stop_code=stop_code,
                stop_name=(r.get("SDURAKADI") or "").strip(),
                latitude=lat,
                longitude=lon,
                district=(r.get("ILCEADI") or None),
                direction=((r.get("SYON") or "").strip() or None),
            )
            meta = _extract_stop_info_fields(r, stop_code)
            if any(
                meta.get(k) is not None
                for k in ("fiziki_durum", "akilli_durak", "durak_tipi", "engelli_kullanim")
            ):
                stop._stop_meta = meta
            result.append(stop)
        except (TypeError, ValueError):
            continue
    return result


# ---------------------------------------------------------------------------
# 12. Route metadata (GetAllRoute — JSON list)
# ---------------------------------------------------------------------------


def parse_route_metadata_json(raw: list[Any] | dict[str, Any]) -> list[dict[str, Any]]:
    """Parse GetAllRoute JSON response.

    Confirmed live fields (2026-02-27):
      GUZERGAH_ADI, GUZERGAH_GUZERGAH_KODU, GUZERGAH_YON,
      GUZERGAH_DEPAR_NO, GUZERGAH_GUZERGAH_ADI
    HAT_HAT_ADI and HAT_HAT_KODU are always null — ignore.
    """
    if isinstance(raw, dict):
        raw = [raw]
    results: list[dict[str, Any]] = []
    for r in raw:
        try:
            raw_dn = (r.get("GUZERGAH_GUZERGAH_ADI") or "").strip()
            direction_name = re.sub(r"\s+", " ", re.sub(r"\s*-\s*", " - ", raw_dn)).strip()
            results.append(
                {
                    "direction_name": direction_name,
                    "full_name": (r.get("GUZERGAH_ADI") or "").strip(),
                    "variant_code": r.get("GUZERGAH_GUZERGAH_KODU") or "",
                    "direction": int(r.get("GUZERGAH_YON") or 0),
                    "depar_no": int(r.get("GUZERGAH_DEPAR_NO") or 0),
                }
            )
        except (TypeError, ValueError):
            continue
    return results


# ---------------------------------------------------------------------------
# 13. Mobiett JSON API Parsers
# ---------------------------------------------------------------------------


def parse_mobiett_buses(raw: list[dict[str, Any]]) -> list[BusPosition]:
    """Parse 'ybs' point-passing live fleet data into BusPosition models."""
    result: list[BusPosition] = []
    for r in raw:
        try:
            guzergah = r.get("K_GUZERGAH_GUZERGAHKODU") or ""
            direction_letter: str | None = None
            route_code: str | None = None
            parts = guzergah.split("_")
            if len(parts) > 0:
                route_code = parts[0]
            if len(parts) > 1 and parts[1] in ("G", "D"):
                direction_letter = parts[1]

            result.append(
                BusPosition(
                    kapino=_normalize_kapino(r.get("K_ARAC_KAPINUMARASI")),
                    plate=None,  # Mobiett JSON API does not provide license plates
                    latitude=float(r.get("ENLEM", 0)),
                    longitude=float(r.get("BOYLAM", 0)),
                    last_seen=r.get("SISTEMSAATI", ""),
                    route_code=route_code,
                    direction_letter=direction_letter,
                )
            )
        except (TypeError, ValueError):
            continue
    return result


def _parse_optional_coord(val: Any) -> float | None:
    if val is None or val == "":
        return None
    f = float(val)
    return f if f != 0.0 else None


def parse_mobiett_stop(raw: dict[str, Any]) -> StopDetail | None:
    """Parse 'mainGetBusStop' JSON response into StopDetail."""
    try:
        geoloc = raw.get("DURAK_GEOLOC") or {}
        lat = geoloc.get("y")
        lon = geoloc.get("x")
        return StopDetail(
            dcode=str(raw.get("DURAK_DURAK_KODU", "")),
            name=raw.get("DURAK_ADI", ""),
            latitude=_parse_optional_coord(lat),
            longitude=_parse_optional_coord(lon),
            direction=raw.get("DURAK_YON_BILGISI"),
        )
    except (TypeError, ValueError):
        return None


def parse_route_info_soap_json(xml_text: str, hat_kodu: str) -> dict[str, Any] | None:
    """Parse GetHat_json SOAP response into RouteInfo-compatible metadata dict.

    Note: ``SEFER_SURESI`` in GetHat_json represents round-trip duration in minutes;
    dividing by 2 approximates the one-way ``trip_duration_min`` shown by RouteDetail.
    """
    records = _extract_soap_json(xml_text, "GetHat_jsonResult")
    if not records:
        return None
    target = hat_kodu.strip().upper()
    record = next(
        (
            r
            for r in records
            if isinstance(r, dict) and str(r.get("SHATKODU") or "").strip().upper() == target
        ),
        None,
    )
    if record is None and len(records) == 1 and isinstance(records[0], dict):
        sole_code = str(records[0].get("SHATKODU") or "").strip().upper()
        if not sole_code or sole_code == target:
            record = records[0]
    if not record:
        return None

    trip_duration_min: int | None = None
    raw_duration = record.get("SEFER_SURESI")
    if raw_duration is not None:
        try:
            round_trip = float(raw_duration)
            if round_trip > 0:
                trip_duration_min = max(1, round(round_trip / 2.0))
        except (TypeError, ValueError):
            pass

    tarife = (str(record.get("TARIFE") or "")).strip() or None
    details: list[str] = []
    raw_len = record.get("HAT_UZUNLUGU")
    if raw_len is not None:
        try:
            dist = float(raw_len)
            if dist > 0:
                details.append(f"Hat Uzunluğu: {dist:.2f} km")
        except (TypeError, ValueError):
            pass

    return {
        "hat_kodu": hat_kodu,
        "trip_duration_min": trip_duration_min,
        "hat_tipi": None,
        "tarife": tarife,
        "details": details,
    }
