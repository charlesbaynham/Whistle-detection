"""One firmware update entity per node, on the node's own MQTT-discovered device."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from homeassistant.components import mqtt
from homeassistant.components.update import UpdateDeviceClass, UpdateEntity, UpdateEntityFeature
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import WhistleConfigEntry
from .const import FIRMWARE_PATH, INSTALL_TIMEOUT_S, SCHEMA, device_identifier
from .coordinator import ServerCoordinator

TRANSFERRING = {"downloading", "verifying"}


async def async_setup_entry(hass: HomeAssistant, entry: WhistleConfigEntry, add: AddEntitiesCallback) -> None:
    hub = entry.runtime_data
    if (server := hub.server) is None:
        return

    awaiting_device: set[str] = set()

    def add_node(node: str) -> None:
        if device := dr.async_get(hass).async_get_device(identifiers={device_identifier(node)}):
            awaiting_device.discard(node)
            add([NodeFirmware(entry, server, node, device)])
        else:
            awaiting_device.add(node)

    @callback
    def on_device_registry_updated(event: Event) -> None:
        for node in list(awaiting_device):
            add_node(node)

    for node in hub.nodes:
        add_node(node)
    hub.node_listeners.append(add_node)
    entry.async_on_unload(lambda: hub.node_listeners.remove(add_node))
    entry.async_on_unload(hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, on_device_registry_updated))


class NodeFirmware(CoordinatorEntity[ServerCoordinator], UpdateEntity):
    _attr_has_entity_name = True
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS

    def __init__(self, entry: WhistleConfigEntry, coordinator: ServerCoordinator, node: str, device: dr.DeviceEntry):
        super().__init__(coordinator)
        self.node = node
        self.entity_id = f"update.whistle_{node}_firmware"
        self._attr_unique_id = f"{entry.entry_id}_{node}_firmware"
        self.device_entry = device  # MQTT discovery owns the device; device_info would create our own
        self._installed: str | None = None
        self._ota: dict[str, Any] = {}
        self._installing = False
        self._changed = asyncio.Event()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        for suffix, handler in (("info", self._on_info), ("ota", self._on_ota)):
            self.async_on_remove(await mqtt.async_subscribe(self.hass, f"whistle/{self.node}/{suffix}", handler))

    @property
    def available(self) -> bool:
        return True

    @property
    def installed_version(self) -> str | None:
        return self._installed

    @property
    def latest_version(self) -> str | None:
        return (self.coordinator.firmware or {}).get("rev")

    @property
    def in_progress(self) -> bool:
        return self._installing or self._ota.get("state") in TRANSFERRING

    @property
    def update_percentage(self) -> int | None:
        return self._ota.get("pct") if self._ota.get("state") in TRANSFERRING else None

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        return latest_version != installed_version  # git revisions do not order; a dirty `+` build differs too

    def _parse(self, msg: mqtt.ReceiveMessage) -> dict[str, Any] | None:
        try:
            p = json.loads(msg.payload)
        except ValueError:
            return None
        return p if isinstance(p, dict) and p.get("v") == SCHEMA else None

    @callback
    def _on_info(self, msg: mqtt.ReceiveMessage) -> None:
        if (p := self._parse(msg)) is not None:
            self._installed = p.get("fw")
            self._notify()

    @callback
    def _on_ota(self, msg: mqtt.ReceiveMessage) -> None:
        if (p := self._parse(msg)) is not None:
            self._ota = p
            self._notify()

    def _notify(self) -> None:
        self.async_write_ha_state()
        self._changed.set()

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        await self.coordinator.async_load_firmware()
        if (image := self.coordinator.firmware) is None:
            raise HomeAssistantError("The whistle-lab server has no firmware image")
        self._ota = {}
        self._installing = True
        try:
            cmd = {"cmd": "ota", "url": FIRMWARE_PATH.format(rev=image["rev"]), "sha256": image["sha256"],
                   "size": image["size"], "rev": image["rev"]}
            await mqtt.async_publish(self.hass, f"whistle/{self.node}/cmd", json.dumps(cmd, separators=(",", ":")), qos=1)
            await self._wait_for(image["rev"])
        finally:
            self._installing = False

    async def _wait_for(self, rev: str) -> None:
        deadline = self.hass.loop.time() + INSTALL_TIMEOUT_S
        while self._installed != rev:
            if self._ota.get("state") == "error":
                raise HomeAssistantError(f"{self.node} did not update to {rev}: {self._ota.get('error', 'unknown error')}")
            self._changed.clear()
            try:
                async with asyncio.timeout(deadline - self.hass.loop.time()):
                    await self._changed.wait()
            except TimeoutError:
                raise HomeAssistantError(f"{self.node} did not report {rev} within {INSTALL_TIMEOUT_S} s") from None
