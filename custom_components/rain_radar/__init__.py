"""Rain Radar: is it raining there right now, according to the radar?"""

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import RainRadarConfigEntry, RainRadarCoordinator

PLATFORMS = [Platform.BINARY_SENSOR, Platform.IMAGE, Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: RainRadarConfigEntry) -> bool:
    """Set up Rain Radar."""
    coordinator = RainRadarCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    await coordinator.clouds.async_refresh()  # a failure here must not stop the rain
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RainRadarConfigEntry) -> bool:
    """Unload Rain Radar."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_reload(hass: HomeAssistant, entry: RainRadarConfigEntry) -> None:
    """Reload after a location was added, changed or removed."""
    await hass.config_entries.async_reload(entry.entry_id)
