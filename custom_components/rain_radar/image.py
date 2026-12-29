"""The radar picture around each location."""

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
    """Add one picture per location."""
    for subentry in entry.subentries.values():
        async_add_entities(
            [RadarImage(hass, entry.runtime_data, subentry)],
            config_subentry_id=subentry.subentry_id,
        )


class RadarImage(RainRadarEntity, ImageEntity):
    """The latest radar picture."""

    _attr_content_type = "image/png"

    def __init__(self, hass, coordinator, subentry) -> None:
        """Initialize the image."""
        RainRadarEntity.__init__(self, coordinator, subentry, "radar")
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
