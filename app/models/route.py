"""Pydantic response models for route data."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ScheduledDeparture(BaseModel):
    route_code: str
    route_name: str
    route_variant: str
    direction: str
    day_type: str
    service_type: str
    departure_time: str


class Announcement(BaseModel):
    route_code: str
    route_name: str
    type: str
    updated_at: str
    message: str


class RouteMetadata(BaseModel):
    """One variant/direction of a route from GetAllRoute."""

    direction_name: str  # e.g. "YENİ CAMİİ - KADIKÖY"
    full_name: str  # e.g. "1991 - YENİ CAMİİ - KADIKÖY - Gidiş"
    variant_code: str  # e.g. "14M_G_D1991"
    direction: int  # 0 = outbound, 1 = return (GUZERGAH_YON)
    depar_no: int  # departure number
    hat_id: int | None = None  # ntcapi internal numeric route ID (e.g. 497)


class RouteSearchResult(BaseModel):
    hat_kodu: str  # e.g. "500T"
    name: str  # e.g. "TUZLA ŞİFA MAHALLESİ - 4. LEVENT METRO"


class CacheInfo(BaseModel):
    cached_at: str | None = None
    age_seconds: int | None = None
    source: Literal["disk", "memory", "live"] = "live"
    refresh_cooldown_remaining_s: int = 0


class CacheRefreshResponse(BaseModel):
    status: Literal["refreshed"] = "refreshed"
    cache_info: CacheInfo


class StopAnnouncementsEnvelope(BaseModel):
    items: list[Announcement]
    degraded: bool = False
    failed_sources: list[Literal["global", "stop"]] = Field(default_factory=list)


class RouteInfo(BaseModel):
    hat_kodu: str
    trip_duration_min: int | None
    hat_tipi: str | None
    tarife: str | None
    cache_info: CacheInfo | None = None
