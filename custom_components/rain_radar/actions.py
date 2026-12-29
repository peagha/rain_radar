"""The refresh action: get new data now, and tell what came back."""

from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import RainRadarCoordinator

ACTION_REFRESH = "refresh"


@callback
def async_setup_actions(hass: HomeAssistant) -> None:
    """Register the actions."""
    hass.services.async_register(
        DOMAIN,
        ACTION_REFRESH,
        _async_refresh,
        supports_response=SupportsResponse.OPTIONAL,
    )


async def _async_refresh(call: ServiceCall) -> ServiceResponse:
    """Check the radar and the satellite now."""
    entries = call.hass.config_entries.async_entries(DOMAIN)
    if not entries or entries[0].state is not ConfigEntryState.LOADED:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="not_loaded"
        )
    coordinator: RainRadarCoordinator = entries[0].runtime_data
    await coordinator.async_refresh()
    await coordinator.clouds.async_refresh()
    if not call.return_response:
        return None

    titles = {key: subentry.title for key, subentry in entries[0].subentries.items()}
    return {
        "radar": {
            **_result(coordinator),
            "frames": [_when(time) for time in coordinator.frame_times],
            "requests": coordinator.requests,
            "problems": coordinator.problems,
        },
        "satellite": {
            **_result(coordinator.clouds),
            "problems": coordinator.clouds.problems,
        },
        # A list, because two locations can have the same name
        "locations": [
            {"name": title, **_location(coordinator, key)}
            for key, title in titles.items()
        ],
    }


def _result(coordinator: DataUpdateCoordinator) -> dict[str, Any]:
    error = coordinator.last_exception
    return {
        "ok": coordinator.last_update_success,
        "error": None if coordinator.last_update_success else str(error),
    }


def _when(time: datetime | None) -> str | None:
    """Return a local time, with how long ago that was."""
    if time is None:
        return None
    minutes = round((dt_util.utcnow() - time).total_seconds() / 60)
    return f"{dt_util.as_local(time):%H:%M} ({minutes} min ago)"


def _location(coordinator: RainRadarCoordinator, key: str) -> dict[str, Any]:
    """Return what is known about a location. Its place is left out on purpose."""
    reading = coordinator.data.get(key) if coordinator.data else None
    clouds = coordinator.clouds.data.get(key) if coordinator.clouds.data else None
    return {
        "radar": reading
        and {
            "time": _when(reading.time),
            "raining": reading.raining,
            "intensity_mm_h": reading.intensity,
            "approaching": reading.approaching,
            "expected_at": (
                f"{dt_util.as_local(reading.arrival):%H:%M}"
                if reading.arrival
                else None
            ),
            "nearest_rain_km": reading.distance_km,
            "nearest_rain_direction": reading.direction,
            "rain_speed_km_h": reading.speed_kmh,
        },
        "clouds": clouds
        and {"time": _when(clouds.time), "cover_percent": clouds.cover},
    }
