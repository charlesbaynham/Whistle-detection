from __future__ import annotations

import asyncio
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
from homeassistant.helpers.service_info.mqtt import MqttServiceInfo

from . import learn
from .api import Conflict, InvalidAuth, NotFound, WhistleApi, WhistleApiError
from .const import (
    CONF_API_TOKEN,
    CONF_COLLECT_S,
    CONF_CONFIDENT_DB,
    CONF_LABEL,
    CONF_MATCH_S,
    CONF_MAX_AGE_S,
    CONF_NODE,
    CONF_URL,
    DEFAULTS,
    DOMAIN,
    LEARN_POLL_S,
    LEARN_TAKES,
    SUBENTRY_PATTERN,
)


class WhistleConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self.server: dict[str, str] = {}

    async def async_step_mqtt(self, discovery_info: MqttServiceInfo) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return await self.async_step_user()

    async def async_step_hassio(self, discovery_info: HassioServiceInfo) -> ConfigFlowResult:
        cfg = discovery_info.config
        self.server = {CONF_URL: f"http://{cfg['host']}:{cfg['port']}", CONF_API_TOKEN: cfg["api_token"]}
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured(updates=self.server, reload_on_update=False)
        return await self.async_step_hassio_confirm()

    async def async_step_hassio_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="hassio_confirm", description_placeholders={"url": self.server[CONF_URL]})
        return self.async_create_entry(title="Whistle", data=self.server)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is None:
            return self.async_show_form(step_id="user")
        return self.async_create_entry(title="Whistle", data=self.server)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors = {}
        if user_input is not None:
            try:
                await WhistleApi(self.hass, user_input[CONF_URL], user_input[CONF_API_TOKEN]).status()
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except WhistleApiError:
                errors["base"] = "cannot_connect"
            else:
                self.hass.config_entries.async_update_entry(entry, data={**entry.data, **user_input})
                return self.async_abort(reason="reconfigure_successful")
        current = user_input or entry.data
        schema = vol.Schema({
            vol.Required(CONF_URL, default=current.get(CONF_URL, "")): str,
            vol.Required(CONF_API_TOKEN, default=current.get(CONF_API_TOKEN, "")): str,
        })
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(entry: ConfigEntry) -> OptionsFlow:
        return WhistleOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_PATTERN: PatternSubentryFlow}


class WhistleOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = {**DEFAULTS, **self.config_entry.options}
        number = vol.All(vol.Coerce(float), vol.Range(min=0))
        schema = vol.Schema({vol.Required(k, default=current[k]): number for k in
                             (CONF_COLLECT_S, CONF_MATCH_S, CONF_CONFIDENT_DB, CONF_MAX_AGE_S)})
        return self.async_show_form(step_id="init", data_schema=schema)


def _describe(checks: dict[str, Any]) -> dict[str, str]:
    agree, fa = checks["agree"], checks["false_alarms"]
    heard = sum(t["detected"] for t in agree["per_take"])
    return {
        "agreement": f"{heard} of {len(agree['per_take'])} takes recognised by the other takes' template"
                     + ("" if agree["ok"] else " (they disagree)"),
        "too_close": f"Too close to existing: {', '.join(checks['too_close'])}" if checks["too_close"]
                     else "Not close to any existing pattern",
        "false_alarms": f"{fa['n']} false alarms in {fa['clips']} clips ({fa['hours']:.1f} h, {fa['per_hour']:.2f}/h)",
    }


