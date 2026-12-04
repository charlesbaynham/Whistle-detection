from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import WhistleApi, WhistleApiError
from .const import CONF_API_TOKEN, CONF_URL, DOMAIN, FAILURES_BEFORE_ISSUE, ISSUE_SERVER_UNREACHABLE, POLL_S

_LOGGER = logging.getLogger(__name__)


class ServerCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls the whistle-lab server. Never raises ConfigEntryNotReady: the MQTT dedup works without the server."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=timedelta(seconds=POLL_S))
        self.url = entry.data[CONF_URL]
        self.api = WhistleApi(hass, self.url, entry.data.get(CONF_API_TOKEN, ""))
        self.failures = 0

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            data = await self.api.status()
        except WhistleApiError as e:
            self.failures += 1
            if self.failures == FAILURES_BEFORE_ISSUE:
                ir.async_create_issue(
                    self.hass, DOMAIN, ISSUE_SERVER_UNREACHABLE, is_fixable=False,
                    severity=ir.IssueSeverity.WARNING, translation_key=ISSUE_SERVER_UNREACHABLE,
                    translation_placeholders={"url": self.url},
                )
            raise UpdateFailed(str(e)) from e
        self.failures = 0
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_SERVER_UNREACHABLE)
        return data
