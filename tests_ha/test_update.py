"""The per-node firmware update entity: versions from `info`, progress from `ota`, install via the `ota` cmd."""

import asyncio
import json

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_mqtt_message

from conftest import mqtt_device
from test_server import FIRMWARE, GOOD, PATTERNS, STATUS, URL, configured, poll

OLD, NEW = "a1b2c3d", "e4f5a6b"
IMAGE = {"rev": NEW, "sha256": "ab" * 32, "size": 1048576, "built_at": "2026-12-04T10:00:00Z"}
ENTITY = "update.whistle_f00001_firmware"


@pytest.fixture
async def node(hass, aioclient_mock, mqtt_mock):
    aioclient_mock.get(FIRMWARE, json=IMAGE)
    mqtt_device(hass)
    mqtt_device(hass, "f00002")
    entry = await configured(hass, aioclient_mock, mqtt_mock, url=URL, api_token="tok")
    async_fire_mqtt_message(hass, "whistle/f00001/status", "online")
    info(hass, OLD)
    await hass.async_block_till_done()
    return entry


def info(hass, fw, node="f00001"):
    async_fire_mqtt_message(hass, f"whistle/{node}/info", json.dumps({"v": 1, "node": node, "fw": fw}))


def ota(hass, state, pct=0, rev=NEW, error=None):
    p = {"v": 1, "state": state, "pct": pct, "rev": rev, **({"error": error} if error else {})}
    async_fire_mqtt_message(hass, "whistle/f00001/ota", json.dumps(p))


async def settle():
    """Not async_block_till_done: that waits for the running install service call."""
    await asyncio.sleep(0.05)


async def install(hass):
    return asyncio.create_task(hass.services.async_call("update", "install", {"entity_id": ENTITY}, blocking=True))


def sent_cmds(mqtt_mock):
    return [json.loads(c.args[1]) for c in mqtt_mock.async_publish.call_args_list if c.args[0] == "whistle/f00001/cmd"]


async def test_entity_per_node_on_the_nodes_own_device(hass, node):
    async_fire_mqtt_message(hass, "whistle/f00002/status", "online")
    await hass.async_block_till_done()
    assert hass.states.get("update.whistle_f00002_firmware")
    s = hass.states.get(ENTITY)
    assert (s.state, s.attributes["installed_version"], s.attributes["latest_version"]) == ("on", OLD, NEW)
    device = dr.async_get(hass).async_get_device(identifiers={("mqtt", "whistle_f00001")})
    assert er.async_get(hass).async_get(ENTITY).device_id == device.id
    assert device.name == "whistle-echo"
    assert node.entry_id not in device.config_entries


async def test_no_device_of_ours_carries_an_mqtt_identifier(hass, node):
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), node.entry_id)
    assert not [d for d in devices if any(domain == "mqtt" for domain, _ in d.identifiers)]


async def test_entity_waits_for_the_device_to_be_discovered(hass, aioclient_mock, mqtt_mock):
    aioclient_mock.get(FIRMWARE, json=IMAGE)
    entry = await configured(hass, aioclient_mock, mqtt_mock, url=URL, api_token="tok")
    async_fire_mqtt_message(hass, "whistle/f00001/status", "online")
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get(ENTITY) is None
    device = mqtt_device(hass)
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get(ENTITY).device_id == device.id
    assert dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) != []


async def test_stray_mqtt_device_from_earlier_versions_is_removed(hass, aioclient_mock, mqtt_mock):
    aioclient_mock.get(FIRMWARE, json=IMAGE)
    entry = MockConfigEntry(domain="whistle", unique_id="whistle", data={"url": URL, "api_token": "tok"})
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    stray = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("mqtt", "whistle_f00001")}, name="Whistle")
    real = mqtt_device(hass)
    assert stray.id != real.id or entry.entry_id in real.config_entries
    aioclient_mock.get(STATUS, json=GOOD)
    aioclient_mock.get(PATTERNS, json=[])
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not [d for d in dr.async_entries_for_config_entry(registry, entry.entry_id)
                if any(domain == "mqtt" for domain, _ in d.identifiers)]
    assert registry.async_get(real.id) is not None


async def test_up_to_date_and_dirty_builds(hass, node):
    info(hass, NEW)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "off"
    info(hass, NEW + "+")
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "on"


async def test_no_server_image_means_unknown(hass, aioclient_mock, mqtt_mock):
    aioclient_mock.get(FIRMWARE, status=404)
    mqtt_device(hass)
    await configured(hass, aioclient_mock, mqtt_mock, url=URL, api_token="tok")
    async_fire_mqtt_message(hass, "whistle/f00001/status", "online")
    info(hass, OLD)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "unknown"


async def test_no_server_no_update_entities(hass, aioclient_mock, mqtt_mock):
    await configured_without_server(hass, mqtt_mock)
    async_fire_mqtt_message(hass, "whistle/f00001/status", "online")
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY) is None


async def test_install_publishes_relative_url_and_completes_when_node_reports_new_rev(hass, node, mqtt_mock):
    task = await install(hass)
    await settle()
    assert sent_cmds(mqtt_mock) == [{"cmd": "ota", "url": f"/api/device/firmware/{NEW}.bin", "sha256": IMAGE["sha256"],
                                     "size": IMAGE["size"], "rev": NEW}]
    ota(hass, "downloading", 40)
    await settle()
    a = hass.states.get(ENTITY).attributes
    assert a["in_progress"] is True and a["update_percentage"] == 40
    ota(hass, "rebooting", 100)
    info(hass, NEW)
    await asyncio.wait_for(task, 5)
    s = hass.states.get(ENTITY)
    assert s.state == "off" and s.attributes["in_progress"] is False


async def test_node_error_fails_the_install(hass, node):
    task = await install(hass)
    await settle()
    ota(hass, "error", 0, error="sha256_mismatch")
    with pytest.raises(HomeAssistantError, match="sha256_mismatch"):
        await asyncio.wait_for(task, 5)
    assert hass.states.get(ENTITY).attributes["in_progress"] is False


async def test_install_times_out(hass, node, monkeypatch):
    monkeypatch.setattr("custom_components.whistle.update.INSTALL_TIMEOUT_S", 0.05)
    with pytest.raises(HomeAssistantError, match="did not report"):
        await hass.services.async_call("update", "install", {"entity_id": ENTITY}, blocking=True)


async def test_install_without_server_image(hass, node, aioclient_mock):
    aioclient_mock.clear_requests()
    aioclient_mock.get(FIRMWARE, status=404)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("update", "install", {"entity_id": ENTITY}, blocking=True)


async def configured_without_server(hass, mqtt_mock):
    entry = MockConfigEntry(domain="whistle", unique_id="whistle")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_latest_version_refreshes_every_few_minutes_not_every_poll(hass, node, aioclient_mock):
    server = node.runtime_data.server
    n = len([c for c in aioclient_mock.mock_calls if c[1].path == "/api/firmware/latest"])
    await poll(hass)
    assert len([c for c in aioclient_mock.mock_calls if c[1].path == "/api/firmware/latest"]) == n
    aioclient_mock.clear_requests()
    aioclient_mock.get(STATUS, json=GOOD)
    aioclient_mock.get(FIRMWARE, json={**IMAGE, "rev": "0ddba11"})
    server._firmware_checked -= 600
    await poll(hass)
    assert hass.states.get(ENTITY).attributes["latest_version"] == "0ddba11"
