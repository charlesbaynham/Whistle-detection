from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import NotFound, WhistleApi, WhistleApiError
from .const import (
    CONF_API_TOKEN,
    CONF_LABEL,
    CONF_URL,
    DOMAIN,
    FIRMWARE_POLL_S,
    FAILURES_BEFORE_ISSUE,
    ISSUE_SERVER_UNREACHABLE,
    POLL_S,
    SUBENTRY_PATTERN,
)

_LOGGER = logging.getLogger(__name__)


class ServerCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls the whistle-lab server. Never raises ConfigEntryNotReady: the MQTT dedup works without the server."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=timedelta(seconds=POLL_S))
        self.url = entry.data[CONF_URL]
        self.api = WhistleApi(hass, self.url, entry.data.get(CONF_API_TOKEN, ""))
        self.failures = 0
        self.patterns: dict[str, dict[str, Any]] = {}  # slug -> the server's pattern, mirrored as subentries
        self._patterns_etag: str | None = None
        self.firmware: dict[str, Any] | None = None  # {rev, sha256, size, built_at} of the newest image, if any
        self._firmware_checked = -FIRMWARE_POLL_S
        self._mirroring = False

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
        if data["patterns_etag"] != self._patterns_etag:
            await self._load_patterns(data["patterns_etag"])
        if time.monotonic() - self._firmware_checked >= FIRMWARE_POLL_S:
            await self.async_load_firmware()
        return data

    async def async_load_firmware(self) -> None:
        """Keeps the last answer when the server cannot be asked; a 404 means it has no image."""
        try:
            self.firmware = await self.api.firmware_latest()
        except NotFound:
            self.firmware = None
        except WhistleApiError as e:
            _LOGGER.warning("Could not fetch the latest firmware: %s", e)
            return
        self._firmware_checked = time.monotonic()

    async def _load_patterns(self, etag: str) -> None:
        try:
            patterns = await self.api.patterns()
        except WhistleApiError as e:
            _LOGGER.warning("Could not fetch patterns: %s", e)
            return
        self.patterns = {}
        for p in patterns:
            self.patterns.setdefault(p["slug"], p)
        self._patterns_etag = etag
        self.mirror()

    def mirror(self) -> None:
        """Make the pattern subentries match `self.patterns`: the server is the source of truth here."""
        self._mirroring = True  # update listeners may run inside the calls below, on a half-mirrored entry
        try:
            self._mirror()
        finally:
            self._mirroring = False

    def _mirror(self) -> None:
        manager, entry = self.hass.config_entries, self.config_entry
        have = {s.unique_id: s for s in entry.subentries.values()}
        for slug, p in self.patterns.items():
            if slug not in have:
                manager.async_add_subentry(entry, ConfigSubentry(
                    data={CONF_LABEL: p["label"]}, subentry_type=SUBENTRY_PATTERN, title=p["label"], unique_id=slug))
            elif have[slug].title != p["label"]:
                manager.async_update_subentry(entry, have[slug], title=p["label"], data={CONF_LABEL: p["label"]})
        for slug in have.keys() - self.patterns.keys():
            manager.async_remove_subentry(entry, have[slug].subentry_id)

    def add_learned(self, label: str, slug: str, n_recordings: int) -> None:
        """A pattern the server just accepted: known now, so mirroring never mistakes it for a stranger."""
        self.patterns[slug] = {"label": label, "slug": slug, "n_recordings": n_recordings}
        self._patterns_etag = None  # the next poll fetches the real entry

    async def async_delete_unmirrored(self) -> None:
        """Delete from the server the patterns whose subentry the user removed."""
        if self._mirroring:
            return
        mirrored = {s.unique_id for s in self.config_entry.subentries.values()}
        for slug in self.patterns.keys() - mirrored:
            await self.async_delete(slug)

    async def async_delete(self, slug: str) -> None:
        """Server-side delete (a move to trash). The pattern leaves `patterns` first, so the removal of its
        subentry, whoever causes it, is never taken for a user deletion again."""
        if (pattern := self.patterns.pop(slug, None)) is None:
            raise NotFound(slug)
        try:
            await self.api.delete_label(pattern["label"])
        except NotFound:
            pass
        except WhistleApiError:
            self.patterns[slug] = pattern
            self._patterns_etag = None  # re-mirror on the next poll
            raise
        self.mirror()
        self.async_update_listeners()
        await self.async_request_refresh()

    async def async_rename(self, slug: str, new_label: str) -> None:
        """Rename on the server, in `patterns` and in the subentry. No await between the last two: the update
        listener must never see the new slug without its subentry."""
        if (pattern := self.patterns.get(slug)) is None:
            raise NotFound(slug)
        new_slug = (await self.api.rename_label(pattern["label"], new_label))["slug"]
        del self.patterns[slug]
        self.patterns[new_slug] = {**pattern, "label": new_label, "slug": new_slug}
        if subentry := self.subentry(slug):
            self.hass.config_entries.async_update_subentry(
                self.config_entry, subentry, unique_id=new_slug, title=new_label, data={CONF_LABEL: new_label})
        self.async_update_listeners()

    def subentry(self, slug: str) -> ConfigSubentry | None:
        return next((s for s in self.config_entry.subentries.values() if s.unique_id == slug), None)
