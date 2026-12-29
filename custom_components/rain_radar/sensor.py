"""How strong the rain is, and how old the radar frame is."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfVolumetricFlux
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RainRadarConfigEntry
from .entity import RainRadarEntity
from .radar import Reading


@dataclass(frozen=True, kw_only=True)
class RainRadarSensorDescription(SensorEntityDescription):
    """Describes a sensor and where its value comes from."""

    value: Callable[[Reading], float | datetime]


SENSORS = (
    RainRadarSensorDescription(
        key="intensity",
        device_class=SensorDeviceClass.PRECIPITATION_INTENSITY,
        native_unit_of_measurement=UnitOfVolumetricFlux.MILLIMETERS_PER_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value=lambda reading: reading.intensity,
    ),
    RainRadarSensorDescription(
        key="radar_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda reading: reading.time,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RainRadarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors of each location."""
    for subentry in entry.subentries.values():
        async_add_entities(
            [
                RainRadarSensor(entry.runtime_data, subentry, description)
                for description in SENSORS
            ],
            config_subentry_id=subentry.subentry_id,
        )


class RainRadarSensor(RainRadarEntity, SensorEntity):
    """A value read from the radar."""

    entity_description: RainRadarSensorDescription

    def __init__(self, coordinator, subentry, description) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, subentry, description.key)
        self.entity_description = description

    @property
    @override
    def native_value(self) -> float | datetime | None:
        """Return the value."""
        return self.entity_description.value(self.reading) if self.reading else None
