"""Rain Radar: is it raining there right now, according to the radar?"""

from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE, CONF_ZONE, Platform
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.typing import ConfigType

from .actions import async_setup_actions
from .const import DOMAIN
from .coordinator import RainRadarConfigEntry, RainRadarCoordinator

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.IMAGE,
    Platform.SENSOR,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the actions."""
    async_setup_actions(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: RainRadarConfigEntry) -> bool:
    """Set up Rain Radar."""
    _follow_zones(hass, entry)
    coordinator = RainRadarCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    await coordinator.clouds.async_refresh()  # a failure here must not stop the rain
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))

    @callback
    def zone_changed(event: Event[EventStateChangedData]) -> None:
        _follow_zones(hass, entry)

    zones = [
        subentry.data[CONF_ZONE]
        for subentry in entry.subentries.values()
        if CONF_ZONE in subentry.data
    ]
    entry.async_on_unload(async_track_state_change_event(hass, zones, zone_changed))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RainRadarConfigEntry) -> bool:
    """Unload Rain Radar."""
    await entry.runtime_data.async_save()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


@callback
def _follow_zones(hass: HomeAssistant, entry: RainRadarConfigEntry) -> None:
    """Move the locations whose zone was moved.

    When a zone is deleted, its location stays where it last was.
    """
    for subentry in list(entry.subentries.values()):
        if not (zone := hass.states.get(subentry.data.get(CONF_ZONE, ""))):
            continue
        place = {key: zone.attributes[key] for key in (CONF_LATITUDE, CONF_LONGITUDE)}
        # Changes nothing, and so doesn't reload, when the place is the same
        hass.config_entries.async_update_subentry(
            entry, subentry, data={**subentry.data, **place}
        )


async def _async_reload(hass: HomeAssistant, entry: RainRadarConfigEntry) -> None:
    """Reload after a location was added, changed or removed."""
    await hass.config_entries.async_reload(entry.entry_id)
