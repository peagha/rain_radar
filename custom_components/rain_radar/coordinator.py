"""Downloads the radar once and reads every location from it."""

import asyncio
from datetime import datetime
import logging
from typing import override

import aiohttp
from PIL import Image

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE, CONF_RADIUS
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import CONF_MIN_INTENSITY, DOMAIN, MAX_AGE, UPDATE_INTERVAL
from .radar import (
    MAP_ZOOM,
    RADAR_ZOOM,
    Reading,
    Spot,
    Tile,
    UnknownColorError,
    crop,
    decode,
    draw,
    intensity_at,
)

_LOGGER = logging.getLogger(__name__)

INDEX_URL = "https://api.rainviewer.com/public/weather-maps.json"
MAP_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
HEADERS = {
    "User-Agent": "HomeAssistant-RainRadar (+https://github.com/peagha/rain_radar)"
}
TIMEOUT = aiohttp.ClientTimeout(total=20)

type RainRadarConfigEntry = ConfigEntry[RainRadarCoordinator]


class RainRadarCoordinator(DataUpdateCoordinator[dict[str, Reading]]):
    """Holds the latest reading of each location, keyed by subentry id.

    A location is left out when the radar could not be read there, so its
    entities become unavailable instead of claiming that it is dry.
    """

    config_entry: RainRadarConfigEntry

    def __init__(self, hass: HomeAssistant, entry: RainRadarConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self._session = async_get_clientsession(hass)
        self.spots = {
            subentry.subentry_id: Spot(
                latitude=subentry.data[CONF_LATITUDE],
                longitude=subentry.data[CONF_LONGITUDE],
                radius_km=subentry.data[CONF_RADIUS] / 1000,
                min_intensity=subentry.data[CONF_MIN_INTENSITY],
            )
            for subentry in entry.subentries.values()
        }
        self._frame: str | None = None
        self._radar: dict[Tile, Image.Image] = {}
        self._map: dict[Tile, Image.Image] = {}

    @override
    async def _async_update_data(self) -> dict[str, Reading]:
        """Read every location from the newest radar frame."""
        try:
            async with self._session.get(
                INDEX_URL, headers=HEADERS, timeout=TIMEOUT
            ) as response:
                response.raise_for_status()
                index = await response.json(content_type=None)
            host = index["host"]
            newest = max(index["radar"]["past"], key=lambda frame: frame["time"])
            path = newest["path"]
            time = dt_util.utc_from_timestamp(newest["time"])
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(f"RainViewer did not answer: {err}") from err
        except (KeyError, TypeError, ValueError) as err:
            raise UpdateFailed(f"Unexpected answer from RainViewer: {err!r}") from err

        if path != self._frame:
            self._frame = path
            self._radar = {}
        await self._async_download(
            f"{host}{path}/256/{{z}}/{{x}}/{{y}}/2/0_0.png", RADAR_ZOOM, self._radar
        )
        await self._async_download(MAP_URL, MAP_ZOOM, self._map)

        readings = await self.hass.async_add_executor_job(self._read_all, time)
        # When the newest frame can't be read, the one before it is still fine for a bit
        readings = {**(self.data or {}), **readings}
        oldest = dt_util.utcnow() - MAX_AGE
        return {key: value for key, value in readings.items() if value.time >= oldest}

    async def _async_download(
        self, url: str, zoom: int, tiles: dict[Tile, Image.Image]
    ) -> None:
        """Download the tiles that are still missing. Failures are tried again later."""
        needed = set().union(*(spot.tiles(zoom) for spot in self.spots.values()))
        missing = needed - tiles.keys()

        async def fetch(tile: Tile) -> None:
            try:
                async with self._session.get(
                    url.format(z=zoom, x=tile[0], y=tile[1]),
                    headers=HEADERS,
                    timeout=TIMEOUT,
                ) as response:
                    response.raise_for_status()
                    data = await response.read()
                tiles[tile] = await self.hass.async_add_executor_job(decode, data)
            except (aiohttp.ClientError, TimeoutError, OSError) as err:
                _LOGGER.debug("Could not get tile %s: %s", tile, err)

        await asyncio.gather(*(fetch(tile) for tile in missing))

    def _read_all(self, time: datetime) -> dict[str, Reading]:
        """Read and draw each location that has all its radar tiles."""
        readings = {}
        label = f"{dt_util.as_local(time):%d/%m %H:%M}"
        for key, spot in self.spots.items():
            try:
                radar = crop(spot, RADAR_ZOOM, self._radar)
                intensity = intensity_at(spot, radar)
            except KeyError:
                continue
            except UnknownColorError as err:
                _LOGGER.warning("%s; the colour table may be out of date", err)
                continue
            try:
                base = crop(spot, MAP_ZOOM, self._map)
            except KeyError:
                base = None
            readings[key] = Reading(
                time=time,
                intensity=round(intensity, 1),
                raining=intensity >= spot.min_intensity,
                picture=draw(spot, radar, base, label),
            )
        return readings
