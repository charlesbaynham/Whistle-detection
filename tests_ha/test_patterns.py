"""The pattern library: mirrored into config subentries both ways, renamed, deleted, exposed as event types."""

from unittest import mock

import aiohttp
import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from test_integration import detect, online
from test_server import DOMAIN, PATTERNS, STATUS, URL, poll

DOORBELL = {"label": "Door bell", "slug": "door_bell"}
LIGHTS = {"label": "Lights", "slug": "lights"}
LABEL_URL = f"{URL}/api/labels/default"


def serve(aioclient_mock, *patterns, etag="e1", rename=None, delete_lights=None):
    aioclient_mock.clear_requests()
    aioclient_mock.get(STATUS, json={"version": "v", "patterns_etag": etag, "n_patterns": len(patterns)})
    aioclient_mock.get(PATTERNS, json=list(patterns))
    aioclient_mock.delete(f"{LABEL_URL}/Door%20bell", json={"moved": 2})
    aioclient_mock.delete(f"{LABEL_URL}/Lights", **(delete_lights or {"json": {"moved": 2}}))
    aioclient_mock.patch(f"{LABEL_URL}/Door%20bell", **(rename or {"json": {"label": "Chime", "slug": "chime"}}))


def writes(aioclient_mock, method):
    return [str(c[1]) for c in aioclient_mock.mock_calls if c[0] == method]


