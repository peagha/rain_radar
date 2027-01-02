"""Numbers about the rain and the clouds."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfLength,
    UnitOfVolumetricFlux,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CLOUDS_ATTRIBUTION,
    RAINBOW_DAILY_REQUESTS,
    RAINBOW_MONTHLY_REQUESTS,
)
from .coordinator import CloudCoordinator, RainRadarConfigEntry, RainRadarCoordinator
from .entity import RainRadarEntity, device_info, service_info
from .radar import Reading
from .rainbow import Budget


@dataclass(frozen=True, kw_only=True)
class RainRadarSensorDescription(SensorEntityDescription):
    """Describes a sensor and where its value comes from."""

    value: Callable[[Reading], float | datetime | None]
    attributes: Callable[[Reading], dict[str, Any]] | None = None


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
        key="arrival",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda reading: reading.arrival,
    ),
    RainRadarSensorDescription(
        key="nearest_rain",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value=lambda reading: reading.distance_km,
        attributes=lambda reading: {"direction": reading.direction},
    ),
    RainRadarSensorDescription(
        key="radar_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda reading: reading.time,
    ),
)


@dataclass(frozen=True, kw_only=True)
class QuotaSensorDescription(SensorEntityDescription):
    """Describes a sensor about the requests to Rainbow."""

    used: Callable[[Budget], int]
    limit: int


QUOTA_SENSORS = (
    QuotaSensorDescription(
        key="rainbow_today",
        used=lambda budget: budget.today,
        limit=RAINBOW_DAILY_REQUESTS,
    ),
    QuotaSensorDescription(
        key="rainbow_month",
        used=lambda budget: budget.this_month,
        limit=RAINBOW_MONTHLY_REQUESTS,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RainRadarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors of each location, and those about Rainbow when it is used."""
    if entry.runtime_data.rainbow:
        async_add_entities(
            QuotaSensor(entry, description) for description in QUOTA_SENSORS
        )
    for subentry in entry.subentries.values():
        async_add_entities(
            [
                RainRadarSensor(entry.runtime_data, subentry, description)
                for description in SENSORS
            ]
            + [CloudSensor(entry.runtime_data.clouds, subentry)],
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

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the attributes."""
        if self.reading and self.entity_description.attributes:
            return self.entity_description.attributes(self.reading)
        return None


class QuotaSensor(CoordinatorEntity[RainRadarCoordinator], SensorEntity):
    """How much of the limit for Rainbow was used."""

    entity_description: QuotaSensorDescription
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    def __init__(
        self, entry: RainRadarConfigEntry, description: QuotaSensorDescription
    ) -> None:
        """Initialize the sensor."""
        super().__init__(entry.runtime_data)
        self.entity_description = description
        self._attr_translation_key = description.key
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = service_info(entry)

    @property
    @override
    def available(self) -> bool:
        """The count is known, also when the radar fails."""
        return True

    @property
    def _used(self) -> int:
        return self.entity_description.used(self.coordinator.rainbow.budget)

    @property
    @override
    def native_value(self) -> float:
        """Return the used part of the limit."""
        return round(100 * self._used / self.entity_description.limit, 1)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the numbers behind it."""
        limit = self.entity_description.limit
        return {
            "requests": self._used,
            "limit": limit,
            "remaining": max(limit - self._used, 0),
        }


class CloudSensor(CoordinatorEntity[CloudCoordinator], SensorEntity):
    """How much of the sky is covered, seen from the satellite."""

    _attr_attribution = CLOUDS_ATTRIBUTION
    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0
    _attr_translation_key = "clouds"

    def __init__(self, coordinator, subentry) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._spot_id = subentry.subentry_id
        self._attr_unique_id = f"{subentry.subentry_id}_clouds"
        self._attr_device_info = device_info(subentry)

    @property
    @override
    def available(self) -> bool:
        """Not available where the satellite can't see."""
        return super().available and self._spot_id in self.coordinator.data

    @property
    @override
    def native_value(self) -> int | None:
        """Return the cloud cover."""
        clouds = self.coordinator.data.get(self._spot_id)
        return clouds.cover if clouds else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return when the satellite took the image."""
        clouds = self.coordinator.data.get(self._spot_id)
        return {"image_time": clouds.time} if clouds else None
