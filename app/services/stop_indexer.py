"""Background task: fetch all IETT stops at startup and keep index fresh.

Runs once immediately, then refreshes every 24 h (stops change rarely).
"""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)

_REFRESH_INTERVAL = 24 * 60 * 60  # 24 hours
_BASE_RETRY_SECONDS = 60
_MAX_RETRY_SECONDS = 7200


def _compute_retry_delay(consecutive_failures: int, *, has_loaded_stops: bool) -> int:
    """Compute retry sleep in seconds.

    Uses fixed 60s fast retry when 0 stops are loaded (cold start), and exponential
    backoff ``min(7200, 60 * (2 ** consecutive_failures))`` (60s -> 120s -> 240s -> ... -> 7200s)
    once cached or in-memory stops already exist.
    """
    if not has_loaded_stops:
        return _BASE_RETRY_SECONDS
    exp = min(max(0, consecutive_failures), 10)
    return min(_MAX_RETRY_SECONDS, _BASE_RETRY_SECONDS * (2**exp))


async def index_stops_forever() -> None:
    """Fetch the full stop catalogue on startup, refresh daily.

    Lazy imports to avoid circular-import problems at module load time.
    """
    from app import deps  # noqa: PLC0415
    from app.deps import get_session, record_stops_batch, update_stop_index  # noqa: PLC0415
    from app.services import stop_cache  # noqa: PLC0415
    from app.services.iett_client import IettApiError, IettClient  # noqa: PLC0415

    has_loaded_stops = bool(deps._stop_by_code)

    logger.info("Stop indexer started — preloading persistent stop cache…")
    preload = asyncio.create_task(asyncio.to_thread(stop_cache.get_all_stops))
    try:
        cached_stops = await asyncio.shield(preload)
        if cached_stops:
            record_stops_batch(cached_stops, persist=False)
            has_loaded_stops = True
            logger.info("Preloaded %d stops from persistent stop cache", len(cached_stops))
    except asyncio.CancelledError:
        # Cancelling to_thread cannot stop a running SQLite read. Finish it before
        # lifespan closes the worker's connection, even if the read itself fails.
        await asyncio.gather(preload, return_exceptions=True)
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to preload persistent stop cache: %s", exc)

    consecutive_failures = 0
    logger.info("Fetching all stops from upstream catalogue…")
    while True:
        try:
            client = IettClient(get_session())
            stops = await client.get_all_stops()
            update_stop_index(stops)
            stop_records = []
            for s in stops:
                rec = s.model_dump()
                meta = getattr(s, "_stop_meta", None)
                if isinstance(meta, dict):
                    rec.update(meta)
                stop_records.append(rec)
            record_stops_batch(stop_records)
            if stops or deps._stop_by_code:
                has_loaded_stops = True
            consecutive_failures = 0
            logger.info("Stop index ready: %d stops indexed and persisted", len(stops))
        except IettApiError as exc:
            stops_available = has_loaded_stops or bool(deps._stop_by_code)
            retry_delay = _compute_retry_delay(
                consecutive_failures, has_loaded_stops=stops_available
            )
            if stops_available:
                consecutive_failures += 1
            logger.warning("Stop index fetch failed (will retry in %d s): %s", retry_delay, exc)
            await asyncio.sleep(retry_delay)
            continue
        except asyncio.CancelledError:
            logger.info("Stop indexer cancelled — shutting down")
            raise
        except Exception:  # noqa: BLE001
            stops_available = has_loaded_stops or bool(deps._stop_by_code)
            retry_delay = _compute_retry_delay(
                consecutive_failures, has_loaded_stops=stops_available
            )
            if stops_available:
                consecutive_failures += 1
            logger.exception("Unexpected error in stop indexer (will retry in %d s)", retry_delay)
            await asyncio.sleep(retry_delay)
            continue

        # Wait until next daily refresh
        try:
            await asyncio.sleep(_REFRESH_INTERVAL)
        except asyncio.CancelledError:
            logger.info("Stop indexer cancelled during sleep")
            raise
