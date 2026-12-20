"""Background task: fetch all IETT stops at startup and keep index fresh.

Runs once immediately, then refreshes every 24 h (stops change rarely).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)

_REFRESH_INTERVAL = 24 * 60 * 60  # 24 hours
_active_preload_worker_fut: asyncio.Future[Any] | None = None


async def await_stop_preload_worker() -> None:
    """Wait for any in-flight SQLite stop-cache preload worker before closing SQLite."""
    global _active_preload_worker_fut  # noqa: PLW0603

    fut = _active_preload_worker_fut
    if fut is not None and not fut.done():
        try:
            await fut
        except Exception:
            pass
    if _active_preload_worker_fut is fut:
        _active_preload_worker_fut = None


async def index_stops_forever() -> None:
    """Fetch the full stop catalogue on startup, refresh daily.

    Lazy imports to avoid circular-import problems at module load time.
    """
    global _active_preload_worker_fut  # noqa: PLW0603
    from app.deps import (  # noqa: PLC0415
        flush_stop_writes,
        get_session,
        record_stops_batch,
        update_stop_index,
    )
    from app.services import stop_cache  # noqa: PLC0415
    from app.services.iett_client import IettApiError, IettClient  # noqa: PLC0415

    logger.info("Stop indexer started — preloading persistent stop cache…")
    try:
        preload_fut = asyncio.get_running_loop().run_in_executor(None, stop_cache.get_all_stops)
        _active_preload_worker_fut = preload_fut
        try:
            cached_stops = await asyncio.shield(preload_fut)
        finally:
            if _active_preload_worker_fut is preload_fut and preload_fut.done():
                _active_preload_worker_fut = None
        if cached_stops:
            record_stops_batch(cached_stops, persist=False)
            logger.info("Preloaded %d stops from persistent stop cache", len(cached_stops))
    except asyncio.CancelledError:
        logger.info("Stop indexer cancelled during preload — shutting down")
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to preload persistent stop cache: %s", exc)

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
            persisted_ok = await flush_stop_writes(timeout=30.0)
            if persisted_ok:
                logger.info("Stop index ready: %d stops indexed and persisted", len(stops))
            else:
                logger.warning(
                    "Stop index ready in memory (%d stops), but SQLite persistence degraded",
                    len(stops),
                )
        except IettApiError as exc:
            logger.warning("Stop index fetch failed (will retry in 60 s): %s", exc)
            await asyncio.sleep(60)
            continue
        except asyncio.CancelledError:
            logger.info("Stop indexer cancelled — shutting down")
            raise
        except Exception:  # noqa: BLE001
            logger.exception("Unexpected error in stop indexer")
            await asyncio.sleep(60)
            continue

        # Wait until next daily refresh
        try:
            await asyncio.sleep(_REFRESH_INTERVAL)
        except asyncio.CancelledError:
            logger.info("Stop indexer cancelled during sleep")
            raise
