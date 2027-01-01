"""Raw HTTP client for all IETT and IBB APIs.

Each public method returns parsed model objects.
Raises IettApiError on any HTTP or parsing failure.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import aiohttp

from app.config import settings
from app.models.bus import Arrival, BusPosition
from app.models.garage import Garage
from app.models.route import (
    Announcement,
    RouteMetadata,
    RouteSearchResult,
    ScheduledDeparture,
)
from app.models.stop import NearbyStop, RouteStop, StopDetail, StopSearchResult
from app.services.iett_parser import (
    parse_all_fleet_xml,
    parse_all_stops_json,
    parse_announcements_xml,
    parse_garages_xml,
    parse_route_fleet_xml,
    parse_route_info_soap_json,
    parse_route_metadata_json,
    parse_route_schedule_xml,
    parse_route_stops_html,
    parse_route_stops_xml,
    parse_routes_from_html,
    parse_stop_arrivals_html,
    parse_stop_detail_xml,
    parse_stop_info_soap_json,
)
from app.utils.http import read_bounded_text
from app.utils.search_normalize import turkish_upper

_VALID_DCODE = re.compile(r"^\d{6}$")

logger = logging.getLogger(__name__)

_SOAP_ENV = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
    ' xmlns:xsd="http://www.w3.org/2001/XMLSchema"'
    ' xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
    "<soap:Body>{body}</soap:Body></soap:Envelope>"
)


class IettApiError(Exception):
    """Raised when an IETT API call fails."""


def _is_test_mode() -> bool:
    return settings.environment == "development" or getattr(settings, "allow_test_backdoors", False)


def _parse_route_info_html(html: str, hat_kodu: str) -> dict[str, Any]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    info: dict[str, Any] = {
        "hat_kodu": hat_kodu,
        "trip_duration_min": None,
        "hat_tipi": None,
        "tarife": None,
        "details": [],
    }

    headers = soup.find_all("div", class_="departure-times-header")
    for header in headers:
        header_text = header.get_text()
        if "HAT BİLGİSİ" not in header_text and "Hat Tipi" not in header_text:
            continue

        for p_tag in header.find_all("p"):
            text = p_tag.get_text(separator=" ", strip=True)
            if text:
                info["details"].append(text.replace(" :", ":").replace(" : ", ": "))

            b_tag = p_tag.find("b")
            if not b_tag:
                continue
            key = b_tag.get_text(strip=True).replace(":", "")
            val = b_tag.next_sibling
            if val and isinstance(val, str):
                val = val.strip()
                if "Tek Yön Sefer Süresi" in key or "Tek yön sefer süresi" in key:
                    try:
                        info["trip_duration_min"] = int(val.split()[0])
                    except Exception:
                        pass
                elif "Hat Tipi" in key:
                    info["hat_tipi"] = val
                elif "Tarife Bilgisi" in key:
                    info["tarife"] = val
        break

    return info


def _parse_stop_info_html(html: str, dcode: str) -> dict[str, Any]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    info: dict[str, Any] = {
        "dcode": dcode,
        "ilce": None,
        "fiziki_durum": None,
        "akilli_durak": None,
    }

    tab = soup.find(id="info")
    if tab:
        items = tab.find_all("div", class_="station-item")
        for item in items:
            b_tag = item.find("b")
            p_tag = item.find("p")
            if b_tag and p_tag:
                key = b_tag.get_text(strip=True)
                val = p_tag.get_text(strip=True)
                if "İlçe" in key:
                    info["ilce"] = val
                elif "Fiziki Durum" in key:
                    info["fiziki_durum"] = val
                elif "Akıllı Durak" in key:
                    info["akilli_durak"] = val == "VAR"
    return info


class IettClient:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session
        from app.services.mobiett_client import MobiettClient

        self.mobiett = MobiettClient(self._session)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _soap_post(
        self,
        url: str,
        body: str,
        action: str,
        timeout: aiohttp.ClientTimeout | None = None,
    ) -> str:
        envelope = _SOAP_ENV.format(body=body)
        headers = {
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": action,
        }
        if timeout is None:
            timeout = aiohttp.ClientTimeout(total=5.0, connect=2.5, sock_connect=2.5)
        try:
            from app.services.soap_router import soap_router

            return await soap_router.post(
                self._session,
                url=url,
                data=envelope.encode("utf-8"),
                headers=headers,
                timeout=timeout,
            )
        except IettApiError:
            raise
        except Exception as exc:
            raise IettApiError(f"SOAP POST to {url} failed: {exc}") from exc

    async def _get_text(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
    ) -> str:
        if timeout is None:
            timeout = aiohttp.ClientTimeout(total=10.0, connect=3.0, sock_connect=3.0)
        try:
            async with self._session.get(
                url,
                params=params,
                timeout=timeout,
            ) as resp:
                resp.raise_for_status()
                return await read_bounded_text(resp)
        except Exception as exc:
            raise IettApiError(f"GET {url} failed: {exc}") from exc

    async def _get_json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        timeout: aiohttp.ClientTimeout | None = None,
    ) -> dict[str, Any]:
        if timeout is None:
            timeout = aiohttp.ClientTimeout(total=10.0, connect=3.0, sock_connect=3.0)
        try:
            async with self._session.get(
                url,
                params=params,
                timeout=timeout,
            ) as resp:
                resp.raise_for_status()
                return await resp.json(content_type=None)
        except Exception as exc:
            raise IettApiError(f"GET {url} failed: {exc}") from exc

    # ------------------------------------------------------------------
    # Fleet
    # ------------------------------------------------------------------

    async def get_all_buses(self) -> list[BusPosition]:
        """All ~7,000 active Istanbul buses (fleet snapshot)."""
        xml = await self._soap_post(
            f"{settings.iett_soap_base}/FiloDurum/SeferGerceklesme.asmx",
            '<GetFiloAracKonum_json xmlns="http://tempuri.org/"/>',
            '"http://tempuri.org/GetFiloAracKonum_json"',
            timeout=aiohttp.ClientTimeout(total=30.0, connect=3.0, sock_connect=3.0),
        )
        return await asyncio.to_thread(parse_all_fleet_xml, xml)

    async def get_route_buses(
        self, hat_kodu: str, *, use_mobiett: bool = True
    ) -> list[BusPosition]:
        """Fetch live bus positions for a specific route."""
        if _is_test_mode() and str(hat_kodu) == "31AMK":
            from datetime import datetime, timezone

            now_iso = datetime.now(timezone.utc).isoformat()
            return [
                BusPosition(
                    kapino="TEST1",
                    route_code="31AMK",
                    plate="TEST 1",
                    speed=20,
                    latitude=41.045,
                    longitude=29.0,
                    last_seen=now_iso,
                ),
                BusPosition(
                    kapino="TEST2",
                    route_code="31AMK",
                    plate="TEST 2",
                    speed=20,
                    latitude=41.045,
                    longitude=29.0,
                    last_seen=now_iso,
                ),
                BusPosition(
                    kapino="TEST3",
                    route_code="31AMK",
                    plate="TEST 3",
                    speed=20,
                    latitude=42.0,
                    longitude=30.0,
                    last_seen=now_iso,
                ),
                BusPosition(
                    kapino="TEST4",
                    route_code="31AMK",
                    plate="TEST 4",
                    speed=20,
                    latitude=42.0,
                    longitude=30.0,
                    last_seen=now_iso,
                ),
            ]
        from app.services.iett_parser import parse_mobiett_buses

        async def fetch_soap():
            safe_hat = xml_escape(hat_kodu)
            # Live WSDL verified at https://api.ibb.gov.tr/iett/FiloDurum/SeferGerceklesme.asmx?WSDL:
            #   <s:element maxOccurs="1" minOccurs="0" name="HatKodu" type="s:string"/>
            # IETT's V.1.5 PDF lists <HatNo>, which is a documentation typo — never change
            # <HatKodu> to <HatNo> or the SOAP service returns empty/unfiltered results.
            xml = await self._soap_post(
                f"{settings.iett_soap_base}/FiloDurum/SeferGerceklesme.asmx",
                f'<GetHatOtoKonum_json xmlns="http://tempuri.org/"><HatKodu>{safe_hat}</HatKodu></GetHatOtoKonum_json>',
                '"http://tempuri.org/GetHatOtoKonum_json"',
            )
            return parse_route_fleet_xml(xml)

        if not use_mobiett:
            return await fetch_soap()

        async def fetch_json():
            data = await self.mobiett.get_live_fleet(hat_kodu)
            return parse_mobiett_buses(data)

        soap_task = asyncio.create_task(fetch_soap())
        json_task = asyncio.create_task(fetch_json())

        results = await asyncio.gather(soap_task, json_task, return_exceptions=True)
        soap_res = results[0]
        json_res = results[1]

        buses: dict[str, BusPosition] = {}

        if isinstance(json_res, list):
            for b in json_res:
                if b.kapino:
                    buses[b.kapino] = b

        if isinstance(soap_res, list):
            for b in soap_res:
                if not b.kapino:
                    continue
                if b.kapino in buses:
                    buses[b.kapino] = buses[b.kapino].model_copy(update={"plate": b.plate})
                else:
                    buses[b.kapino] = b

        if isinstance(json_res, Exception) and isinstance(soap_res, Exception):
            raise json_res

        return list(buses.values())

    # ------------------------------------------------------------------
    # Stops
    # ------------------------------------------------------------------

    async def get_stop_arrivals(self, dcode: str) -> list[Arrival]:
        """Live arrivals at a stop via kapino or fallback API."""
        if _is_test_mode() and str(dcode) == "676767":
            from datetime import datetime, timedelta, timezone

            now = datetime.now(timezone.utc)
            stale = now - timedelta(minutes=10)
            return [
                Arrival(
                    route_code="31AMK",
                    destination="NORMAL",
                    eta_minutes=10,
                    eta_raw="10 dk",
                    kapino="TEST1",
                    last_seen_ts=now.isoformat(),
                    lat=41.045,
                    lon=29.0,
                ),
                Arrival(
                    route_code="31AMK",
                    destination="STALE GPS",
                    eta_minutes=10,
                    eta_raw="10 dk",
                    kapino="TEST2",
                    last_seen_ts=stale.isoformat(),
                    lat=41.045,
                    lon=29.0,
                ),
                Arrival(
                    route_code="31AMK",
                    destination="IMPOSSIBLE",
                    eta_minutes=1,
                    eta_raw="1 dk",
                    kapino="TEST3",
                    last_seen_ts=now.isoformat(),
                    lat=42.0,
                    lon=30.0,
                ),
                Arrival(
                    route_code="31AMK",
                    destination="STALE+IMP",
                    eta_minutes=1,
                    eta_raw="1 dk",
                    kapino="TEST4",
                    last_seen_ts=stale.isoformat(),
                    lat=42.0,
                    lon=30.0,
                ),
            ]
        html = await self._get_text(
            f"{settings.iett_rest_base}/tr/RouteStation/GetStationInfo",
            params={"dcode": dcode, "langid": "1"},
        )
        return await asyncio.to_thread(parse_stop_arrivals_html, html)

    async def get_routes_at_stop(self, dcode: str) -> set[str]:
        """Routes passing through a stop."""
        if _is_test_mode() and str(dcode) == "676767":
            return {"31AMK"}
        html = await self._get_text(
            f"{settings.iett_rest_base}/tr/RouteStation/GetRouteByStation",
            params={"dcode": dcode, "langid": "1"},
        )
        return await asyncio.to_thread(parse_routes_from_html, html)

    async def get_stop_arrivals_via(self, dcode_origin: str, dcode_via: str) -> list[Arrival]:
        """Arrivals at origin that will also pass through via stop."""
        routes_origin, routes_via = await asyncio.gather(
            self.get_routes_at_stop(dcode_origin),
            self.get_routes_at_stop(dcode_via),
        )
        common = routes_origin & routes_via
        all_arrivals = await self.get_stop_arrivals(dcode_origin)
        return [a for a in all_arrivals if a.route_code in common]

    async def search_stops(self, query: str) -> list[StopSearchResult]:
        """Stop search via Mobiett HTML."""
        from app.services.ntcapi_client import ExternalNtcApiBudgetError  # noqa: PLC0415

        if _is_test_mode() and (query == "676767" or query.upper() == "TEST"):
            return [StopSearchResult(dcode="676767", name="TEST DURAĞI")]
        query = turkish_upper(query.strip())
        if not query.endswith("%"):
            query = query + "%"

        try:
            res = await self.mobiett._post_service(
                "mainGetBusStop_basic_search", {"HATYONETIM.DURAK.ADI": query}
            )
            if not isinstance(res, list) or not res:
                res = await self.mobiett._post_service(
                    "mainGetBusStop_basic_search", {"HATYONETIM.DURAK.DURAK_KODU": query}
                )
        except ExternalNtcApiBudgetError:
            raise
        except Exception as exc:
            raise IettApiError(f"Mobiett search_stops failed: {exc}") from exc

        if not isinstance(res, list):
            res = []

        return [
            StopSearchResult(dcode=str(code), name=r.get("DURAK_ADI", ""))
            for r in res
            if (code := r.get("DURAK_DURAK_KODU")) and _VALID_DCODE.match(str(code))
        ]

    async def get_stop_detail(self, dcode: str) -> StopDetail | None:
        """Stop name + coordinates via SOAP or JSON fallback.
        Falls back to dummy coordinates if all fail.

        Falls back to the in-memory stop index for coordinates when the SOAP
        response omits or zeroes them out.
        """
        if _is_test_mode() and str(dcode) == "676767":
            return StopDetail(dcode="676767", name="TEST DURAĞI", latitude=41.045, longitude=29.0)

        from app.deps import get_stop_coords  # noqa: PLC0415
        from app.services.iett_parser import parse_mobiett_stop

        async def fetch_soap():
            safe_dcode = xml_escape(dcode)
            xml = await self._soap_post(
                f"{settings.iett_soap_base}/UlasimAnaVeri/HatDurakGuzergah.asmx",
                f'<GetDurak_json xmlns="http://tempuri.org/"><DurakKodu>{safe_dcode}</DurakKodu></GetDurak_json>',
                '"http://tempuri.org/GetDurak_json"',
                timeout=aiohttp.ClientTimeout(total=3.0, connect=2.0, sock_connect=2.0),
            )
            return parse_stop_detail_xml(xml, dcode)

        async def fetch_json():
            data = await self.mobiett.get_stop_detail(dcode)
            if data:
                return parse_mobiett_stop(data)
            return None

        soap_task = asyncio.create_task(fetch_soap())
        json_task = asyncio.create_task(fetch_json())

        results = await asyncio.gather(soap_task, json_task, return_exceptions=True)
        soap_res = results[0]
        json_res = results[1]

        soap_valid = isinstance(soap_res, StopDetail)
        json_valid = isinstance(json_res, StopDetail)

        detail: StopDetail | None = None
        if soap_valid and json_valid:
            assert isinstance(soap_res, StopDetail)
            assert isinstance(json_res, StopDetail)
            soap_has_coords = soap_res.latitude not in (
                None,
                0.0,
            ) and soap_res.longitude not in (None, 0.0)
            json_has_coords = json_res.latitude not in (
                None,
                0.0,
            ) and json_res.longitude not in (None, 0.0)
            if json_has_coords and not soap_has_coords:
                detail = json_res
            else:
                detail = soap_res
        elif soap_valid and isinstance(soap_res, StopDetail):
            detail = soap_res
        elif json_valid and isinstance(json_res, StopDetail):
            detail = json_res

        from app.services.ntcapi_client import ExternalNtcApiBudgetError  # noqa: PLC0415

        if isinstance(json_res, Exception) and isinstance(soap_res, Exception):
            if isinstance(json_res, ExternalNtcApiBudgetError):
                raise json_res
            logger.error(f"get_stop_detail failed for {dcode}: SOAP={soap_res}, JSON={json_res}")
            raise IettApiError(f"Both SOAP and JSON failed for stop {dcode}") from json_res

        if detail is not None and (
            detail.latitude in (None, 0.0) or detail.longitude in (None, 0.0)
        ):
            coords = get_stop_coords(dcode)
            if coords:
                detail = detail.model_copy(update={"latitude": coords[0], "longitude": coords[1]})
        return detail

    async def get_all_stops(self) -> list[NearbyStop]:
        """All ~15 k IETT stops with coordinates (GetDurak_json, empty DurakKodu)."""
        xml = await self._soap_post(
            f"{settings.iett_soap_base}/UlasimAnaVeri/HatDurakGuzergah.asmx",
            '<GetDurak_json xmlns="http://tempuri.org/"><DurakKodu></DurakKodu></GetDurak_json>',
            '"http://tempuri.org/GetDurak_json"',
            timeout=aiohttp.ClientTimeout(total=30.0, connect=3.0, sock_connect=3.0),
        )
        return await asyncio.to_thread(parse_all_stops_json, xml)

    async def get_garages(self) -> list[Garage]:
        """All IETT bus garage locations via GetGaraj_json."""
        xml = await self._soap_post(
            f"{settings.iett_soap_base}/UlasimAnaVeri/HatDurakGuzergah.asmx",
            '<GetGaraj_json xmlns="http://tempuri.org/"/>',
            '"http://tempuri.org/GetGaraj_json"',
        )
        return parse_garages_xml(xml)

    async def get_all_routes(self) -> list[RouteSearchResult]:
        """Fetch full Istanbul route catalog (~850 routes) for normalized in-memory search."""
        from app.services.ntcapi_client import ExternalNtcApiBudgetError  # noqa: PLC0415

        try:
            res = await self.mobiett._post_service(
                "mainGetLine_basic_search", {"HATYONETIM.HAT.HAT_KODU": "%"}
            )
        except ExternalNtcApiBudgetError:
            raise
        except Exception as exc:
            raise IettApiError(f"Mobiett get_all_routes failed: {exc}") from exc

        if not isinstance(res, list):
            return []

        seen: set[str] = set()
        routes: list[RouteSearchResult] = []
        for r in res:
            if not isinstance(r, dict):
                continue
            code = str(r.get("HAT_HAT_KODU") or "").strip()
            if not code or code in seen:
                continue
            seen.add(code)
            routes.append(
                RouteSearchResult(hat_kodu=code, name=str(r.get("HAT_HAT_ADI") or "").strip())
            )
        return routes

    async def search_routes(self, query: str) -> list[RouteSearchResult]:
        """Search routes by name or code. Returns hat_kodu + name."""
        from app.services.ntcapi_client import ExternalNtcApiBudgetError  # noqa: PLC0415

        query = turkish_upper(query.strip())
        if not query.endswith("%"):
            query = query + "%"

        try:
            res = await self.mobiett._post_service(
                "mainGetLine_basic_search", {"HATYONETIM.HAT.HAT_KODU": query}
            )
            if not isinstance(res, list) or not res:
                res = await self.mobiett._post_service(
                    "mainGetLine_basic_search", {"HATYONETIM.HAT.HAT_ADI": query}
                )
        except ExternalNtcApiBudgetError:
            raise
        except Exception as exc:
            raise IettApiError(f"Mobiett search_routes failed: {exc}") from exc

        if not isinstance(res, list):
            res = []

        return [
            RouteSearchResult(hat_kodu=r.get("HAT_HAT_KODU", ""), name=r.get("HAT_HAT_ADI", ""))
            for r in res
            if r.get("HAT_HAT_KODU")
        ]

    async def get_route_metadata(self, hat_kodu: str) -> list[RouteMetadata]:
        """Route variant metadata (direction names, variant codes) via GetAllRoute."""
        raw = await self._get_json(
            f"{settings.iett_rest_base}/tr/RouteStation/GetAllRoute",
            params={"rcode": hat_kodu},
        )
        return [RouteMetadata(**item) for item in parse_route_metadata_json(raw)]

    # ------------------------------------------------------------------
    # Routes
    # ------------------------------------------------------------------

    async def get_route_stops(self, hat_kodu: str) -> list[RouteStop]:
        """Ordered stop list for a route (scrapes GetStationForRoute HTML).

        Coordinates are filled from the in-memory stop index when available;
        they are ``None`` for stops not yet indexed (e.g. before startup
        finishes).  The API layer (``routes.py``) guards against poisoning
        the long-lived cache: results are only stored when *all* stops carry
        valid coordinates, so coord-less responses are never persisted.
        """
        if _is_test_mode() and str(hat_kodu) == "31AMK":
            return [
                RouteStop(
                    route_code="31AMK",
                    stop_code="676767",
                    stop_name="TEST DURAĞI",
                    direction="G",
                    sequence=1,
                    latitude=41.045,
                    longitude=29.0,
                )
            ]

        from app.deps import get_stop_coords  # noqa: PLC0415

        html = await self._get_text(
            f"{settings.iett_rest_base}/tr/RouteStation/GetStationForRoute",
            params={"hatkod": hat_kodu, "hatstart": "X", "hatend": "Y", "langid": "1"},
        )
        raw = await asyncio.to_thread(parse_route_stops_html, html, hat_kodu)
        result: list[RouteStop] = []
        for s in raw:
            coords = get_stop_coords(s["stop_code"])
            result.append(
                RouteStop(
                    **s,
                    latitude=coords[0] if coords else None,
                    longitude=coords[1] if coords else None,
                )
            )
        return result

    async def get_route_schedule(self, hat_kodu: str) -> list[ScheduledDeparture]:
        """Planned departure times for a route."""
        safe_hat = xml_escape(hat_kodu)
        xml = await self._soap_post(
            f"{settings.iett_soap_base}/UlasimAnaVeri/PlanlananSeferSaati.asmx",
            f'<GetPlanlananSeferSaati_json xmlns="http://tempuri.org/"><HatKodu>{safe_hat}</HatKodu></GetPlanlananSeferSaati_json>',
            '"http://tempuri.org/GetPlanlananSeferSaati_json"',
        )
        return await asyncio.to_thread(parse_route_schedule_xml, xml)

    async def get_announcements(self, hat_kodu: str | None = None) -> list[Announcement]:
        """Active disruption announcements. Optionally filter by route."""
        xml = await self._soap_post(
            f"{settings.iett_soap_base}/UlasimDinamikVeri/Duyurular.asmx",
            '<GetDuyurular_json xmlns="http://tempuri.org/"/>',
            '"http://tempuri.org/GetDuyurular_json"',
        )
        announcements = await asyncio.to_thread(parse_announcements_xml, xml)
        if hat_kodu:
            hat_upper = hat_kodu.upper().strip()
            announcements = [a for a in announcements if a.route_code.upper().strip() == hat_upper]
        return announcements

    async def scrape_route_info(self, hat_kodu: str) -> dict[str, Any]:
        """Scrapes 'Tek Yön Sefer Süresi', 'Hat Tipi', etc. from iett.istanbul/RouteDetail."""
        if _is_test_mode() and str(hat_kodu).upper() in ("31AMK", "TEST"):
            return {
                "hat_kodu": hat_kodu,
                "trip_duration_min": 45,
                "hat_tipi": "NORMAL",
                "tarife": "STANDART",
                "details": ["TEST ARACI"],
            }

        html = await self._get_text(
            f"{settings.iett_rest_base}/RouteDetail",
            params={"hkod": hat_kodu},
        )
        return await asyncio.to_thread(_parse_route_info_html, html, hat_kodu)

    async def scrape_stop_info(self, dcode: str) -> dict[str, Any]:
        """Scrapes 'İlçe', 'Fiziki Durum', 'Akıllı Durak' from iett.istanbul/StationDetail."""
        if _is_test_mode() and str(dcode) == "676767":
            return {
                "dcode": "676767",
                "ilce": "TEST İLÇESİ",
                "fiziki_durum": "MÜKEMMEL",
                "akilli_durak": True,
            }

        html = await self._get_text(
            f"{settings.iett_rest_base}/StationDetail",
            params={"dkod": dcode},
        )
        return await asyncio.to_thread(_parse_stop_info_html, html, dcode)

    async def get_route_stops_soap(self, hat_kodu: str) -> list[RouteStop]:
        """Fallback: ordered route stops with coordinates via DurakDetay_GYY (ibb.asmx)."""
        safe_hat = xml_escape(hat_kodu)
        xml = await self._soap_post(
            f"{settings.iett_soap_base}/ibb/ibb.asmx",
            f'<DurakDetay_GYY xmlns="http://tempuri.org/"><hat_kodu>{safe_hat}</hat_kodu></DurakDetay_GYY>',
            '"http://tempuri.org/DurakDetay_GYY"',
        )
        return await asyncio.to_thread(parse_route_stops_xml, xml)

    async def get_route_info_soap(self, hat_kodu: str) -> dict[str, Any] | None:
        """Fallback: route fare and duration metadata via GetHat_json."""
        safe_hat = xml_escape(hat_kodu)
        xml = await self._soap_post(
            f"{settings.iett_soap_base}/UlasimAnaVeri/HatDurakGuzergah.asmx",
            f'<GetHat_json xmlns="http://tempuri.org/"><HatKodu>{safe_hat}</HatKodu></GetHat_json>',
            '"http://tempuri.org/GetHat_json"',
        )
        return await asyncio.to_thread(parse_route_info_soap_json, xml, hat_kodu)

    async def get_stop_info_soap(self, dcode: str) -> dict[str, Any] | None:
        """Fallback: stop physical metadata via GetDurak_json(DurakKodu)."""
        safe_dcode = xml_escape(dcode)
        xml = await self._soap_post(
            f"{settings.iett_soap_base}/UlasimAnaVeri/HatDurakGuzergah.asmx",
            f'<GetDurak_json xmlns="http://tempuri.org/"><DurakKodu>{safe_dcode}</DurakKodu></GetDurak_json>',
            '"http://tempuri.org/GetDurak_json"',
        )
        return await asyncio.to_thread(parse_stop_info_soap_json, xml, dcode)
