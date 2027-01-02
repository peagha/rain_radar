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

from .const import DOMAIN, RAINBOW_DAILY_REQUESTS, RAINBOW_MONTHLY_REQUESTS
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
    await coordinator.async_refresh_all()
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
        "forecast": _forecast(coordinator),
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


def _forecast(coordinator: RainRadarCoordinator) -> dict[str, Any]:
    if (rainbow := coordinator.rainbow) is None:
        return {"rainbow": "no key"}
    outlook = rainbow.outlook
    return {
        "rainbow": "; ".join(rainbow.problems) or "ok",
        "requests_today": rainbow.budget.today,
        "daily_limit": RAINBOW_DAILY_REQUESTS,
        "requests_this_month": rainbow.budget.this_month,
        "monthly_limit": RAINBOW_MONTHLY_REQUESTS,
        "newest_maps": _when(outlook.time(0)) if outlook else None,
    }


def _nowcast(coordinator: RainRadarCoordinator, key: str) -> dict[str, Any] | None:
    """Return what Rainbow expects at a location."""
    now = dt_util.utcnow()
    rainbow = coordinator.rainbow
    if rainbow is None or (nowcast := rainbow.nowcast(key, now)) is None:
        return None
    return {
        "made": _when(nowcast.made),
        "until": f"{dt_util.as_local(nowcast.minutes[-1][0]):%H:%M}",
        "strongest_mm_h": round(nowcast.strongest(now), 1),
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
        "covered_by_radar": coordinator.is_covered(key),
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
            "forecast_from": reading.forecast_from,
            "ignored_echoes": reading.ignored_pixels,
        },
        "rainbow": _nowcast(coordinator, key),
        "clouds": clouds
        and {"time": _when(clouds.time), "cover_percent": clouds.cover},
    }
