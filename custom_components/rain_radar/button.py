"""A button to check the radar and the satellite now."""

from typing import override

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RainRadarConfigEntry
from .entity import service_info


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RainRadarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one button, since a refresh is for all locations."""
    async_add_entities([RefreshButton(entry)])


class RefreshButton(ButtonEntity):
    """Refreshes all locations. Stays available, to try again after a failure."""

    _attr_has_entity_name = True
    _attr_translation_key = "refresh"

    def __init__(self, entry: RainRadarConfigEntry) -> None:
        """Initialize the button."""
        self._coordinator = entry.runtime_data
        self._attr_unique_id = f"{entry.entry_id}_refresh"
        self._attr_device_info = service_info(entry)

    @override
    async def async_press(self) -> None:
        """Check the radar and the satellite."""
        await self._coordinator.async_refresh_all()
