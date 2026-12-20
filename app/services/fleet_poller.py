"""Fleet refresh helpers for one-shot and periodic fleet updates."""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)
MAX_PERIODIC_REFRESH_INTERVAL_SECONDS = 900
STARTUP_RETRY_SECONDS = 30


async def refresh_fleet_once() -> None:
    """Fetch a single fleet snapshot from IETT and update the in-memory store.

    Safe to call concurrently — deps.ensure_fleet_fresh() deduplicates in-flight
    tasks so only one upstream call is ever in progress at a time.
    """
    from app.deps import (  # noqa: PLC0415
        get_fleet_generation,
        get_plate_mapping_revision,
        get_session,
        update_fleet,
    )
    from app.services.iett_client import IettApiError, IettClient  # noqa: PLC0415

    logger.debug("Fleet refresh triggered")
    try:
        from app.services.iett_parser import is_valid_bus_position  # noqa: PLC0415

        fleet_gen_before = get_fleet_generation()
        plate_rev_before = get_plate_mapping_revision()
        client = IettClient(get_session())
        raw_buses = await client.get_all_buses()
        buses = [b for b in raw_buses if is_valid_bus_position(b)]
        # Empty and unparseable/corrupt SOAP responses both yield zero usable buses.
        if not buses:
            logger.warning("Fleet refresh returned no usable buses, keeping current snapshot")
            return
        update_fleet(
            buses,
            is_full_snapshot=True,
            expected_gen=fleet_gen_before,
            expected_plate_rev=plate_rev_before,
        )
        logger.debug("Fleet snapshot updated: %d buses", len(buses))
    except IettApiError as exc:
        logger.warning("Fleet refresh failed: %s", exc)
    except Exception:  # noqa: BLE001
        logger.exception("Unexpected fleet refresh error")


async def refresh_fleet_forever(interval_seconds: int) -> None:
    """Trigger fleet refresh forever with a fixed maximum interval.

    Uses deps.ensure_fleet_fresh(max_age_seconds=0) so refresh task creation
    remains deduplicated with request-triggered refreshes.
    """
    from app.deps import ensure_fleet_fresh, get_fleet_updated_at  # noqa: PLC0415

    interval_seconds = max(1, min(MAX_PERIODIC_REFRESH_INTERVAL_SECONDS, int(interval_seconds)))
    logger.info("Fleet periodic refresher started (interval=%ss)", interval_seconds)

    while True:
        try:
            task = await ensure_fleet_fresh(max_age_seconds=0)
            if get_fleet_updated_at() is None and task is not None:
                # Only the cold poller waits. Requests share this task without blocking.
                await asyncio.shield(task)
        except asyncio.CancelledError:
            logger.info("Fleet periodic refresher cancelled")
            raise
        except Exception:  # noqa: BLE001
            logger.exception("Unexpected error scheduling periodic fleet refresh")

        try:
            delay = interval_seconds
            if get_fleet_updated_at() is None:
                delay = min(delay, STARTUP_RETRY_SECONDS)
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            logger.info("Fleet periodic refresher cancelled during sleep")
            raise
