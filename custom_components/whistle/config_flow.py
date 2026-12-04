from __future__ import annotations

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

from .api import Conflict, InvalidAuth, NotFound, WhistleApi, WhistleApiError
from .const import (
    CONF_API_TOKEN,
    CONF_COLLECT_S,
    CONF_CONFIDENT_DB,
    CONF_LABEL,
    CONF_MATCH_S,
    CONF_MAX_AGE_S,
    CONF_URL,
    DEFAULTS,
    DOMAIN,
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


class PatternSubentryFlow(ConfigSubentryFlow):
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return self.async_abort(reason="learn_in_panel")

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
