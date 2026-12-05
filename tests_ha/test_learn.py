"""Add a pattern by whistling: the subentry flow's progress and review steps, and the whistle.learn service."""

import json
from unittest import mock

import pytest
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMockResponse

from test_integration import online
from test_patterns import DOORBELL, LIGHTS, DOMAIN, entry, mirrored, setup_entry, writes  # noqa: F401
from test_server import URL

LEARN = f"{URL}/api/learn"
SESSION = f"{LEARN}/s1"
NODE_CMD = "whistle/f00001/cmd"
START_CMD = '{"cmd":"learn_start","session":"s1","takes":3,"timeout_s":90}'
STOP_CMD = '{"cmd":"learn_stop"}'

TAKES = [{"ok": True}] * 3
PER_TAKE = [{"detected": True, "rho": 90.0}] * 3
GOOD_CHECKS = {"agree": {"ok": True, "per_take": PER_TAKE}, "too_close": [],
               "false_alarms": {"n": 0, "clips": 40, "hours": 1.5, "per_hour": 0.0}, "ok": True}
BAD_CHECKS = {**GOOD_CHECKS, "too_close": ["Lights"], "ok": False,
              "false_alarms": {"n": 3, "clips": 40, "hours": 1.5, "per_hour": 2.0}}


def done(checks):
    return {"state": "done", "takes": TAKES, "checks": checks}


def serve_learn(aioclient_mock, *views, start=None, accept=None):
    """`views` are what GET /api/learn/s1 answers in turn (None: 404, the session is gone); the last one repeats."""
    queue = list(views)

    async def get(method, url, data):
        view = queue.pop(0) if len(queue) > 1 else queue[0]
        return AiohttpClientMockResponse(method, url, status=404 if view is None else 200, json=view)

    aioclient_mock.post(LEARN, **(start or {"json": {"id": "s1"}}))
    aioclient_mock.request("get", SESSION, side_effect=get)
    aioclient_mock.post(f"{SESSION}/accept", **(accept or {"json": {"label": "Chime", "slug": "chime", "n_recordings": 3}}))
    aioclient_mock.delete(SESSION, json={"state": "cancelled"})


@pytest.fixture(autouse=True)
def fast_polling():
    with mock.patch("custom_components.whistle.config_flow.LEARN_POLL_S", 0):
        yield


async def begin(hass, entry, name="Chime"):
    online(hass, "f00001")
    await hass.async_block_till_done()
    r = await hass.config_entries.subentries.async_init((entry.entry_id, "pattern"), context={"source": "user"})
    assert r["type"] == "form" and r["step_id"] == "user"
    return await hass.config_entries.subentries.async_configure(r["flow_id"], {"label": name, "node": "f00001"})


async def finish_takes(hass, r):
    """The flow manager steps through progress itself once the task is done."""
    while r["type"] == "progress":
        assert r["progress_action"] == "takes"
        await hass.async_block_till_done()
        r = await hass.config_entries.subentries.async_configure(r["flow_id"])
    return r


async def choose(hass, r, option):
    return await hass.config_entries.subentries.async_configure(r["flow_id"], {"next_step_id": option})


def published(mqtt_mock):
    return [c.args[:2] for c in mqtt_mock.async_publish.call_args_list if c.args[0] == NODE_CMD]


async def test_whistle_three_takes_and_accept(hass, entry, aioclient_mock, mqtt_mock):
    serve_learn(aioclient_mock, {"state": "waiting", "takes": []}, {"state": "waiting", "takes": TAKES[:2]},
                done(GOOD_CHECKS))
    r = await begin(hass, entry)
    assert [c[2] for c in aioclient_mock.mock_calls if c[0] == "POST"] == [
        {"label": "Chime", "node": "f00001", "takes": 3, "timeout_s": 90}]
    assert published(mqtt_mock) == [(NODE_CMD, START_CMD)]

    r = await finish_takes(hass, r)
    assert r["type"] == "menu" and r["step_id"] == "review"
    assert r["menu_options"] == ["accept", "discard"]
    assert r["description_placeholders"] == {
        "label": "Chime", "agreement": "3 of 3 takes recognised by the other takes' template",
        "too_close": "Not close to any existing pattern", "false_alarms": "0 false alarms in 40 clips (1.5 h, 0.00/h)"}

    r = await choose(hass, r, "accept")
    assert r["type"] == "create_entry" and r["title"] == "Chime" and r["data"] == {"label": "Chime"}
    assert [c[2] for c in aioclient_mock.mock_calls if str(c[1]) == f"{SESSION}/accept"] == [{"force": False}]
    await hass.async_block_till_done()
    assert mirrored(entry) == {"door_bell": "Door bell", "lights": "Lights", "chime": "Chime"}
    assert writes(aioclient_mock, "DELETE") == []
    assert (NODE_CMD, STOP_CMD) not in published(mqtt_mock)


