"""Setup: one entry for the integration, one subentry per location.

A location is a Home Assistant zone, or a point picked on the map.
"""

from typing import Any, override

import aiohttp
import probatio

from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import (
    CONF_LATITUDE,
    CONF_LOCATION,
    CONF_LONGITUDE,
    CONF_NAME,
    CONF_RADIUS,
    CONF_ZONE,
)
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    LocationSelector,
    LocationSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_MIN_INTENSITY,
    CONF_RAINBOW_KEY,
    DEFAULT_MIN_INTENSITY,
    DEFAULT_RADIUS_M,
    DOMAIN,
    SUBENTRY_LOCATION,
)
from .rainbow import InvalidKeyError, async_get_snapshot

MAX_RADIUS_M = 25000


MIN_INTENSITY_FIELD = {
    probatio.Required(
        CONF_MIN_INTENSITY, default=DEFAULT_MIN_INTENSITY
    ): NumberSelector(
        NumberSelectorConfig(
            min=0.1,
            max=10,
            step=0.1,
            mode=NumberSelectorMode.BOX,
            unit_of_measurement="mm/h",
        )
    )
}
# For zones. On the map, the radius is the circle itself.
RADIUS_FIELD = {
    probatio.Required(CONF_RADIUS, default=DEFAULT_RADIUS_M / 1000): NumberSelector(
        NumberSelectorConfig(
            min=0.5,
            max=MAX_RADIUS_M / 1000,
            step=0.5,
            mode=NumberSelectorMode.BOX,
            unit_of_measurement="km",
        )
    )
}


def _map_schema(hass: HomeAssistant) -> probatio.Schema:
    """Return the form for a point on the map, starting at home."""
    return probatio.Schema(
        {
            probatio.Required(CONF_NAME): str,
            probatio.Required(
                CONF_LOCATION,
                default={
                    CONF_LATITUDE: hass.config.latitude,
                    CONF_LONGITUDE: hass.config.longitude,
                    CONF_RADIUS: DEFAULT_RADIUS_M,
                },
            ): LocationSelector(LocationSelectorConfig(radius=True)),
            **MIN_INTENSITY_FIELD,
        }
    )


def _map_data(user_input: dict[str, Any]) -> dict[str, Any]:
    """Turn the map form into what is stored."""
    location = user_input[CONF_LOCATION]
    return {
        CONF_LATITUDE: location[CONF_LATITUDE],
        CONF_LONGITUDE: location[CONF_LONGITUDE],
        CONF_RADIUS: min(location.get(CONF_RADIUS, DEFAULT_RADIUS_M), MAX_RADIUS_M),
        CONF_MIN_INTENSITY: user_input[CONF_MIN_INTENSITY],
    }


def _zone_data(zone: State, user_input: dict[str, Any]) -> dict[str, Any]:
    """Turn a zone and the settings into what is stored."""
    return {
        CONF_ZONE: zone.entity_id,
        CONF_LATITUDE: zone.attributes[CONF_LATITUDE],
        CONF_LONGITUDE: zone.attributes[CONF_LONGITUDE],
        CONF_RADIUS: user_input[CONF_RADIUS] * 1000,
        CONF_MIN_INTENSITY: user_input[CONF_MIN_INTENSITY],
    }


class RainRadarConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the integration with the zones of Home Assistant."""

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask which zones to watch. All of them are selected to begin with."""
        if user_input is not None:
            zones = [self.hass.states.get(zone) for zone in user_input[CONF_ZONE]]
            return self.async_create_entry(
                title="Rain Radar",
                data={},
                subentries=[
                    {
                        "subentry_type": SUBENTRY_LOCATION,
                        "title": zone.name,
                        "data": _zone_data(zone, user_input),
                        "unique_id": None,
                    }
                    for zone in zones
                    if zone
                ],
            )
        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_ZONE, default=self.hass.states.async_entity_ids("zone")
                    ): EntitySelector(
                        EntitySelectorConfig(domain="zone", multiple=True)
                    ),
                    **RADIUS_FIELD,
                    **MIN_INTENSITY_FIELD,
                }
            ),
        )

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options."""
        return RainRadarOptionsFlow()

    @classmethod
    @callback
    @override
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return what can be added to the entry."""
        return {SUBENTRY_LOCATION: LocationFlow}


