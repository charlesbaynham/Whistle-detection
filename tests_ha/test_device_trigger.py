"""Device triggers on the Whistle service device: one `heard` trigger per pattern, optional area filter."""

import json

import pytest
from homeassistant.components.device_automation import DeviceAutomationType, async_get_device_automations
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component

from test_integration import DOMAIN, detect, online, setup  # noqa: F401
from test_patterns import DOORBELL, LIGHTS, setup_entry


def service_device(hass):
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    return dr.async_get(hass).async_get_device(identifiers={(DOMAIN, entry.entry_id)})


async def triggers(hass, device_id):
    found = await async_get_device_automations(hass, DeviceAutomationType.TRIGGER, [device_id])
    return {(t["type"], t["subtype"]) for t in found[device_id] if t["domain"] == DOMAIN}


async def automate(hass, device_id, *, area_id=None, subtype="high_low_high"):
    trigger = {"trigger": "device", "domain": DOMAIN, "device_id": device_id, "type": "heard", "subtype": subtype}
    if area_id:
        trigger["area_id"] = area_id
    assert await async_setup_component(hass, "automation", {"automation": {
        "triggers": [trigger],
        "actions": [{"event": "whistled", "event_data": {"area": "{{ trigger.event.data.area_id }}"}}],
    }})


def count_whistled(hass):
    calls = []
    hass.bus.async_listen("whistled", lambda e: calls.append(e.data))
    return calls


async def test_lists_a_trigger_per_pattern_on_the_service_device_only(hass: HomeAssistant, aioclient_mock, mqtt_mock):
    await setup_entry(hass, aioclient_mock, DOORBELL, LIGHTS)
    online(hass, "f00001")
    detect(hass, "f00001", 25, etype="two_up")
    await hass.async_block_till_done()
    node = dr.async_get(hass).async_get_or_create(
        config_entry_id=hass.config_entries.async_entries(DOMAIN)[0].entry_id, identifiers={("mqtt", "whistle_f00001")})
    assert await triggers(hass, service_device(hass).id) == {
        ("heard", "door_bell"), ("heard", "lights"), ("heard", "two_up")}
    assert await triggers(hass, node.id) == set()


async def test_fires_on_the_pattern_only(hass, setup):
    calls = count_whistled(hass)
    await automate(hass, service_device(hass).id)
    online(hass, "f00001")
    detect(hass, "f00001", 25, etype="two_up", id_="a")
    await hass.async_block_till_done()
    assert len(calls) == 0
    detect(hass, "f00001", 25, id_="c")
    await hass.async_block_till_done()
    assert len(calls) == 1


@pytest.mark.parametrize("room, fires", [("Lounge", True), ("Kitchen", False)])
async def test_area_filter(hass, setup, room, fires):
    calls = count_whistled(hass)
    area = next(a for a in ar.async_get(hass).async_list_areas() if a.name == room)
    await automate(hass, service_device(hass).id, area_id=area.id)
    online(hass, "f00002")
    detect(hass, "f00002", 25)
    await hass.async_block_till_done()
    assert [c["area"] for c in calls] == ([area.id] if fires else [])


async def test_capabilities_offer_area(hass, setup):
    from custom_components.whistle.device_trigger import async_get_trigger_capabilities

    caps = await async_get_trigger_capabilities(hass, {})
    assert [str(k) for k in caps["extra_fields"].schema] == ["area_id"]


async def test_feedback_ok_for_device_trigger_automation(hass, setup):
    await automate(hass, service_device(hass).id)
    online(hass, "f00001")
    detect(hass, "f00001", 25)
    detect(hass, "f00001", 25, etype="two_up", id_="o")
    await hass.async_block_till_done()
    sent = {json.loads(c.args[1])["id"]: json.loads(c.args[1])["result"]
            for c in setup.async_publish.call_args_list if c.args[0].endswith("/feedback")}
    assert sent == {"x-1": "ok", "o": "no_action"}

