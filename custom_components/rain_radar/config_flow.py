"""Setup: one entry for the integration, one subentry per location."""

from typing import Any, override

import probatio

from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import (
    CONF_LATITUDE,
    CONF_LOCATION,
    CONF_LONGITUDE,
    CONF_NAME,
    CONF_RADIUS,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    LocationSelector,
    LocationSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)

from .const import (
    CONF_MIN_INTENSITY,
    DEFAULT_MIN_INTENSITY,
    DEFAULT_RADIUS_M,
    DOMAIN,
    SUBENTRY_LOCATION,
)

MAX_RADIUS_M = 25000


def _schema(hass: HomeAssistant) -> probatio.Schema:
    """Return the form for a location, starting at home."""
    return probatio.Schema(
        {
            probatio.Required(CONF_NAME, default=hass.config.location_name): str,
            probatio.Required(
                CONF_LOCATION,
                default={
                    CONF_LATITUDE: hass.config.latitude,
                    CONF_LONGITUDE: hass.config.longitude,
                    CONF_RADIUS: DEFAULT_RADIUS_M,
                },
            ): LocationSelector(LocationSelectorConfig(radius=True)),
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
            ),
        }
    )


def _data(user_input: dict[str, Any]) -> dict[str, float]:
    """Turn the form into what is stored."""
    location = user_input[CONF_LOCATION]
    return {
        CONF_LATITUDE: location[CONF_LATITUDE],
        CONF_LONGITUDE: location[CONF_LONGITUDE],
        CONF_RADIUS: min(location.get(CONF_RADIUS, DEFAULT_RADIUS_M), MAX_RADIUS_M),
        CONF_MIN_INTENSITY: user_input[CONF_MIN_INTENSITY],
    }


class RainRadarConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the integration with its first location."""

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the first location."""
        if user_input is not None:
            return self.async_create_entry(
                title="Rain Radar",
                data={},
                subentries=[
                    {
                        "subentry_type": SUBENTRY_LOCATION,
                        "title": user_input[CONF_NAME],
                        "data": _data(user_input),
                        "unique_id": None,
                    }
                ],
            )
        return self.async_show_form(step_id="user", data_schema=_schema(self.hass))

    @classmethod
    @callback
    @override
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return what can be added to the entry."""
        return {SUBENTRY_LOCATION: LocationFlow}


class LocationFlow(ConfigSubentryFlow):
    """Add or change a location."""

    async def async_step_location(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Ask for a location."""
        is_new = self.source == SOURCE_USER
        if user_input is not None:
            title, data = user_input[CONF_NAME], _data(user_input)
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
            step_id="location",
            data_schema=self.add_suggested_values_to_schema(
                _schema(self.hass), current
            ),
        )

    async_step_user = async_step_location
    async_step_reconfigure = async_step_location
