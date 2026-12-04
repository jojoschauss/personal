"""Config flow for Voice Fallback."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import CONF_AGENTS, CONF_TIMEOUT, DEFAULT_TIMEOUT, DOMAIN


def _schema(defaults: dict[str, Any], with_name: bool) -> vol.Schema:
    fields: dict[Any, Any] = {}
    if with_name:
        fields[vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "Voice Fallback"))] = str
    fields[vol.Required(CONF_AGENTS, default=defaults.get(CONF_AGENTS, []))] = selector.EntitySelector(
        selector.EntitySelectorConfig(domain="conversation", multiple=True, reorder=True)
    )
    fields[vol.Required(CONF_TIMEOUT, default=defaults.get(CONF_TIMEOUT, DEFAULT_TIMEOUT))] = selector.NumberSelector(
        selector.NumberSelectorConfig(min=3, max=60, step=1, unit_of_measurement="s", mode=selector.NumberSelectorMode.BOX)
    )
    return vol.Schema(fields)


class VoiceFallbackConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a fallback agent: a name and the agents to try, in order."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if len(user_input[CONF_AGENTS]) < 2:
                errors[CONF_AGENTS] = "need_two"
            else:
                return self.async_create_entry(
                    title=user_input[CONF_NAME],
                    data={},
                    options={CONF_AGENTS: user_input[CONF_AGENTS], CONF_TIMEOUT: user_input[CONF_TIMEOUT]},
                )
        return self.async_show_form(step_id="user", data_schema=_schema(user_input or {}, True), errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return VoiceFallbackOptionsFlow()


class VoiceFallbackOptionsFlow(OptionsFlow):
    """Change the agent list or the timeout."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if len(user_input[CONF_AGENTS]) < 2:
                errors[CONF_AGENTS] = "need_two"
            else:
                return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init", data_schema=_schema(dict(self.config_entry.options), False), errors=errors
        )
