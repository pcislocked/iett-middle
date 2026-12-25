"""Shared test fixtures and real captured API payloads."""

from __future__ import annotations

import asyncio
import sys
from contextlib import closing
from typing import Any

# Windows: aiohttp needs SelectorEventLoop
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


# ---------------------------------------------------------------------------
# Clear cache fixture
# ---------------------------------------------------------------------------
import pytest
from fastapi.testclient import TestClient

from app import deps
from app.config import settings
from app.routers import mcp as mcp_router
from app.routers import stops as stops_router
from app.services import (
    external_policy,
    ntcapi_client,
    refresh_guard,
    route_cache,
    stop_cache,
    vehicle_cache,
)
from app.services.cache import _inflight, _key_gen, _store
from app.services.soap_router import soap_router

settings.stop_cache_path = ":memory:"
settings.vehicle_cache_path = ":memory:"
settings.route_cache_path = ":memory:"
settings.require_pwa_client_header = False
settings.health_restrict_ips = False
settings.enable_docs = True
settings.ntcapi_min_interval = 0.0


@pytest.fixture(autouse=True)
def clear_cache():
    _store.clear()
    _inflight.clear()
    _key_gen.clear()
    deps.limiter.reset()
    deps.reset_route_cardinality_tracker()
    external_policy.reset_external_policy_state()
    mcp_router.reset_mcp_stats()
    ntcapi_client.reset_rate_governor()
    soap_router._direct_healthy = True
    soap_router._last_direct_failure = 0.0
    soap_router._get_direct_healthy = True
    soap_router._last_get_direct_failure = 0.0
    soap_router._throttled_until = 0.0
    soap_router._endpoints.clear()
    stops_router._reset_arrivals_force_cooldown()
    refresh_guard.reset_force_refresh_state()
    stop_cache.clear_cache()
    route_cache.clear_cache()
    vehicle_cache.clear_cache()
    deps.clear_fleet_store()
    deps.clear_stop_store()


@pytest.fixture
def client():
    """Run endpoint tests without starting the live pollers or SQLite preloader."""
    from app.main import app

    # Entering TestClient itself runs the app lifespan, covered in test_main.py.
    with closing(TestClient(app)) as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# Real captured SOAP XML responses (from live probe 2026-02-27)
# ---------------------------------------------------------------------------

FLEET_ALL_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"
               xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
               xmlns:xsd="http://www.w3.org/2001/XMLSchema">
  <soap:Body>
    <GetFiloAracKonum_jsonResponse xmlns="http://tempuri.org/">
      <GetFiloAracKonum_jsonResult>[{"Operator":"İstanbul Halk Ulaşım Tic.A.Ş","Garaj":null,"KapiNo":"A-001","Saat":"00:19:57","Boylam":"29.0155733333333","Enlem":"41.1073516666667","Hiz":"0","Plaka":"34 HO 1000"}]</GetFiloAracKonum_jsonResult>
    </GetFiloAracKonum_jsonResponse>
  </soap:Body>
</soap:Envelope>"""

ROUTE_FLEET_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"
               xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
               xmlns:xsd="http://www.w3.org/2001/XMLSchema">
  <soap:Body>
    <GetHatOtoKonum_jsonResponse xmlns="http://tempuri.org/">
      <GetHatOtoKonum_jsonResult>[{"kapino":"C-325","boylam":"29.0109726666667","enlem":"41.0819041666667","hatkodu":"500T","guzergahkodu":"500T_D_D0","hatad":"TUZLA ŞİFA MAHALLESİ - 4. LEVENT METRO","yon":"ŞİFA SONDURAK","son_konum_zamani":"2026-02-27 00:05:54","yakinDurakKodu":"113333"}]</GetHatOtoKonum_jsonResult>
    </GetHatOtoKonum_jsonResponse>
  </soap:Body>
</soap:Envelope>"""

ROUTE_FLEET_EMPTY_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"
               xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
               xmlns:xsd="http://www.w3.org/2001/XMLSchema">
  <soap:Body>
    <GetHatOtoKonum_jsonResponse xmlns="http://tempuri.org/">
      <GetHatOtoKonum_jsonResult>[]</GetHatOtoKonum_jsonResult>
    </GetHatOtoKonum_jsonResponse>
  </soap:Body>
</soap:Envelope>"""

ARRIVALS_HTML = """\
<div class="line-list">
  <div class="line-item">
    <div class="content content-header">
      <p>Duraktan Geçen Otobüsler <small>Varış Süresi</small></p>
    </div>
  </div>
  <div class="line-item">
    <div class="content">
      <span>500T</span>
      <p>4.LEVENT METRO - ŞİFA SONDURAK <b>(00:10) 4 dk</b></p>
      <small>A-001</small>
    </div>
  </div>
  <div class="line-item">
    <div class="content">
      <span>14M</span>
      <p>YENİ CAMİİ <b>(00:25) 12 dk</b></p>
    </div>
  </div>