class PatternSubentryFlow(ConfigSubentryFlow):
    """Add by whistling: the node records takes, the server checks them, the user accepts or discards."""

    def __init__(self) -> None:
        self.label = ""
        self.node = ""
        self.session: str | None = None
        self.task: asyncio.Task | None = None
        self.view: dict[str, Any] = {}

    @property
    def server(self):
        return getattr(self._get_entry().runtime_data, "server", None)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if self.server is None:
            return self.async_abort(reason="no_server")
        nodes = sorted(self._get_entry().runtime_data.online)
        if not nodes:
            return self.async_abort(reason="no_nodes")
        errors = {}
        if user_input is not None:
            self.label, self.node = user_input[CONF_LABEL].strip(), user_input[CONF_NODE]
            try:
                self.session = await learn.start(self.hass, self.server, self.label, self.node)
            except Conflict:
                errors[CONF_LABEL] = "label_exists_or_node_busy"
            except WhistleApiError:
                errors["base"] = "cannot_connect"
            else:
                self.task = self.hass.async_create_task(self._collect_takes())
                return await self.async_step_takes()
        schema = vol.Schema({vol.Required(CONF_LABEL): str, vol.Required(CONF_NODE, default=nodes[0]): vol.In(nodes)})
        return self.async_show_form(step_id="user", data_schema=self.add_suggested_values_to_schema(schema, user_input),
                                    errors=errors)

    async def _collect_takes(self) -> None:
        """Poll the session until it leaves waiting/checking; a lost or unreachable session ends it as `failed`."""
        self.async_update_progress(0)
        while True:
            try:
                self.view = await self.server.api.learn_session(self.session)
            except WhistleApiError:
                self.view = {"state": "failed"}
            if self.view["state"] not in ("waiting", "checking"):
                return
            self.async_update_progress(sum(t["ok"] for t in self.view["takes"]) / LEARN_TAKES)
            await asyncio.sleep(LEARN_POLL_S)

    async def async_step_takes(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if not self.task.done():
            return self.async_show_progress(
                step_id="takes", progress_action="takes", progress_task=self.task,
                description_placeholders={"label": self.label, "node": self.node, "takes": str(LEARN_TAKES)})
        return self.async_show_progress_done(next_step_id="review")

    async def async_step_review(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if self.view["state"] != "done":
            return await self._discard("learn_expired" if self.view["state"] == "expired" else "learn_failed")
        checks = self.view["checks"]
        if checks.get("error"):
            return await self._discard("learn_failed")
        return self.async_show_menu(
            step_id="review", menu_options=["accept" if checks["ok"] else "accept_anyway", "discard"],
            description_placeholders={"label": self.label, **_describe(checks)})

    async def async_step_accept(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._accept(force=False)

    async def async_step_accept_anyway(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._accept(force=True)

    async def async_step_discard(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._discard("learn_discarded")

    async def _accept(self, force: bool) -> SubentryFlowResult:
        try:
            pattern = await self.server.api.learn_accept(self.session, force)
        except WhistleApiError:  # also a 409: the checks failed after all, or the name was taken meanwhile
            return await self._discard("learn_failed")
        self.session = None
        slug = pattern["slug"]
        if self.server.subentry(slug):  # the poll mirrored it between the accept and now
            return self.async_abort(reason="learn_accepted")
        self.server.add_learned(pattern["label"], slug, pattern["n_recordings"])
        return self.async_create_entry(title=pattern["label"], unique_id=slug, data={CONF_LABEL: pattern["label"]})

    async def _discard(self, reason: str) -> SubentryFlowResult:
        await self._stop()
        return self.async_abort(reason=reason)

    async def _stop(self) -> None:
        if self.session and self.server:
            session, self.session = self.session, None
            await learn.stop(self.hass, self.server, session, self.node)

    @callback
    def async_remove(self) -> None:
        """The dialog was closed: stop collecting and release the node."""
        if self.task and not self.task.done():
            self.task.cancel()
        if self.session:
            self.hass.async_create_task(self._stop())

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        subentry = self._get_reconfigure_subentry()
        server = getattr(self._get_entry().runtime_data, "server", None)
        if server is None:
            return self.async_abort(reason="no_server")
        errors = {}
        if user_input is not None:
            label = user_input[CONF_LABEL].strip()
            try:
                await server.async_rename(subentry.unique_id, label)
            except Conflict:
                errors[CONF_LABEL] = "label_exists"
            except NotFound:
                return self.async_abort(reason="pattern_gone")
            except WhistleApiError:
                errors["base"] = "cannot_connect"
            else:
                return self.async_abort(reason="reconfigure_successful")
        current = (user_input or subentry.data)[CONF_LABEL]
        return self.async_show_form(
            step_id="reconfigure", data_schema=vol.Schema({vol.Required(CONF_LABEL, default=current): str}),
            errors=errors)
