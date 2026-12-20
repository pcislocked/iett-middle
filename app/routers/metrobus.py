"""Metrobüs microbundler router — GET /v1/metrobus/summary."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request

from app.deps import limiter
from app.services.metrobus_summary import build_metrobus_summary

router = APIRouter()


@router.get("/summary")
@limiter.limit("120/minute")
async def get_metrobus_summary(
    request: Request,
    day_type: str | None = Query(
        default=None,
        pattern=r"^[HhCcPp]$",
        description="Optional schedule day type: H (Weekday), C (Saturday), P (Sunday).",
    ),
) -> dict[str, Any]:
    """Return merged frequency bands, operating time regimes, and announcements across 34xx lines."""
    return await build_metrobus_summary(day_type=day_type)
