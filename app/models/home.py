"""Pydantic models for POST /v1/home/bundle."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.utils.search_normalize import turkish_upper

_STOP_CODE_RE = re.compile(r"^\d{4,10}$")
_ROUTE_CODE_RE = re.compile(r"^[A-Za-z0-9ÇĞİÖŞÜçğıöşü_ -]{1,20}$")


class HomeBundleRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    stop_codes: list[str] = Field(default_factory=list, max_length=20)
    route_codes: list[str] = Field(default_factory=list, max_length=10)
    exclude_stop_codes: list[str] = Field(default_factory=list, max_length=25)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lon: float | None = Field(default=None, ge=-180.0, le=180.0)
    radius_m: float = Field(default=500.0, ge=50.0, le=2000.0)
    nearby_limit: int = Field(default=5, ge=1, le=15)
    include_nearby_arrivals: bool = True
    include_global_notices: bool = True
    include_official_announcements: bool = False

    @field_validator("exclude_stop_codes", mode="before")
    @classmethod
    def _clean_exclude_stop_codes(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        seen: set[str] = set()
        out: list[str] = []
        for raw in value:
            if not isinstance(raw, str):
                continue
            code = raw.strip()
            if _STOP_CODE_RE.fullmatch(code) and code not in seen:
                seen.add(code)
                out.append(code)
            if len(out) >= 25:
                break
        return out

    @field_validator("stop_codes", mode="before")
    @classmethod
    def _clean_stop_codes(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        seen: set[str] = set()
        out: list[str] = []
        for raw in value:
            if not isinstance(raw, str):
                continue
            code = raw.strip()
            if _STOP_CODE_RE.fullmatch(code) and code not in seen:
                seen.add(code)
                out.append(code)
            if len(out) >= 20:
                break
        return out

    @field_validator("route_codes", mode="before")
    @classmethod
    def _clean_route_codes(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        seen: set[str] = set()
        out: list[str] = []
        for raw in value:
            if not isinstance(raw, str):
                continue
            code = turkish_upper(raw.strip())
            if _ROUTE_CODE_RE.fullmatch(code) and code not in seen:
                seen.add(code)
                out.append(code)
            if len(out) >= 10:
                break
        return out


class HomeStopBundleItem(BaseModel):
    detail: dict[str, Any] | None = None
    arrivals: list[dict[str, Any]] = Field(default_factory=list)
    arrivals_updated_at: str | None = None
    error: str | None = None


class HomeRouteBundleItem(BaseModel):
    metadata: list[dict[str, Any]] = Field(default_factory=list)
    schedule: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None


class HomeBundleResponse(BaseModel):
    server_time: dict[str, Any]
    stops: dict[str, HomeStopBundleItem] = Field(default_factory=dict)
    nearby: list[dict[str, Any]] = Field(default_factory=list)
    routes: dict[str, HomeRouteBundleItem] = Field(default_factory=dict)
    global_notices: list[dict[str, Any]] = Field(default_factory=list)
    official_announcements: dict[str, Any] | None = None
