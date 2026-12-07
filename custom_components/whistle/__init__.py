"""House-wide whistle events from the nodes' MQTT detections: dedup across rooms, room = loudest node's Area."""

from __future__ import annotations

import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass

import voluptuous as vol
from homeassistant.components import mqtt
from homeassistant.components.automation import DATA_COMPONENT as AUTOMATIONS
from homeassistant.components.automation import automations_with_device, automations_with_entity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError, ServiceValidationError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.typing import ConfigType

from .api import Conflict, NotFound, WhistleApiError
from .const import (
    CONF_COLLECT_S,
    CONF_CONFIDENT_DB,
    CONF_LABEL,
    CONF_MATCH_S,
    CONF_MAX_AGE_S,
    CONF_NODE,
    CONF_URL,
    DEFAULTS,
    DOMAIN,
    IGNORED_TYPES,
    ISSUE_SERVER_UNREACHABLE,
    SCHEMA,
    TOPIC_DETECTION,
    TOPIC_STATUS,
    device_identifier,
    node_of,
)
from . import learn
from .coordinator import ServerCoordinator
from .dedup import Detection, Group, Grouper, Verdict

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [Platform.EVENT, Platform.BINARY_SENSOR, Platform.SENSOR, Platform.UPDATE]

type WhistleConfigEntry = ConfigEntry[WhistleHub]


@dataclass(frozen=True)
class Heard:
    node: str
    room: str | None
    area_id: str | None
    level: float
    score: float | None


class WhistleHub:
    def __init__(self, hass: HomeAssistant, entry: WhistleConfigEntry):
        self.hass = hass
        self.opt = {**DEFAULTS, **entry.options}
        self.loaded = (dict(entry.data), dict(entry.options))
        self.grouper = Grouper(self.opt[CONF_MATCH_S], self.opt[CONF_COLLECT_S], self.opt[CONF_CONFIDENT_DB])
        self.online: set[str] = set()
        self.nodes: set[str] = set()  # every node whose status has been seen
        self.node_listeners: list = []  # callables taking a node id, called once per new node
        self.seen: deque[tuple[str, str]] = deque(maxlen=256)
        self.server = ServerCoordinator(hass, entry) if entry.data.get(CONF_URL) else None
        self.listeners: list = []  # callables taking (Verdict, list[Heard])

    async def async_start(self, entry: WhistleConfigEntry) -> None:
        for topic, cb in ((TOPIC_STATUS, self._on_status), (TOPIC_DETECTION, self._on_detection)):
            entry.async_on_unload(await mqtt.async_subscribe(self.hass, topic, cb, qos=1))

    @callback
    def _on_status(self, msg: mqtt.ReceiveMessage) -> None:
        node = node_of(msg.topic)
        if node not in self.nodes:
            self.nodes.add(node)
            for listener in self.node_listeners:
                listener(node)
        if msg.payload == "online":
            self.online.add(node)
        else:
            self.online.discard(node)

    @callback
    def _on_detection(self, msg: mqtt.ReceiveMessage) -> None:
        node = node_of(msg.topic)
        try:
            p = json.loads(msg.payload)
            if p.get("v") != SCHEMA:
                raise ValueError(f"schema {p.get('v')}")
            d = Detection(node, str(p["event_type"]), str(p["id"]), float(p.get("t") or 0), time.monotonic(),
                          float(p.get("level") or 0), p)
        except (ValueError, KeyError, TypeError) as e:
            _LOGGER.warning("whistle/%s: bad detection %r: %s", node, msg.payload, e)
            return
        if d.event_type in IGNORED_TYPES or (node, d.id) in self.seen:
            return
        self.seen.append((node, d.id))
        if d.t and abs(time.time() - d.t) > self.opt[CONF_MAX_AGE_S]:
            _LOGGER.info("whistle/%s: dropping stale %s (%.1f s old)", node, d.event_type, time.time() - d.t)
            return
        group, new = self.grouper.add(d)
        if new:
            async_call_later(self.hass, self.opt[CONF_COLLECT_S], callback(lambda _: self._close(group)))
        if self.online and self.online <= group.nodes:
            self._close(group)  # everyone who could hear it has spoken

    @callback
    def _close(self, group: Group) -> None:
        if verdict := self.grouper.close(group):
            heard = [self._heard(d) for d in verdict.ranked]
            for listener in self.listeners:
                listener(verdict, heard)

    def _heard(self, d: Detection) -> Heard:
        device = dr.async_get(self.hass).async_get_device(identifiers={device_identifier(d.node)})
        area = ar.async_get(self.hass).async_get_area(device.area_id) if device and device.area_id else None
        return Heard(d.node, area.name if area else None, area.id if area else None, d.level, d.payload.get("score"))

    def handled(self, event_type: str, entity_id: str, known_types: list[str]) -> bool:
        """Whether an enabled automation on `entity_id` acts on `event_type`: one that names it, or one that
        names no known pattern at all (a catch-all). A guess from the config text, not an evaluation.
        Device triggers on the Whistle device count like triggers on `entity_id`."""
        entity = er.async_get(self.hass).async_get(entity_id)
        by_device = automations_with_device(self.hass, entity.device_id) if entity and entity.device_id else []
        for eid in {*automations_with_entity(self.hass, entity_id), *by_device}:
            automation = self.hass.data[AUTOMATIONS].get_entity(eid)
            if automation is None or self.hass.states.is_state(eid, "off"):
                continue
            text = json.dumps(automation.raw_config or {}, default=str)
            named = {t for t in known_types if re.search(rf"\b{re.escape(t)}\b", text)}
            if event_type in named or not named:
                return True
        return False

    async def async_feedback(self, verdict: Verdict, entity_id: str, known_types: list[str]) -> None:
        result = "ok" if self.handled(verdict.event_type, entity_id, known_types) else "no_action"
        for i, d in enumerate(verdict.ranked):
            payload = json.dumps({"v": SCHEMA, "id": d.id, "result": result if i == 0 else "dup"}, separators=(",", ":"))
            await mqtt.async_publish(self.hass, f"whistle/{d.node}/feedback", payload, qos=1)