async def setup_entry(hass, aioclient_mock, *patterns):
    serve(aioclient_mock, *patterns)
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, data={"url": URL, "api_token": "t"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.fixture
async def entry(hass: HomeAssistant, aioclient_mock, mqtt_mock):
    return await setup_entry(hass, aioclient_mock, DOORBELL, LIGHTS)


def mirrored(entry):
    return {s.unique_id: s.title for s in entry.subentries.values()}


async def test_patterns_become_subentries_and_event_types(hass, entry):
    assert mirrored(entry) == {"door_bell": "Door bell", "lights": "Lights"}
    assert {s.subentry_type for s in entry.subentries.values()} == {"pattern"}
    assert set(hass.states.get("event.whistle").attributes["event_types"]) == {"door_bell", "lights"}


async def test_event_types_union_with_types_already_heard(hass, entry, mqtt_mock):
    online(hass, "f00001")
    detect(hass, "f00001", 25, etype="two_up")
    await hass.async_block_till_done()
    assert set(hass.states.get("event.whistle").attributes["event_types"]) == {"two_up", "door_bell", "lights"}


async def test_server_changes_are_mirrored_without_deleting_anything(hass, entry, aioclient_mock):
    serve(aioclient_mock, DOORBELL, {"label": "Chime", "slug": "chime"}, etag="e2")
    await poll(hass)
    assert mirrored(entry) == {"door_bell": "Door bell", "chime": "Chime"}
    assert "chime" in hass.states.get("event.whistle").attributes["event_types"]
    assert writes(aioclient_mock, "DELETE") == []


async def test_same_etag_does_not_refetch(hass, entry, aioclient_mock):
    await poll(hass)
    assert len([c for c in aioclient_mock.mock_calls if str(c[1]) == PATTERNS]) == 1


async def test_server_side_label_change_updates_the_title(hass, entry, aioclient_mock):
    serve(aioclient_mock, {"label": "Door Bell", "slug": "door_bell"}, LIGHTS, etag="e2")
    await poll(hass)
    assert mirrored(entry)["door_bell"] == "Door Bell"
    assert writes(aioclient_mock, "DELETE") == []


async def test_user_deleting_a_subentry_deletes_on_the_server_once(hass, entry, aioclient_mock):
    (doorbell,) = [s for s in entry.subentries.values() if s.unique_id == "door_bell"]
    hass.config_entries.async_remove_subentry(entry, doorbell.subentry_id)
    await hass.async_block_till_done()
    assert writes(aioclient_mock, "DELETE") == [f"{LABEL_URL}/Door%20bell"]
    serve(aioclient_mock, LIGHTS, etag="e2")
    await poll(hass)
    assert mirrored(entry) == {"lights": "Lights"} and writes(aioclient_mock, "DELETE") == []


async def test_failed_server_delete_brings_the_subentry_back(hass, entry, aioclient_mock):
    serve(aioclient_mock, DOORBELL, LIGHTS, delete_lights={"exc": aiohttp.ClientError})
    (lights,) = [s for s in entry.subentries.values() if s.unique_id == "lights"]
    hass.config_entries.async_remove_subentry(entry, lights.subentry_id)
    await hass.async_block_till_done()
    await poll(hass)
    assert mirrored(entry) == {"door_bell": "Door bell", "lights": "Lights"}


async def test_subentry_changes_do_not_reload_but_options_do(hass, entry):
    with mock.patch.object(hass.config_entries, "async_reload") as reload:
        hass.config_entries.async_add_subentry(
            entry, ConfigSubentry(data={"label": "x"}, subentry_type="pattern", title="x", unique_id="x"))
        await hass.async_block_till_done()
        reload.assert_not_called()
        hass.config_entries.async_update_entry(entry, options={"collect_s": 2.0})
        await hass.async_block_till_done()
        reload.assert_called_once_with(entry.entry_id)


async def start_rename(hass, entry, slug="door_bell"):
    sub = next(s for s in entry.subentries.values() if s.unique_id == slug)
    return await entry.start_subentry_reconfigure_flow(hass, sub.subentry_id)


async def test_reconfigure_renames_on_the_server(hass, entry, aioclient_mock):
    r = await start_rename(hass, entry)
    assert r["step_id"] == "reconfigure"
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {"label": "Chime"})
    assert r["type"] == "abort" and r["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert writes(aioclient_mock, "PATCH") == [f"{LABEL_URL}/Door%20bell"]
    assert [c[2] for c in aioclient_mock.mock_calls if c[0] == "PATCH"] == [{"label": "Chime"}]
    assert mirrored(entry) == {"chime": "Chime", "lights": "Lights"}
    assert writes(aioclient_mock, "DELETE") == []
    assert set(hass.states.get("event.whistle").attributes["event_types"]) == {"chime", "lights"}


async def test_reconfigure_name_taken(hass, entry, aioclient_mock):
    serve(aioclient_mock, DOORBELL, LIGHTS, rename={"status": 409})
    r = await start_rename(hass, entry)
    r = await hass.config_entries.subentries.async_configure(r["flow_id"], {"label": "Lights"})
    assert r["type"] == "form" and r["errors"] == {"label": "label_exists"}
    assert mirrored(entry) == {"door_bell": "Door bell", "lights": "Lights"}


async def test_adding_a_pattern_points_to_the_panel(hass, entry):
    r = await hass.config_entries.subentries.async_init((entry.entry_id, "pattern"), context={"source": "user"})
    assert r["type"] == "abort" and r["reason"] == "learn_in_panel"


async def test_service_rename(hass, entry, aioclient_mock):
    await hass.services.async_call(DOMAIN, "rename_pattern", {"pattern": "door_bell", "label": " Chime "}, blocking=True)
    assert writes(aioclient_mock, "PATCH") == [f"{LABEL_URL}/Door%20bell"]
    assert mirrored(entry) == {"chime": "Chime", "lights": "Lights"}
    assert writes(aioclient_mock, "DELETE") == []


async def test_service_rename_conflict_and_unknown(hass, entry, aioclient_mock):
    serve(aioclient_mock, DOORBELL, LIGHTS, rename={"status": 409})
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "rename_pattern", {"pattern": "door_bell", "label": "Lights"}, blocking=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "rename_pattern", {"pattern": "nope", "label": "x"}, blocking=True)


async def test_service_delete(hass, entry, aioclient_mock):
    await hass.services.async_call(DOMAIN, "delete_pattern", {"pattern": "lights"}, blocking=True)
    await hass.async_block_till_done()
    assert writes(aioclient_mock, "DELETE") == [f"{LABEL_URL}/Lights"]
    assert mirrored(entry) == {"door_bell": "Door bell"}
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "delete_pattern", {"pattern": "lights"}, blocking=True)


async def test_service_identify(hass, entry, mqtt_mock):
    await hass.services.async_call(DOMAIN, "identify", {"node": "f00002"}, blocking=True)
    mqtt_mock.async_publish.assert_called_with("whistle/f00002/cmd", '{"cmd":"identify"}', 1, False)
