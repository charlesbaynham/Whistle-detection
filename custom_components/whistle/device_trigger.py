"""Device triggers on the Whistle service device: `heard` + pattern slug, optionally restricted to an area."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.components.device_automation import DEVICE_TRIGGER_BASE_SCHEMA
from homeassistant.components.homeassistant.triggers import event as event_trigger
from homeassistant.const import CONF_DEVICE_ID, CONF_DOMAIN, CONF_PLATFORM, CONF_TYPE
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector
from homeassistant.helpers.trigger import TriggerActionType, TriggerInfo
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, EVENT_HEARD, TRIGGER_HEARD

CONF_AREA_ID = "area_id"
CONF_SUBTYPE = "subtype"

TRIGGER_SCHEMA = DEVICE_TRIGGER_BASE_SCHEMA.extend(
    {
        vol.Required(CONF_TYPE): TRIGGER_HEARD,
        vol.Required(CONF_SUBTYPE): cv.string,
        vol.Optional(CONF_AREA_ID): cv.string,
    }
)


def _patterns(hass: HomeAssistant, device_id: str) -> list[str]:
    """Library slugs (the subentries) plus the event types event.whistle has declared, which add those already heard."""
    if (device := dr.async_get(hass).async_get(device_id)) is None:
        return []
    entry_ids = {i for d, i in device.identifiers if d == DOMAIN}
    slugs: list[str] = []
    for entry_id in entry_ids:
        if entry := hass.config_entries.async_get_entry(entry_id):
            slugs += [s.unique_id for s in entry.subentries.values() if s.unique_id]
    for entity in er.async_entries_for_device(er.async_get(hass), device_id):
        if (state := hass.states.get(entity.entity_id)) and entity.domain == "event":
            slugs += state.attributes.get("event_types", [])
    return sorted(set(slugs))


async def async_get_triggers(hass: HomeAssistant, device_id: str) -> list[dict[str, str]]:
    return [
        {CONF_PLATFORM: "device", CONF_DOMAIN: DOMAIN, CONF_DEVICE_ID: device_id, CONF_TYPE: TRIGGER_HEARD,
         CONF_SUBTYPE: slug}
        for slug in _patterns(hass, device_id)
    ]


async def async_get_trigger_capabilities(hass: HomeAssistant, config: ConfigType) -> dict[str, vol.Schema]:
    return {"extra_fields": vol.Schema({vol.Optional(CONF_AREA_ID): selector.AreaSelector()})}


async def async_attach_trigger(
    hass: HomeAssistant, config: ConfigType, action: TriggerActionType, trigger_info: TriggerInfo
) -> CALLBACK_TYPE:
    event_data = {"pattern": config[CONF_SUBTYPE]}
    if CONF_AREA_ID in config:
        event_data[CONF_AREA_ID] = config[CONF_AREA_ID]
    event_config = event_trigger.TRIGGER_SCHEMA(
        {event_trigger.CONF_PLATFORM: "event", event_trigger.CONF_EVENT_TYPE: EVENT_HEARD,
         event_trigger.CONF_EVENT_DATA: event_data}
    )
    return await event_trigger.async_attach_trigger(hass, event_config, action, trigger_info, platform_type="device")