def _hub(hass: HomeAssistant) -> WhistleHub:
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise ServiceValidationError("Whistle is not set up")
    return entries[0].runtime_data


def _server(hass: HomeAssistant) -> ServerCoordinator:
    if (server := _hub(hass).server) is None:
        raise ServiceValidationError("No whistle-lab server is configured")
    return server


async def _on_server_call(call: ServiceCall, action) -> None:
    try:
        await action(_server(call.hass))
    except NotFound as e:
        raise ServiceValidationError(f"No pattern {call.data['pattern']!r}") from e
    except Conflict as e:
        raise ServiceValidationError(f"A pattern named {call.data[CONF_LABEL]!r} already exists") from e
    except WhistleApiError as e:
        raise HomeAssistantError(f"whistle-lab server: {e}") from e


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async def rename_pattern(call: ServiceCall) -> None:
        await _on_server_call(call, lambda s: s.async_rename(call.data["pattern"], call.data[CONF_LABEL].strip()))

    async def delete_pattern(call: ServiceCall) -> None:
        await _on_server_call(call, lambda s: s.async_delete(call.data["pattern"]))

    async def identify(call: ServiceCall) -> None:
        await mqtt.async_publish(hass, f"whistle/{call.data['node']}/cmd", '{"cmd":"identify"}', qos=1)

    async def learn_pattern(call: ServiceCall) -> dict[str, str]:
        try:
            session = await learn.start(hass, _server(hass), call.data[CONF_LABEL].strip(), call.data[CONF_NODE])
        except Conflict as e:
            raise ServiceValidationError("That node is already learning, or a pattern with that name exists") from e
        except WhistleApiError as e:
            raise HomeAssistantError(f"whistle-lab server: {e}") from e
        return {"session": session}

    pattern = {vol.Required("pattern"): cv.string}
    hass.services.async_register(DOMAIN, "rename_pattern", rename_pattern,
                                 vol.Schema({**pattern, vol.Required(CONF_LABEL): cv.string}))
    hass.services.async_register(DOMAIN, "delete_pattern", delete_pattern, vol.Schema(pattern))
    hass.services.async_register(
        DOMAIN, "learn", learn_pattern, vol.Schema({vol.Required(CONF_LABEL): cv.string, vol.Required(CONF_NODE): cv.string}),
        supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "identify", identify, vol.Schema({vol.Required("node"): cv.string}))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: WhistleConfigEntry) -> bool:
    if not await mqtt.async_wait_for_mqtt_client(hass):
        raise ConfigEntryNotReady("MQTT is not available")
    _drop_devices_shadowing_mqtt(hass, entry)
    entry.runtime_data = WhistleHub(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await entry.runtime_data.async_start(entry)
    entry.async_on_unload(entry.add_update_listener(_on_entry_updated))
    if server := entry.runtime_data.server:
        await server.async_refresh()
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_SERVER_UNREACHABLE)
    return True


def _drop_devices_shadowing_mqtt(hass: HomeAssistant, entry: WhistleConfigEntry) -> None:
    """Earlier versions attached update entities with an mqtt DeviceInfo, creating a second device per node."""
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        if device.identifiers and all(domain == "mqtt" for domain, _ in device.identifiers):
            registry.async_update_device(device.id, remove_config_entry_id=entry.entry_id)


async def _on_entry_updated(hass: HomeAssistant, entry: WhistleConfigEntry) -> None:
    """Options and server settings need a reload; a subentry change is a pattern the user deleted or renamed."""
    hub = entry.runtime_data
    if (dict(entry.data), dict(entry.options)) != hub.loaded:
        await hass.config_entries.async_reload(entry.entry_id)
    elif hub.server:
        try:
            await hub.server.async_delete_unmirrored()
        except WhistleApiError as e:
            _LOGGER.warning("Could not delete pattern on the server: %s", e)


async def async_unload_entry(hass: HomeAssistant, entry: WhistleConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
