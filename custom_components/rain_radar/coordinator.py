"""Downloads the radar and the clouds once, and reads every location from them."""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
import logging
from typing import Any, override

import aiohttp
from PIL import Image

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE, CONF_RADIUS
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CLOUDS_UPDATE_INTERVAL,
    CONF_MIN_INTENSITY,
    DOMAIN,
    FRAMES,
    MAX_AGE,
    MAX_DOWNLOADS,
    UPDATE_INTERVAL,
)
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
    look_around,
    rain_map,
)

_LOGGER = logging.getLogger(__name__)

INDEX_URL = "https://api.rainviewer.com/public/weather-maps.json"
MAP_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
CLOUDS_URL = "https://api.open-meteo.com/v1/forecast"
HEADERS = {
    "User-Agent": "HomeAssistant-RainRadar (+https://github.com/peagha/rain_radar)"
}
TIMEOUT = aiohttp.ClientTimeout(total=20)

type RainRadarConfigEntry = ConfigEntry[RainRadarCoordinator]


@dataclass
class Frame:
    """One moment of the radar, with the tiles downloaded so far."""

    time: datetime
    url: str
    tiles: dict[Tile, Image.Image] = field(default_factory=dict)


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
        self.clouds = CloudCoordinator(hass, entry, self.spots)
        self._frames: dict[str, Frame] = {}
        self._map: dict[Tile, Image.Image] = {}

    @override
    async def _async_update_data(self) -> dict[str, Reading]:
        """Read every location from the newest radar frames."""
        try:
            await self._async_update_frames()
        except UpdateFailed as err:
            if not self._frames:
                raise
            # The frames from before are still good until they are too old
            _LOGGER.debug("Using the radar frames from before: %s", err)

        await self._async_download(
            (frame.url, RADAR_ZOOM, frame.tiles) for frame in self._newest_first()
        )
        await self._async_download([(MAP_URL, MAP_ZOOM, self._map)])
        return await self.hass.async_add_executor_job(self._read_all, dt_util.utcnow())

    def _newest_first(self) -> list[Frame]:
        return sorted(self._frames.values(), key=lambda frame: frame.time, reverse=True)

    async def _async_update_frames(self) -> None:
        """Ask RainViewer which frames there are."""
        try:
            async with self._session.get(
                INDEX_URL, headers=HEADERS, timeout=TIMEOUT
            ) as response:
                response.raise_for_status()
                index = await response.json(content_type=None)
            newest = sorted(index["radar"]["past"], key=lambda frame: frame["time"])
            frames = {
                frame["path"]: Frame(
                    time=dt_util.utc_from_timestamp(frame["time"]),
                    url=f"{index['host']}{frame['path']}/256/{{z}}/{{x}}/{{y}}/2/0_0.png",
                )
                for frame in newest[-FRAMES:]
            }
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(f"RainViewer did not answer: {err}") from err
        except (KeyError, TypeError, ValueError) as err:
            raise UpdateFailed(f"Unexpected answer from RainViewer: {err!r}") from err
        if not frames:
            raise UpdateFailed("RainViewer has no radar frames right now")
        self._frames = {
            path: self._frames.get(path, frame) for path, frame in frames.items()
        }

    async def _async_download(
        self, sources: Iterable[tuple[str, int, dict[Tile, Image.Image]]]
    ) -> None:
        """Download the tiles that are still missing, up to the limit.

        Failures and what is over the limit are tried again at the next update.
        """
        missing = [
            (url.format(z=zoom, x=tile[0], y=tile[1]), tile, tiles)
            for url, zoom, tiles in sources
            for tile in sorted(
                set().union(*(spot.tiles(zoom) for spot in self.spots.values()))
                - tiles.keys()
            )
        ]

        async def fetch(url: str, tile: Tile, tiles: dict[Tile, Image.Image]) -> None:
            try:
                async with self._session.get(
                    url, headers=HEADERS, timeout=TIMEOUT
                ) as response:
                    response.raise_for_status()
                    data = await response.read()
                tiles[tile] = await self.hass.async_add_executor_job(decode, data)
            except (aiohttp.ClientError, TimeoutError, OSError) as err:
                _LOGGER.debug("Could not get %s: %s", url, err)

        await asyncio.gather(*(fetch(*item) for item in missing[:MAX_DOWNLOADS]))

    def _read_all(self, now: datetime) -> dict[str, Reading]:
        """Read and draw each location, from the frames that are complete there."""
        readings = {}
        for key, spot in self.spots.items():
            frames = []
            for frame in reversed(self._newest_first()):
                try:
                    frames.append((frame.time, crop(spot, RADAR_ZOOM, frame.tiles)))
                except KeyError:
                    continue
            if not frames or frames[-1][0] < now - MAX_AGE:
                continue
            time, radar = frames[-1]
            try:
                intensity = intensity_at(spot, radar)
            except UnknownColorError as err:
                _LOGGER.warning("%s; the colour table may be out of date", err)
                continue
            raining = intensity >= spot.min_intensity
            approaching, arrival, distance, direction = look_around(
                spot, [(when, rain_map(image)) for when, image in frames], now
            )
            try:
                base = crop(spot, MAP_ZOOM, self._map)
            except KeyError:
                base = None
            readings[key] = Reading(
                time=time,
                intensity=round(intensity, 1),
                raining=raining,
                approaching=False if raining else approaching,
                arrival=None if raining else arrival,
                distance_km=0 if raining else distance,
                direction=None if raining else direction,
                picture=draw(
                    spot, radar, base, f"{dt_util.as_local(time):%d/%m %H:%M}"
                ),
            )
        return readings


class CloudCoordinator(DataUpdateCoordinator[dict[str, float]]):
    """Holds the cloud cover of each location, in percent.

    This comes from a weather model. It is separate, so that the rain keeps
    working when it fails.
    """

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, spots: dict[str, Spot]
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} clouds",
            update_interval=CLOUDS_UPDATE_INTERVAL,
        )
        self._session = async_get_clientsession(hass)
        self._spots = spots

    @override
    async def _async_update_data(self) -> dict[str, float]:
        """Get all locations in one request."""
        if not self._spots:
            return {}
        # Rounded to about 1 km, the model is coarser than that
        places = self._spots.values()
        params = {
            "latitude": ",".join(f"{spot.latitude:.2f}" for spot in places),
            "longitude": ",".join(f"{spot.longitude:.2f}" for spot in places),
            "current": "cloud_cover",
        }
        try:
            async with self._session.get(
                CLOUDS_URL, params=params, headers=HEADERS, timeout=TIMEOUT
            ) as response:
                response.raise_for_status()
                answer: Any = await response.json()
            answers = answer if isinstance(answer, list) else [answer]
            return {
                key: float(place["current"]["cloud_cover"])
                for key, place in zip(self._spots, answers, strict=True)
            }
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(f"Open-Meteo did not answer: {err}") from err
        except (KeyError, TypeError, ValueError) as err:
            raise UpdateFailed(f"Unexpected answer from Open-Meteo: {err!r}") from err
