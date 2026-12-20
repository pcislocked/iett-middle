"""New JSON Mobiett Client for iett-middle."""

import logging
import time
from typing import Any

import aiohttp

from app.config import settings
from app.services.iett_client import IettApiError
from app.utils.lock import LazyLock

logger = logging.getLogger(__name__)

MOBIETT_AUTH_URL = "https://ntcapi.iett.istanbul/oauth2/v2/auth"
MOBIETT_SERVICE_URL = "https://ntcapi.iett.istanbul/service"


class MobiettApiError(IettApiError):
    """Raised when an API call fails."""


class MobiettClient:
    _access_token: str | None = None
    _token_expires_at: float = 0.0
    _auth_lock = LazyLock()
    _hat_id_cache: dict[str, int | None] = {}

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def _ensure_token(self) -> str:
        """Fetch and cache OAuth2 token if missing or expired."""
        if MobiettClient._access_token and time.monotonic() < MobiettClient._token_expires_at:
            return MobiettClient._access_token

        async with MobiettClient._auth_lock:
            # Check again inside lock
            if MobiettClient._access_token and time.monotonic() < MobiettClient._token_expires_at:
                return MobiettClient._access_token

            payload = {
                "client_id": settings.ntcapi_client_id,
                "client_secret": settings.ntcapi_client_secret,
                "grant_type": "client_credentials",
                "scope": settings.ntcapi_scope,
            }
            try:
                async with self._session.post(
                    MOBIETT_AUTH_URL,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=8.0, connect=3.0, sock_connect=3.0),
                ) as resp:
                    resp.raise_for_status()
                    data = await resp.json()
                    token = str(data["access_token"])
                    MobiettClient._access_token = token
                    # Token expires in 3600 seconds, refresh a bit early (3500)
                    raw_exp = data.get("expires_in")
                    if (
                        isinstance(raw_exp, (int, float))
                        and not isinstance(raw_exp, bool)
                        and raw_exp > 0
                    ):
                        expires_in = float(raw_exp)
                    else:
                        expires_in = 3600.0
                    MobiettClient._token_expires_at = time.monotonic() + max(
                        0.0, expires_in - 100.0
                    )
                    return token
            except Exception as e:
                raise MobiettApiError(f"OAuth2 failed: {e}") from e

    async def _post_service(self, alias: str, data: dict[str, Any] | None = None) -> Any:
        """Make a POST request to the Mobiett /service endpoint."""
        token = await self._ensure_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
        }
        payload: dict[str, Any] = {"alias": alias}
        if data:
            payload["data"] = data

        try:
            async with self._session.post(
                MOBIETT_SERVICE_URL,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=8.0, connect=3.0, sock_connect=3.0),
            ) as resp:
                resp.raise_for_status()
                from app.utils.http import read_bounded_json

                return await read_bounded_json(resp)
        except aiohttp.ClientResponseError as e:
            if e.status == 401:
                MobiettClient._access_token = None
            raise MobiettApiError(f"Mobiett API ({alias}) failed: {e}") from e
        except Exception as e:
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
        from app.services.iett_client import IettApiError
        from app.services.iett_parser import (
            SoapPayloadError,
            has_upstream_error_indicator,
            validate_utf8_text,
        )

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

        if not isinstance(res, dict):
            raise IettApiError(f"Malformed Mobiett stop-status response type: {type(res).__name__}")
        if has_upstream_error_indicator(res):
            raise IettApiError(f"Mobiett stop-status returned top-level error envelope for {dcode}")
        if not res:
            return []
        key = str(dcode)
        if key not in res:
            raise IettApiError(f"Mobiett stop-status payload missing stop key {key}")

        data = res.get(key)
        if data is None:
            return []
        if not isinstance(data, dict):
            raise IettApiError(f"Malformed Mobiett stop-status entry for {key}")
        if has_upstream_error_indicator(data):
            raise IettApiError(f"Mobiett stop-status returned error envelope for {key}")

        duyuru = data.get("duyuru")
        if duyuru is None:
            return []
        if not isinstance(duyuru, list):
            raise IettApiError(f"Malformed Mobiett duyuru field for {key}")

        validated: list[dict[str, Any]] = []
        for item in duyuru:
            if not isinstance(item, dict):
                raise IettApiError(f"Malformed Mobiett announcement entry for {key}")
            if has_upstream_error_indicator(item):
                raise IettApiError(f"Mobiett announcement entry returned error for {key}")
            for field in ("HAT", "BILGI", "GUNCELLEME_SAATI"):
                val = item.get(field)
                if val is not None:
                    if not isinstance(val, str):
                        raise IettApiError(
                            f"Malformed Mobiett announcement field {field} for {key}"
                        )
                    try:
                        validate_utf8_text(val, field)
                    except SoapPayloadError as exc:
                        raise IettApiError(
                            f"Invalid Unicode in Mobiett announcement field {field} for {key}"
                        ) from exc
            validated.append(item)
        return validated
