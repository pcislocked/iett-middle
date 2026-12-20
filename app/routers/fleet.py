"""Fleet router — /v1/fleet

Data is served from the in-memory store.  Fleet data is refreshed on-demand
(stale-while-revalidate): any request whose data is ≥30 s old triggers a
background refresh against the IETT all-fleet endpoint; subsequent requests
return fresh data.  This means the endpoint is only ever called once per 30 s
regardless of how many clients are connected.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from typing import Any, Literal, TypedDict, cast

from fastapi import APIRouter, HTTPException, Path, Request, Response

from app.deps import (
    _clean_fleet,
    ensure_fleet_fresh,
    find_bus_in_fleet_async,
    get_fleet_snapshot,
    get_fleet_updated_at,
    get_last_route_by_kapino,
    get_trail,
    limiter,
)
from app.models.bus import BusDetail, BusPositionWithTrail

logger = logging.getLogger(__name__)
router = APIRouter()
_manual_refresh_last_triggered: float = 0.0
_manual_refresh_lock = threading.Lock()


class FleetMetaResponse(TypedDict):
    bus_count: int
    updated_at: str | None


class FleetRefreshQueuedResponse(TypedDict):
    status: Literal["queued"]


class FleetRefreshCooldownResponse(TypedDict):
    status: Literal["cooldown"]
    retry_after_seconds: int


FleetRefreshResponse = FleetRefreshQueuedResponse | FleetRefreshCooldownResponse


@router.get("", response_model=list[BusPositionWithTrail])
@limiter.limit("30/minute")
async def get_fleet(request: Request, response: Response) -> list[dict[str, Any]]:
    """All active Istanbul buses with 5-minute position trails.

    Served from the in-memory store.  Triggers a background refresh when data
    is ≥30 s stale (stale-while-revalidate); returns 503 only before the very
    first snapshot is available.

    X-IETT-Fleet-Snapshot is partial until the first full poll. Later route
    updates do not advance X-IETT-Updated-At, the last full poll timestamp.
    """

    await ensure_fleet_fresh()
    snapshot = get_fleet_snapshot()
    if not snapshot:
        raise HTTPException(
            503,
            detail="Fleet data not yet available; initial poll in progress — retry in a moment",
        )
    updated = get_fleet_updated_at()
    response.headers["X-IETT-Fleet-Snapshot"] = "full" if updated else "partial"
    if updated:
        response.headers["X-IETT-Updated-At"] = updated.isoformat()
    return [{**b, "trail": get_trail(cast(str, b["kapino"]))} for b in snapshot]


@router.get("/meta", tags=["fleet"])
@limiter.limit("60/minute")
async def get_fleet_meta(request: Request) -> FleetMetaResponse:
    """Get lightweight fleet status.

    Returns the total number of active buses currently tracked and the timestamp
    of the last data refresh. Useful for quick health checks without downloading
    the entire fleet payload.
    """

    await ensure_fleet_fresh()
    updated = get_fleet_updated_at()
    return {
        "bus_count": len(get_fleet_snapshot()),
        "updated_at": updated.isoformat() if updated else None,
    }


@router.post("/refresh", status_code=202)
@limiter.limit("5/minute")
async def refresh_fleet(request: Request) -> FleetRefreshResponse:
    """Queue an immediate out-of-band fleet re-poll.

    Keeps stale-while-revalidate semantics while allowing operators/clients to
    request an immediate refresh cycle when needed.
    """
    from app.config import settings  # noqa: PLC0415

    cooldown = max(0, settings.fleet_manual_refresh_cooldown)
    global _manual_refresh_last_triggered  # noqa: PLW0603

    with _manual_refresh_lock:
        now = time.monotonic()
        elapsed = now - _manual_refresh_last_triggered
        if _manual_refresh_last_triggered > 0 and cooldown > 0 and elapsed < cooldown:
            retry_after = max(1, math.ceil(cooldown - elapsed))
            return {"status": "cooldown", "retry_after_seconds": retry_after}
        _manual_refresh_last_triggered = now

    await ensure_fleet_fresh(max_age_seconds=0)
    return {"status": "queued"}


@router.get("/{kapino}/detail", response_model=BusDetail)
@limiter.limit("30/minute")
async def get_bus_detail(
    request: Request,
    kapino: str = Path(..., min_length=1, max_length=20, pattern=r"^[A-Za-z0-9_ -]+$"),
) -> dict[str, Any]:
    """Get rich details for a single bus, including its route stops.

    Resolves the bus's current route code (falling back to its last known route
    if parked or offline) and fetches the ordered list of stops for that route.
    This allows clients to immediately draw the bus and its route path without
    making secondary API calls.
    """

    await ensure_fleet_fresh()
    match, matched_kapino = await find_bus_in_fleet_async(kapino)
    if match is None and not _clean_fleet:
        snapshot = get_fleet_snapshot()
        match, matched_kapino = await find_bus_in_fleet_async(kapino, snapshot=snapshot)
    if match is None or not matched_kapino:
        raise HTTPException(404, detail=f"Bus {kapino!r} not found in active fleet")

    bus: dict[str, Any] = {**match, "trail": get_trail(matched_kapino)}

    # Resolve route: prefer live field, fall back to last known
    _raw_live: str | None = match.get("route_code")
    live_route_code: str | None = _raw_live.strip().upper() if _raw_live else None
    route_code: str | None = live_route_code or get_last_route_by_kapino(matched_kapino)
    route_is_live: bool = bool(live_route_code)

    route_stops_data: list[dict[str, Any]] = []
    if route_code:
        from app.routers.routes import get_route_stops

        try:
            route_stops_data = await get_route_stops(route_code)
        except Exception:
            logger.exception("Failed to fetch route stops for %s", route_code)

    return {
        **bus,
        "resolved_route_code": route_code,
        "route_is_live": route_is_live,
        "route_stops": route_stops_data,
    }


@router.get("/{kapino}", response_model=BusPositionWithTrail)
@limiter.limit("60/minute")
async def get_bus(
    request: Request,
    kapino: str = Path(..., min_length=1, max_length=20, pattern=r"^[A-Za-z0-9_ -]+$"),
) -> dict[str, Any]:
    """Get the live position and trail of a single bus.

    Looks up a bus by its door number (e.g., 'C-325') from the in-memory fleet store
    and returns its current coordinates along with a 5-minute historical trail.
    """

    await ensure_fleet_fresh()
    match, matched_kapino = await find_bus_in_fleet_async(kapino)
    if match is None and not _clean_fleet:
        snapshot = get_fleet_snapshot()
        match, matched_kapino = await find_bus_in_fleet_async(kapino, snapshot=snapshot)
    if match is None or not matched_kapino:
        raise HTTPException(404, detail=f"Bus {kapino!r} not found in active fleet")
    return {**match, "trail": get_trail(matched_kapino)}
