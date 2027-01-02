"""The radar picture around each location, still and moving."""

from datetime import datetime
from typing import override

from homeassistant.components.image import ImageEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RainRadarConfigEntry
from .entity import RainRadarEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RainRadarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the pictures of each location."""
    for subentry in entry.subentries.values():
        async_add_entities(
            [
                RadarImage(hass, entry.runtime_data, subentry, "radar"),
                ForecastImage(hass, entry.runtime_data, subentry, "forecast"),
            ],
            config_subentry_id=subentry.subentry_id,
        )


class RadarImage(RainRadarEntity, ImageEntity):
    """The latest radar picture."""

    _attr_content_type = "image/png"

    def __init__(self, hass, coordinator, subentry, key) -> None:
        """Initialize the image."""
        RainRadarEntity.__init__(self, coordinator, subentry, key)
        ImageEntity.__init__(self, hass)

    @property
    @override
    def image_last_updated(self) -> datetime | None:
        """Return the time of the radar frame."""
        return self.reading.time if self.reading else None

    @override
    async def async_image(self) -> bytes | None:
        """Return the picture."""
        return self.reading.picture if self.reading else None


class ForecastImage(RadarImage):
    """An animation of the last half hour, and the next hour when there is a forecast."""

    _attr_content_type = "image/gif"

    @override
    async def async_image(self) -> bytes | None:
        """Return the animation."""
        return self.reading.animation if self.reading else None
