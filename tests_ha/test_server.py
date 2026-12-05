"""The whistle-lab server side of the integration: Supervisor discovery, reconfigure, status entities, repair."""

from datetime import timedelta

import aiohttp
import pytest
from homeassistant.config_entries import SOURCE_HASSIO
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
    async_fire_time_changed,
)

from test_integration import detect, online

DOMAIN = "whistle"
URL = "http://addon-host:8000"
STATUS = f"{URL}/api/status"
PATTERNS = f"{URL}/api/patterns?dataset=default"
FIRMWARE = f"{URL}/api/firmware/latest"
GOOD = {"version": "abc1234", "patterns_etag": "e", "n_patterns": 2}
CONNECTED = "binary_sensor.whistle_server_connected"
VERSION = "sensor.whistle_server_version"


def discovery(host="addon-host", token="tok"):
    return HassioServiceInfo(config={"host": host, "port": 8000, "api_token": token}, name="Whistle lab",
                             slug="whistle_lab", uuid="u")


async def configured(hass, aioclient_mock, mqtt_mock, status=None, **data):
    aioclient_mock.get(STATUS, **(status or {"json": GOOD}))
    aioclient_mock.get(PATTERNS, json=[])
    aioclient_mock.get(FIRMWARE, status=404)
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def poll(hass, seconds=31):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def test_hassio_discovery_creates_entry(hass: HomeAssistant, aioclient_mock, mqtt_mock):
    aioclient_mock.get(STATUS, json=GOOD)
    aioclient_mock.get(PATTERNS, json=[])
    aioclient_mock.get(FIRMWARE, status=404)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_HASSIO}, data=discovery())
    assert r["type"] == "form" and r["step_id"] == "hassio_confirm"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["type"] == "create_entry"
    assert r["data"] == {"url": URL, "api_token": "tok"}
    await hass.async_block_till_done()
    assert hass.states.get(VERSION).state == "abc1234"
    assert aioclient_mock.mock_calls[-1][3]["Authorization"] == "Bearer tok"


async def test_hassio_discovery_updates_existing_mqtt_entry(hass, aioclient_mock, mqtt_mock):
    entry = await configured(hass, aioclient_mock, mqtt_mock)
    assert hass.states.get(CONNECTED) is None
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_HASSIO}, data=discovery())
    assert r["type"] == "abort" and r["reason"] == "already_configured"
    await hass.async_block_till_done()
    assert dict(entry.data) == {"url": URL, "api_token": "tok"}
    assert hass.states.get(CONNECTED).state == "on"


async def test_hassio_rediscovery_rotates_token(hass, aioclient_mock, mqtt_mock):
    entry = await configured(hass, aioclient_mock, mqtt_mock, url="http://old:8000", api_token="old")
    await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_HASSIO}, data=discovery(token="new"))
    await hass.async_block_till_done()
    assert entry.data["api_token"] == "new" and entry.data["url"] == URL


async def test_reconfigure(hass, aioclient_mock, mqtt_mock):
    entry = await configured(hass, aioclient_mock, mqtt_mock)
    r = await entry.start_reconfigure_flow(hass)
    assert r["step_id"] == "reconfigure"

    aioclient_mock.clear_requests()
    aioclient_mock.get(STATUS, status=403)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"url": URL, "api_token": "bad"})
    assert r["errors"] == {"base": "invalid_auth"}

    aioclient_mock.clear_requests()
    aioclient_mock.get(STATUS, exc=aiohttp.ClientError)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"url": URL, "api_token": "t"})
    assert r["errors"] == {"base": "cannot_connect"}

    aioclient_mock.clear_requests()
    aioclient_mock.get(STATUS, json=GOOD)
    aioclient_mock.get(PATTERNS, json=[])
    aioclient_mock.get(FIRMWARE, status=404)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"url": URL, "api_token": "t"})
    assert r["type"] == "abort" and r["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.data["api_token"] == "t" and hass.states.get(VERSION).state == "abc1234"


async def test_entities_on_service_device(hass, aioclient_mock, mqtt_mock):
    entry = await configured(hass, aioclient_mock, mqtt_mock, url=URL, api_token="tok")
    assert hass.states.get(CONNECTED).state == "on"
    assert hass.states.get(VERSION).state == "abc1234"
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, entry.entry_id)})
    assert device.entry_type == dr.DeviceEntryType.SERVICE
    registry = hass.data["entity_registry"]
    assert {e.entity_id for e in registry.entities.get_entries_for_device_id(device.id)} == {
        CONNECTED, VERSION, "event.whistle"}


async def test_no_url_means_no_server_entities(hass, aioclient_mock, mqtt_mock):
    await configured(hass, aioclient_mock, mqtt_mock)
    assert hass.states.get(CONNECTED) is None and hass.states.get(VERSION) is None
    assert hass.states.get("event.whistle") is not None
    assert aioclient_mock.call_count == 0


async def test_repair_after_three_failures_cleared_on_recovery(hass, aioclient_mock, mqtt_mock):
    await configured(hass, aioclient_mock, mqtt_mock, url=URL, api_token="tok")
    issues = ir.async_get(hass)
    aioclient_mock.clear_requests()
    aioclient_mock.get(STATUS, exc=aiohttp.ClientError)
    for i in range(1, 4):
        await poll(hass, 31 * i)
        assert hass.states.get(CONNECTED).state == "off"
        assert bool(issues.async_get_issue(DOMAIN, "server_unreachable")) == (i == 3)

    aioclient_mock.clear_requests()
    aioclient_mock.get(STATUS, json=GOOD)
    aioclient_mock.get(PATTERNS, json=[])
    aioclient_mock.get(FIRMWARE, status=404)
    await poll(hass, 31 * 4)
    assert hass.states.get(CONNECTED).state == "on"
    assert issues.async_get_issue(DOMAIN, "server_unreachable") is None


async def test_server_down_does_not_block_setup_or_dedup(hass, aioclient_mock, mqtt_mock):
    entry = await configured(hass, aioclient_mock, mqtt_mock, status={"exc": aiohttp.ClientError},
                             url=URL, api_token="tok")
    assert entry.state.value == "loaded"
    assert hass.states.get(CONNECTED).state == "off"
    online(hass, "f00001")
    detect(hass, "f00001", 25)
    await hass.async_block_till_done()
    assert hass.states.get("event.whistle").state != "unknown"
