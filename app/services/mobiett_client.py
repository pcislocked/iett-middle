"""New JSON Mobiett Client for iett-middle (consolidated behind ntcapi_client governor)."""

import logging
from typing import Any

import aiohttp

from app.config import settings
from app.services import ntcapi_client
from app.services.iett_client import IettApiError
from app.services.ntcapi_client import ExternalNtcApiBudgetError, NtcApiError

logger = logging.getLogger(__name__)

MOBIETT_AUTH_URL = "https://ntcapi.iett.istanbul/oauth2/v2/auth"
MOBIETT_SERVICE_URL = "https://ntcapi.iett.istanbul/service"


class MobiettApiError(IettApiError):
    """Raised when an API call fails."""


class MobiettClient:
    _hat_id_cache: dict[str, int | None] = {}

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def _ensure_token(self) -> str:
        """Fetch and cache OAuth2 token through the shared ntcapi_client governor."""
        try:
            return await ntcapi_client._ensure_token(self._session)
        except ExternalNtcApiBudgetError:
            raise
        except NtcApiError as e:
            raise MobiettApiError(f"OAuth2 failed: {e}") from e

    async def _post_service(self, alias: str, data: dict[str, Any] | None = None) -> Any:
        """Make a governed POST request to the shared ntcapi /service endpoint."""
        try:
            return await ntcapi_client._call_service(self._session, alias, data or {})
        except ExternalNtcApiBudgetError:
            raise
        except NtcApiError as e:
            raise MobiettApiError(f"Mobiett API ({alias}) failed: {e}") from e

    async def get_hat_id(self, hat_kodu: str) -> int | None:
        """Get the numeric HAT_ID for a route (e.g. 14M -> 497)."""
        hat_kodu_upper = hat_kodu.upper().strip()
        cached_id = MobiettClient._hat_id_cache.get(hat_kodu_upper)
        if cached_id is not None:
            return cached_id

        # Bound cache size to prevent memory leak
        if len(MobiettClient._hat_id_cache) >= 2000:
            MobiettClient._hat_id_cache.pop(next(iter(MobiettClient._hat_id_cache)))

        # Use mainGetRoute to find the HAT_ID across outgoing/return directions without caching misses
        for yon in ("119", "120"):
            res = await self._post_service(
                "mainGetRoute",
                {
                    "HATYONETIM.GUZERGAH.YON": yon,
                    "HATYONETIM.HAT.HAT_KODU": hat_kodu_upper,
                },
            )
            if not res or not isinstance(res, list):
                continue
            for item in res:
                if isinstance(item, dict) and item.get("HAT_ID"):
                    hat_id = int(item["HAT_ID"])
                    MobiettClient._hat_id_cache[hat_kodu_upper] = hat_id
                    return hat_id

        return None

    async def get_live_fleet(self, hat_kodu: str) -> list[dict[str, Any]]:
        """Get live locations of all buses on a route via ybs point-passing."""
        hat_id = await self.get_hat_id(hat_kodu)
        if not hat_id:
            logger.warning(f"Could not resolve HAT_ID for route {hat_kodu}")
            return []

        res = await self._post_service(
            "ybs",
            {
                "method": "POST",
                "path": ["real-time-information", "point-passing", str(hat_id)],
                "data": {
                    "password": settings.ntcapi_ybs_password,
                    "username": settings.ntcapi_ybs_username,
                },
            },
        )

        return res if isinstance(res, list) else []

    async def get_stop_detail(self, dcode: str) -> dict[str, Any] | None:
        """Get stop details (name, coordinates) using mainGetBusStop."""
        res = await self._post_service("mainGetBusStop", {"HATYONETIM.DURAK.DURAK_KODU": dcode})

        if not res or not isinstance(res, list):
            return None

        return res[0]

    async def get_stop_announcements(self, dcode: str) -> list[dict[str, Any]]:
        """Get stop-status traffic announcements from ybs."""
        res = await self._post_service(
            "ybs",
            {
                "method": "POST",
                "path": ["real-time-information", "stop-status", str(dcode)],
                "data": {
                    "password": settings.ntcapi_ybs_password,
                    "username": settings.ntcapi_ybs_username,
                },
            },
        )

        if not res or not isinstance(res, dict):
            return []

        data = res.get(str(dcode))
        if not isinstance(data, dict):
            return []
        duyuru = data.get("duyuru")
        return duyuru if isinstance(duyuru, list) else []
