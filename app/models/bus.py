"""Pydantic response models for bus and arrival data."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.models.canonical import Amenities
from app.models.stop import RouteStop as RouteStop  # re-exported for BusDetail schema


class TrailPoint(BaseModel):
    lat: float
    lon: float
    ts: str  # value of last_seen at that snapshot


class BusPosition(BaseModel):
    kapino: str
    plate: str | None = None
    latitude: float
    longitude: float
    speed: int | None = None
    operator: str | None = None
    last_seen: str
    route_code: str | None = None
    # YBS distinguishes full loops from short turns with the same direction.
    route_variant: str | None = Field(default=None, exclude_if=lambda value: value is None)
    is_true_depar: bool | None = None
    route_name: str | None = None
    direction: str | None = None  # terminal name, e.g. "YENİ CAMİİ"
    direction_letter: str | None = None  # "G" or "D", derived from guzergahkodu
    nearest_stop: str | None = None
    stop_sequence: int | None = None  # current stop index along the route
    # Point-passing stop-pass telemetry (computed server-side in same clock domain).
    last_stop_passed_at: str | None = None
    last_stop_passed_age_s: int | None = None
    last_stop_code: str | None = None
    last_stop_name: str | None = None
    last_stop_distance_m: int | None = None
    last_stop_durak_id: int | None = None
    next_stop_segment_m: int | None = None
    # Optional ARAC enrichments. Kept nullable for backward compatibility.
    operator_id: int | None = None
    operator_name: str | None = None
    vehicle_brand: str | None = None
    model_year: int | None = None
    vehicle_type: str | None = None
    seating_capacity: int | None = None
    full_capacity: int | None = None
    accessible: bool | None = None
    has_usb: bool | None = None
    has_wifi: bool | None = None
    has_bicycle_rack: bool | None = None
    is_air_conditioned: bool | None = None
    garage_code: str | None = None
    garage_name: str | None = None
    vehicle_software_version: int | None = None


class BusPositionWithTrail(BusPosition):
    """BusPosition extended with a rolling position history."""

    trail: list[TrailPoint] = []


class BusDetail(BusPositionWithTrail):
    """BusPositionWithTrail with resolved route code and stop list for map rendering.

    ``resolved_route_code`` prefers the live ``route_code``; falls back to the
    last known route seen for this kapino since server startup (covers parked
    / nightly-service buses whose route_code returns to None between trips).
    ``route_is_live`` is True when resolved_route_code comes from the live
    fleet data (bus currently serving that route), False when it is a
    last-known fallback (bus parked / between services).
    ``route_stops`` is the ordered stop list for both directions — client draws
    the direction that matches ``direction_letter``.
    """

    resolved_route_code: str | None = None
    route_is_live: bool = False
    route_stops: list[RouteStop] = []


class Arrival(BaseModel):
    route_code: str
    destination: str
    eta_minutes: int | None
    eta_raw: str
    plate: str | None = None
    kapino: str | None = None
    # Live position from ybs response
    lat: float | None = None
    lon: float | None = None
    speed_kmh: int | None = None
    last_seen_ts: str | None = None
    # Additive ybs stop-arrivals telemetry (None when sourced from HTML fallback)
    route_variant: str | None = None
    is_true_depar: bool | None = None
    prediction_type: Literal["live", "scheduled"] | None = None
    stop_order: int | None = None
    data_source: Literal["ntcapi_ybs", "iett_html"] | None = None
    destination_is_directional: bool | None = None
    # Nested amenity flags — None means data unavailable for this source
    amenities: Amenities | None = None