</div>"""

SCHEDULE_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"
               xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
               xmlns:xsd="http://www.w3.org/2001/XMLSchema">
  <soap:Body>
    <GetPlanlananSeferSaati_jsonResponse xmlns="http://tempuri.org/">
      <GetPlanlananSeferSaati_jsonResult>[{"SHATKODU":"500T","HATADI":"TUZLA ŞİFA MAHALLESİ - CEVİZLİBAĞ","SGUZERAH":"500T_D_D0","SYON":"D","SGUNTIPI":"H","GUZERGAH_ISARETI":null,"SSERVISTIPI":"ÖHO","DT":"05:55"}]</GetPlanlananSeferSaati_jsonResult>
    </GetPlanlananSeferSaati_jsonResponse>
  </soap:Body>
</soap:Envelope>"""

ANNOUNCEMENTS_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"
               xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
               xmlns:xsd="http://www.w3.org/2001/XMLSchema">
  <soap:Body>
    <GetDuyurular_jsonResponse xmlns="http://tempuri.org/">
      <GetDuyurular_jsonResult>[{"HATKODU":"500T","HAT":"TUZLA ŞİFA MAHALLESİ - 4. LEVENT METRO","TIP":"Günlük","GUNCELLEME_SAATI":"Kayit Saati: 09:00","MESAJ":"YOĞUN TRAFİK NEDENİYLE GÜZERGAH DEĞİŞİKLİĞİ UYGULANMAKTADIR."}]</GetDuyurular_jsonResult>
    </GetDuyurular_jsonResponse>
  </soap:Body>
</soap:Envelope>"""

ROUTE_STOPS_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"
               xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
               xmlns:xsd="http://www.w3.org/2001/XMLSchema">
  <soap:Body>
    <DurakDetay_GYYResponse xmlns="http://tempuri.org/">
      <DurakDetay_GYYResult>
        <NewDataSet>
          <Table>
            <HATKODU>500T</HATKODU>
            <YON>D</YON>
            <SIRANO>1</SIRANO>
            <DURAKKODU>301341</DURAKKODU>
            <DURAKADI>4.LEVENT METRO</DURAKADI>
            <XKOORDINATI>29.007309</XKOORDINATI>
            <YKOORDINATI>41.084170</YKOORDINATI>
            <DURAKTIPI>CCMODERN</DURAKTIPI>
            <ISLETMEBOLGE>Avrupa3</ISLETMEBOLGE>
            <ISLETMEALTBOLGE>Şişli</ISLETMEALTBOLGE>
            <ILCEADI>Sisli</ILCEADI>
          </Table>
        </NewDataSet>
      </DurakDetay_GYYResult>
    </DurakDetay_GYYResponse>
  </soap:Body>
</soap:Envelope>"""

# Minimal two-direction HTML from GetStationForRoute (real format, 2026-02-27)
ROUTE_STOPS_HTML = """\
<div class="col-md-6 col-12">
  <div class="line-pass-header">ŞAHİNKAYA GARAJI KALKIŞ</div>
  <div class="line-pass-body">
    <div class="line-pass-item">
      <a href="/StationDetail?dkod=262541&amp;stationname=%C5%9EAH%C4%B0NKAYA%20GARAJI-Beykoz">
        <p>1. ŞAHİNKAYA GARAJI<span> - Beykoz</span></p>
      </a>
    </div>
    <div class="line-pass-item">
      <a href="/StationDetail?dkod=403031&amp;stationname=KADIK%C3%96Y-Kad%C4%B1k%C3%B6y">
        <p>2. KADIKÖY<span> - Kadıköy</span></p>
      </a>
    </div>
  </div>
</div>
<div class="col-md-6 col-12">
  <div class="line-pass-header">KADIKÖY KALKIŞ</div>
  <div class="line-pass-body">
    <div class="line-pass-item">
      <a href="/StationDetail?dkod=403031&amp;stationname=KADIK%C3%96Y-Kad%C4%B1k%C3%B6y">
        <p>1. KADIKÖY<span> - Kadıköy</span></p>
      </a>
    </div>
  </div>
</div>"""

ROUTES_BY_STATION_HTML = """\
<div class="line-list">
  <div class="line-item">
    <a href="/tr/RouteDetail/14M"><span>14M</span><span>KADIKÖY - YENİ CAMİİ</span></a>
  </div>
  <div class="line-item">
    <a href="/tr/RouteDetail/15TY"><span>15TY</span><span>HEKİMBAŞI - TOKATKOY</span></a>
  </div>
</div>"""

