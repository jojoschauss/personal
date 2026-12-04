"""The fallback conversation agent.

Tries each configured conversation agent in order and returns the first answer
that is not an error. An agent counts as failed when it raises, returns an
error response (for example Google's "high demand" 503), or takes longer than
the timeout. The agent that answered is shown in the entity's attributes.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal

from homeassistant.components import conversation
from homeassistant.components.conversation import (
    ConversationEntity,
    ConversationInput,
    ConversationResult,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import intent
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import CONF_AGENTS, CONF_TIMEOUT, DEFAULT_TIMEOUT

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add the fallback agent entity."""
    async_add_entities([VoiceFallbackAgent(entry)])


class VoiceFallbackAgent(ConversationEntity):
    """Conversation agent that falls through a list of agents."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_should_poll = False

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = None
        self._attr_name = entry.title
        self._last: dict[str, Any] = {}

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        return MATCH_ALL

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"agents": self._agents(), **self._last}

    def _agents(self) -> list[str]:
        agents = self._entry.options.get(CONF_AGENTS, [])
        return [a for a in agents if a and a != self.entity_id]

    async def async_process(self, user_input: ConversationInput) -> ConversationResult:
        """Ask each agent in turn; return the first answer that is not an error."""
        timeout = float(self._entry.options.get(CONF_TIMEOUT, DEFAULT_TIMEOUT))
        tried: list[str] = []
        last_result: ConversationResult | None = None

        for index, agent_id in enumerate(self._agents()):
            if conversation.async_get_agent(self.hass, agent_id) is None:
                tried.append(f"{agent_id}: not found")
                continue
            try:
                async with asyncio.timeout(timeout):
                    result = await conversation.async_converse(
                        self.hass,
                        user_input.text,
                        # Only the first agent continues the conversation; a backup
                        # starts fresh so it does not inherit a half-written turn.
                        user_input.conversation_id if index == 0 else None,
                        user_input.context,
                        language=user_input.language,
                        agent_id=agent_id,
                        device_id=user_input.device_id,
                        satellite_id=user_input.satellite_id,
                        extra_system_prompt=user_input.extra_system_prompt,
                    )
            except TimeoutError:
                _LOGGER.warning("%s did not answer within %s s; trying the next agent", agent_id, timeout)
                tried.append(f"{agent_id}: timed out")
                continue
            except Exception as err:  # noqa: BLE001 - any failure means: try the next agent
                _LOGGER.warning("%s failed (%s); trying the next agent", agent_id, err)
                tried.append(f"{agent_id}: {err}")
                continue

            last_result = result
            if result.response.response_type != intent.IntentResponseType.ERROR:
                self._remember(agent_id, tried)
                return result

            speech = (result.response.speech or {}).get("plain", {}).get("speech", "")
            _LOGGER.warning("%s returned an error (%s); trying the next agent", agent_id, speech[:200])
            tried.append(f"{agent_id}: {speech[:120]}")

        self._remember(None, tried)
        if last_result is not None:
            return last_result
        response = intent.IntentResponse(language=user_input.language)
        response.async_set_error(
            intent.IntentResponseErrorCode.UNKNOWN,
            "Sorry, none of the voice assistants could answer right now.",
        )
        return ConversationResult(response=response, conversation_id=user_input.conversation_id)

    def _remember(self, agent_id: str | None, tried: list[str]) -> None:
        self._last = {
            "last_answered_by": agent_id or "none",
            "last_failures": tried[-5:],
            "last_run": dt_util.utcnow().isoformat(),
        }
        self.async_write_ha_state()
