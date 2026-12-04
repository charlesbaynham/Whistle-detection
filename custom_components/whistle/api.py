from __future__ import annotations

from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

TIMEOUT = aiohttp.ClientTimeout(total=5)


class WhistleApiError(Exception):
    pass


class InvalidAuth(WhistleApiError):
    pass


class WhistleApi:
    def __init__(self, hass: HomeAssistant, url: str, token: str):
        self.session = async_get_clientsession(hass)
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}

    async def status(self) -> dict[str, Any]:
        try:
            async with self.session.get(f"{self.url}/api/status", headers=self.headers, timeout=TIMEOUT) as r:
                if r.status in (401, 403):
                    raise InvalidAuth
                r.raise_for_status()
                return await r.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as e:
            raise WhistleApiError(str(e)) from e
