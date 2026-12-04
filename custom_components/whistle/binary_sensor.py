from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import WhistleConfigEntry
from .coordinator import ServerCoordinator
from .entity import service_device


async def async_setup_entry(hass: HomeAssistant, entry: WhistleConfigEntry, add: AddEntitiesCallback) -> None:
    if coordinator := entry.runtime_data.server:
        add([ServerConnected(entry, coordinator)])


class ServerConnected(CoordinatorEntity[ServerCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "server_connected"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: WhistleConfigEntry, coordinator: ServerCoordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_server_connected"
        self._attr_device_info = service_device(entry)

    @property
    def available(self) -> bool:
        return True

    @property
    def is_on(self) -> bool:
        return self.coordinator.last_update_success