class RainRadarOptionsFlow(OptionsFlow):
    """Ask for the key of Rainbow Weather, which is optional."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Check the key and save it. Without one, the forecast is an estimate."""
        errors = {}
        if user_input is not None:
            if not (key := user_input.get(CONF_RAINBOW_KEY, "").strip()):
                return self.async_create_entry(data={})
            try:
                await async_get_snapshot(async_get_clientsession(self.hass), key)
            except InvalidKeyError:
                errors["base"] = "invalid_key"
            except aiohttp.ClientError, TimeoutError, KeyError, TypeError, ValueError:
                errors["base"] = "cannot_connect"
            else:
                return self.async_create_entry(data={CONF_RAINBOW_KEY: key})
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(
                    {
                        probatio.Optional(CONF_RAINBOW_KEY): TextSelector(
                            TextSelectorConfig(type=TextSelectorType.PASSWORD)
                        )
                    }
                ),
                user_input or self.config_entry.options,
            ),
            errors=errors,
        )


class LocationFlow(ConfigSubentryFlow):
    """Add or change a location."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Ask what kind of location to add."""
        if not self._new_zones():
            return await self.async_step_map()
        return self.async_show_menu(step_id="user", menu_options=["zone", "map"])

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change a location."""
        if CONF_ZONE in self._get_reconfigure_subentry().data:
            return await self.async_step_zone_settings()
        return await self.async_step_map()

    def _new_zones(self) -> list[str]:
        """Return the zones that are not watched yet."""
        watched = {
            subentry.data.get(CONF_ZONE)
            for subentry in self._get_entry().subentries.values()
        }
        return [
            zone
            for zone in self.hass.states.async_entity_ids("zone")
            if zone not in watched
        ]

    async def async_step_zone(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add a zone."""
        if user_input and (zone := self.hass.states.get(user_input[CONF_ZONE])):
            return self.async_create_entry(
                title=zone.name, data=_zone_data(zone, user_input)
            )
        return self.async_show_form(
            step_id="zone",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_ZONE): EntitySelector(
                        EntitySelectorConfig(include_entities=self._new_zones())
                    ),
                    **RADIUS_FIELD,
                    **MIN_INTENSITY_FIELD,
                }
            ),
        )

    async def async_step_zone_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change the settings of a zone. Its place is changed in the zone itself."""
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            return self.async_update_and_abort(
                self._get_entry(),
                subentry,
                data={
                    **subentry.data,
                    CONF_RADIUS: user_input[CONF_RADIUS] * 1000,
                    CONF_MIN_INTENSITY: user_input[CONF_MIN_INTENSITY],
                },
            )
        return self.async_show_form(
            step_id="zone_settings",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema({**RADIUS_FIELD, **MIN_INTENSITY_FIELD}),
                {**subentry.data, CONF_RADIUS: subentry.data[CONF_RADIUS] / 1000},
            ),
        )

    async def async_step_map(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add or change a point on the map."""
        is_new = self.source == SOURCE_USER
        if user_input is not None:
            title, data = user_input[CONF_NAME], _map_data(user_input)
            if is_new:
                return self.async_create_entry(title=title, data=data)
            return self.async_update_and_abort(
                self._get_entry(),
                self._get_reconfigure_subentry(),
                title=title,
                data=data,
            )

        current = {}
        if not is_new:
            subentry = self._get_reconfigure_subentry()
            location = dict(subentry.data)
            current = {
                CONF_NAME: subentry.title,
                CONF_MIN_INTENSITY: location.pop(CONF_MIN_INTENSITY),
                CONF_LOCATION: location,
            }
        return self.async_show_form(
            step_id="map",
            data_schema=self.add_suggested_values_to_schema(
                _map_schema(self.hass), current
            ),
        )
