"""What all Rain Radar entities share."""

from typing import override

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import ATTRIBUTION, DOMAIN
from .coordinator import RainRadarCoordinator
from .radar import Reading


def service_info(entry: ConfigEntry) -> DeviceInfo:
    """The device for what is about all locations."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="Rain Radar",
        entry_type=DeviceEntryType.SERVICE,
    )


def device_info(subentry: ConfigSubentry) -> DeviceInfo:
    """Each location is one device."""
    return DeviceInfo(
        identifiers={(DOMAIN, subentry.subentry_id)},
        name=subentry.title,
        entry_type=DeviceEntryType.SERVICE,
    )


class RainRadarEntity(CoordinatorEntity[RainRadarCoordinator]):
    """An entity of one location."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True

    def __init__(
        self, coordinator: RainRadarCoordinator, subentry: ConfigSubentry, key: str
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._spot_id = subentry.subentry_id
        self._attr_translation_key = key
        self._attr_unique_id = f"{subentry.subentry_id}_{key}"
        self._attr_device_info = device_info(subentry)

    @property
    def reading(self) -> Reading | None:
        """The latest reading, or None when the radar could not be read."""
        return self.coordinator.data.get(self._spot_id)

    @property
    @override
    def available(self) -> bool:
        """Unavailable means "not known", which is not the same as dry."""
        return super().available and self.reading is not None
