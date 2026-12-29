"""Raining or not, and whether rain is coming."""

from typing import Any, override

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
    """Add the sensors of each location."""
    for subentry in entry.subentries.values():
        async_add_entities(
            [
                RainingSensor(entry.runtime_data, subentry, "raining"),
                ApproachingSensor(entry.runtime_data, subentry, "approaching"),
            ],
            config_subentry_id=subentry.subentry_id,
        )


class RainingSensor(RainRadarEntity, BinarySensorEntity):
    """On while the radar shows rain at the location."""

    @property
    @override
    def is_on(self) -> bool | None:
        """Return if it is raining."""
        return self.reading.raining if self.reading else None


class ApproachingSensor(RainRadarEntity, BinarySensorEntity):
    """On when it is dry, but rain should arrive within an hour.

    Unknown when there is rain nearby and the radar doesn't show where it is going.
    """

    @property
    @override
    def is_on(self) -> bool | None:
        """Return if rain is approaching."""
        return self.reading.approaching if self.reading else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return where the forecast comes from."""
        return {"source": self.reading.forecast_from} if self.reading else None