async def test_accepted_pattern_is_not_mirrored_twice(hass, entry, aioclient_mock, mqtt_mock):
    serve_learn(aioclient_mock, done(GOOD_CHECKS))
    r = await choose(hass, await finish_takes(hass, await begin(hass, entry)), "accept")
    assert r["type"] == "create_entry"
    chime = {"label": "Chime", "slug": "chime"}
    from test_patterns import poll, serve
    serve(aioclient_mock, DOORBELL, LIGHTS, chime, etag="e2")
    await poll(hass)
    assert [s.unique_id for s in entry.subentries.values()].count("chime") == 1


async def test_failed_checks_can_be_accepted_anyway(hass, entry, aioclient_mock, mqtt_mock):
    serve_learn(aioclient_mock, done(BAD_CHECKS))
    r = await finish_takes(hass, await begin(hass, entry))
    assert r["menu_options"] == ["accept_anyway", "discard"]
    assert r["description_placeholders"]["too_close"] == "Too close to existing: Lights"
    assert r["description_placeholders"]["false_alarms"] == "3 false alarms in 40 clips (1.5 h, 2.00/h)"
    r = await choose(hass, r, "accept_anyway")
    assert r["type"] == "create_entry"
    assert [c[2] for c in aioclient_mock.mock_calls if str(c[1]) == f"{SESSION}/accept"] == [{"force": True}]


async def test_discard_cancels_the_session_and_stops_the_node(hass, entry, aioclient_mock, mqtt_mock):
    serve_learn(aioclient_mock, done(GOOD_CHECKS))
    r = await choose(hass, await finish_takes(hass, await begin(hass, entry)), "discard")
    assert r["type"] == "abort" and r["reason"] == "learn_discarded"
    assert writes(aioclient_mock, "DELETE") == [SESSION]
    assert published(mqtt_mock)[-1] == (NODE_CMD, STOP_CMD)
    assert mirrored(entry) == {"door_bell": "Door bell", "lights": "Lights"}


async def test_expired_session_aborts(hass, entry, aioclient_mock, mqtt_mock):
    serve_learn(aioclient_mock, {"state": "waiting", "takes": TAKES[:1]}, {"state": "expired", "takes": TAKES[:1]})
    r = await finish_takes(hass, await begin(hass, entry))
    assert r["type"] == "abort" and r["reason"] == "learn_expired"
    assert writes(aioclient_mock, "DELETE") == [SESSION]
    assert published(mqtt_mock)[-1] == (NODE_CMD, STOP_CMD)


async def test_session_lost_on_server_restart_aborts(hass, entry, aioclient_mock, mqtt_mock):
    serve_learn(aioclient_mock, {"state": "waiting", "takes": []}, None)
    r = await finish_takes(hass, await begin(hass, entry))
    assert r["type"] == "abort" and r["reason"] == "learn_failed"


async def test_refused_start_keeps_the_form(hass, entry, aioclient_mock, mqtt_mock):
    serve_learn(aioclient_mock, done(GOOD_CHECKS), start={"status": 409})
    r = await begin(hass, entry, name="Lights")
    assert r["type"] == "form" and r["errors"] == {"label": "label_exists_or_node_busy"}
    assert published(mqtt_mock) == []


async def test_closing_the_dialog_releases_the_node(hass, entry, aioclient_mock, mqtt_mock):
    serve_learn(aioclient_mock, {"state": "waiting", "takes": []})
    r = await begin(hass, entry)
    hass.config_entries.subentries.async_abort(r["flow_id"])
    await hass.async_block_till_done()
    assert writes(aioclient_mock, "DELETE") == [SESSION]
    assert published(mqtt_mock)[-1] == (NODE_CMD, STOP_CMD)


async def test_no_online_node_aborts(hass, entry):
    r = await hass.config_entries.subentries.async_init((entry.entry_id, "pattern"), context={"source": "user"})
    assert r["type"] == "abort" and r["reason"] == "no_nodes"


async def test_service_learn_starts_a_session(hass, entry, aioclient_mock, mqtt_mock):
    serve_learn(aioclient_mock, {"state": "waiting", "takes": []})
    r = await hass.services.async_call(DOMAIN, "learn", {"label": " Chime ", "node": "f00001"},
                                       blocking=True, return_response=True)
    assert r == {"session": "s1"}
    assert [c[2] for c in aioclient_mock.mock_calls if c[0] == "POST"] == [
        {"label": "Chime", "node": "f00001", "takes": 3, "timeout_s": 90}]
    assert published(mqtt_mock) == [(NODE_CMD, START_CMD)]


async def test_service_learn_conflict(hass, entry, aioclient_mock, mqtt_mock):
    serve_learn(aioclient_mock, done(GOOD_CHECKS), start={"status": 409})
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "learn", {"label": "Lights", "node": "f00001"}, blocking=True)
    assert published(mqtt_mock) == []
