"""Raining or not."""

from typing import override

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RainRadarConfigEntry
from .entity import RainRadarEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RainRadarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add one sensor per location."""
    for subentry in entry.subentries.values():
        async_add_entities(
            [RainingSensor(entry.runtime_data, subentry, "raining")],
            config_subentry_id=subentry.subentry_id,
        )


class RainingSensor(RainRadarEntity, BinarySensorEntity):
    """On while the radar shows rain at the location."""

    @property
    @override
    def is_on(self) -> bool | None:
        """Return if it is raining."""
        return self.reading.raining if self.reading else None