SEARCH_JSON: dict[str, list[dict[str, Any]]] = {
    "list": [
        {
            "Path": "/StationDetail?dkod=220602&stationname=ahmet-mithat",
            "Code": "<img>",
            "Name": "AHMET MİTHAT EFENDİ - Beykoz - TEKKE MEVKİİ Yönü",
            "Location": None,
            "Stationcode": 220602,
        },
        {
            "Path": "/RouteDetail/14M",
            "Code": "<img>",
            "Name": "14M",
            "Location": None,
            "Stationcode": 0,
        },
    ]
}

ROUTE_SEARCH_JSON: dict[str, list[dict[str, Any]]] = {
    "list": [
        {
            "Path": "/RouteDetail?hkod=500T",
            "Code": "500T",
            "Name": "TUZLA ŞİFA MAHALLESİ - 4. LEVENT METRO",
            "Location": None,
            "Stationcode": 0,
        },
        {
            "Path": "/StationDetail?dkod=220602",
            "Code": "<img>",
            "Name": "SOME STOP",
            "Location": None,
            "Stationcode": 220602,
        },
    ]
}

ROUTE_METADATA_JSON: list[dict[str, Any]] = [
    {
        "GUZERGAH_ADI": "TUZLA ŞİFA MAHALLESİ - 4. LEVENT METRO",
        "GUZERGAH_GUZERGAH_KODU": "500T_D_D0",
        "GUZERGAH_YON": 0,
        "GUZERGAH_DEPAR_NO": 1,
        "GUZERGAH_GUZERGAH_ADI": "4. LEVENT METRO YÖNÜ",
        "HAT_HAT_ADI": None,
        "HAT_HAT_KODU": None,
    },
    {
        "GUZERGAH_ADI": "TUZLA ŞİFA MAHALLESİ - 4. LEVENT METRO",
        "GUZERGAH_GUZERGAH_KODU": "500T_G_G0",
        "GUZERGAH_YON": 1,
        "GUZERGAH_DEPAR_NO": 2,
        "GUZERGAH_GUZERGAH_ADI": "TUZLA YÖNÜ",
        "HAT_HAT_ADI": None,
        "HAT_HAT_KODU": None,
    },
]

GARAGE_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <GetGaraj_jsonResponse xmlns="http://tempuri.org/">
      <GetGaraj_jsonResult>[{"GarajAdi":"IKITELLI GARAJ","GarajKodu":"IKT","KoordinatX":"28.7980","KoordinatY":"41.0620"},{"GarajAdi":"ANADOLU GARAJ","GarajKodu":"AND","KoordinatX":"29.1500","KoordinatY":"40.9800"}]</GetGaraj_jsonResult>
    </GetGaraj_jsonResponse>
  </soap:Body>
</soap:Envelope>"""

STOP_DETAIL_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <GetDurak_jsonResponse xmlns="http://tempuri.org/">
      <GetDurak_jsonResult>[{"SDURAKKODU":220602,"SDURAKADI":"AHMET M\u0130THAT EFEND\u0130","KOORDINAT":"POINT (29.0871 41.1234)","ILCEADI":"Beykoz","SYON":"YEN\u0130 CAM\u0130\u0130"}]</GetDurak_jsonResult>
    </GetDurak_jsonResponse>
  </soap:Body>
</soap:Envelope>"""

STOP_DETAIL_ZERO_COORDS_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <GetDurak_jsonResponse xmlns="http://tempuri.org/">
      <GetDurak_jsonResult>[{"SDURAKKODU":220602,"SDURAKADI":"AHMET M\u0130THAT EFEND\u0130","KOORDINAT":"POINT (0.0 0.0)","ILCEADI":"Beykoz","SYON":"YEN\u0130 CAM\u0130\u0130"}]</GetDurak_jsonResult>
    </GetDurak_jsonResponse>
  </soap:Body>
</soap:Envelope>"""

ALL_STOPS_XML = """\
<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <GetDurak_jsonResponse xmlns="http://tempuri.org/">
      <GetDurak_jsonResult>[{"SDURAKKODU":100022,"SDURAKADI":"OKTAY RIFAT CADDES\u0130","KOORDINAT":"POINT (28.6952 41.0046)","ILCEADI":"Esenyurt","SYON":"BEYLIKD\u00dcZ\u00dc"},{"SDURAKKODU":100151,"SDURAKADI":"MENEK\u015eE","KOORDINAT":"POINT (28.6599 40.9783)","ILCEADI":"Beylikd\u00fcz\u00fc","SYON":"AVCILAR"},{"SDURAKKODU":301341,"SDURAKADI":"4.LEVENT METRO","KOORDINAT":"POINT (29.0073 41.0842)","ILCEADI":"Sisli","SYON":null}]</GetDurak_jsonResult>
    </GetDurak_jsonResponse>
  </soap:Body>
</soap:Envelope>"""
