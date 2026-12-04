from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from .const import CONF_URL, DOMAIN


def service_device(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)}, name="Whistle", manufacturer="Whistle",
        entry_type=DeviceEntryType.SERVICE, configuration_url=entry.data.get(CONF_URL) or None,
    )
