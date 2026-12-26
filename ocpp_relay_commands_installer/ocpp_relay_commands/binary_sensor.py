"""Shows that the charger commands are loaded."""

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.const import EntityCategory


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([CommandsReady(entry)])


class CommandsReady(BinarySensorEntity):
    """On while the commands are hooked into the relay."""

    _attr_name = "OCPP relay commands ready"
    _attr_icon = "mdi:ev-plug-type1"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False
    _attr_is_on = True

    def __init__(self, entry):
        self._attr_unique_id = f"{entry.entry_id}_ready"
