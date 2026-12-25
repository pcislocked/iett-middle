"""Pydantic response models for stop data."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, PrivateAttr

from app.models.route import CacheInfo as CacheInfo
from app.models.route import CacheRefreshResponse as CacheRefreshResponse
from app.models.route import StopAnnouncementsEnvelope as StopAnnouncementsEnvelope


class StopSearchResult(BaseModel):
    dcode: str
    name: str
    path: str | None = None
    direction: str | None = None
    district: str | None = None
    latitude: float | None = None
    longitude: float | None = None


class StopDetail(BaseModel):
    """Stop name + optional coordinates (for map pin)."""

    dcode: str
    name: str
    latitude: float | None = None
    longitude: float | None = None
    direction: str | None = None
    district: str | None = None


class RouteStop(BaseModel):
    route_code: str
    direction: str
    sequence: int
    stop_code: str
    stop_name: str
    latitude: float | None = None
    longitude: float | None = None
    district: str | None = None


class NearbyStop(BaseModel):
    """A stop with its distance from a query point."""

    stop_code: str
    stop_name: str
    latitude: float
    longitude: float
    district: str | None = None
    direction: str | None = None
    distance_m: float = 0.0
    _stop_meta: dict[str, Any] | None = PrivateAttr(default=None)


class StopInfo(BaseModel):
    dcode: str
    ilce: str | None
    fiziki_durum: str | None
    akilli_durak: bool | None
    cache_info: CacheInfo | None = None
