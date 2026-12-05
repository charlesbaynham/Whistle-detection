from __future__ import annotations

from typing import Any
from urllib.parse import quote

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from yarl import URL

TIMEOUT = aiohttp.ClientTimeout(total=5)


class WhistleApiError(Exception):
    pass


class InvalidAuth(WhistleApiError):
    pass


class NotFound(WhistleApiError):
    pass


class Conflict(WhistleApiError):
    pass


RAISES = {401: InvalidAuth, 403: InvalidAuth, 404: NotFound, 409: Conflict}


class WhistleApi:
    def __init__(self, hass: HomeAssistant, url: str, token: str, dataset: str = "default"):
        self.session = async_get_clientsession(hass)
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}
        self.dataset = dataset

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            async with self.session.request(method, URL(self.url + path, encoded=True), headers=self.headers,
                                            timeout=TIMEOUT, **kwargs) as r:
                if r.status in RAISES:
                    raise RAISES[r.status]
                r.raise_for_status()
                return await r.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as e:
            raise WhistleApiError(str(e)) from e

    def _label_path(self, label: str) -> str:
        return f"/api/labels/{quote(self.dataset, safe='')}/{quote(label, safe='')}"

    async def status(self) -> dict[str, Any]:
        return await self._request("GET", "/api/status")

    async def firmware_latest(self) -> dict[str, Any]:
        return await self._request("GET", "/api/firmware/latest")

    async def patterns(self) -> list[dict[str, Any]]:
        return await self._request("GET", f"/api/patterns?dataset={quote(self.dataset, safe='')}")

    async def rename_label(self, label: str, new: str) -> dict[str, Any]:
        return await self._request("PATCH", self._label_path(label), json={"label": new})

    async def delete_label(self, label: str) -> None:
        await self._request("DELETE", self._label_path(label))

    async def learn_start(self, label: str, node: str, takes: int, timeout_s: int) -> str:
        body = {"label": label, "node": node, "takes": takes, "timeout_s": timeout_s}
        return (await self._request("POST", "/api/learn", json=body))["id"]

    async def learn_session(self, session: str) -> dict[str, Any]:
        return await self._request("GET", f"/api/learn/{quote(session, safe='')}")

    async def learn_accept(self, session: str, force: bool) -> dict[str, Any]:
        return await self._request("POST", f"/api/learn/{quote(session, safe='')}/accept", json={"force": force})

    async def learn_cancel(self, session: str) -> None:
        await self._request("DELETE", f"/api/learn/{quote(session, safe='')}")
