"""Downloads the radar and the clouds once, and reads every location from them."""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import logging
import math
import re
from typing import override

import aiohttp
from PIL import Image
from yarl import URL

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE, CONF_RADIUS
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .clouds import (
    CLOUDS_ABOUT,
    CLOUDS_ABOUT_URL,
    CLOUDS_IMAGE,
    CLOUDS_URL,
    Clouds,
    cloud_cover,
)
from .const import (
    CLOUDS_MAX_AGE,
    CLOUDS_UPDATE_INTERVAL,
    CONF_MIN_INTENSITY,
    DOMAIN,
    FRAMES,
    MAX_AGE,
    MAX_DOWNLOADS,
    UPDATE_INTERVAL,
)
from .radar import (
    FORECAST_MINUTES,
    FORECAST_STEP,
    MAP_ZOOM,
    PICTURE,
    RADAR_ZOOM,
    VIEW,
    WIDE_VIEW,
    Reading,
    Spot,
    Tile,
    UnknownColorError,
    animate,
    crop,
    decode,
    describe_movement,
    draw,
    intensity_at,
    look_around,
    movement,
    rain_map,
)

_LOGGER = logging.getLogger(__name__)

INDEX_URL = "https://api.rainviewer.com/public/weather-maps.json"
MAP_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
HEADERS = {
    "User-Agent": "HomeAssistant-RainRadar (+https://github.com/peagha/rain_radar)"
}
TIMEOUT = aiohttp.ClientTimeout(total=20)

type RainRadarConfigEntry = ConfigEntry[RainRadarCoordinator]


def clock(time: datetime) -> str:
    """Return the local time of day."""
    return f"{dt_util.as_local(time):%H:%M}"


def describe(url: str, err: Exception) -> str:
    """Tell what went wrong, without the address: that shows where a location is."""
    return f"{URL(url).host}: {getattr(err, 'status', None) or type(err).__name__}"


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
        self._seen: tuple[object, ...] | None = None
        # About the last update, for the refresh action
        self.requests = 0
        self.problems: list[str] = []

    @override
    async def _async_update_data(self) -> dict[str, Reading]:
        """Read every location from the newest radar frames."""
        self.requests, self.problems = 1, []
        try:
            await self._async_update_frames()
        except UpdateFailed as err:
            if not self._frames:
                raise
            # The frames from before are still good until they are too old
            self.problems.append(str(err))
            _LOGGER.debug("Using the radar frames from before: %s", err)

        frames = self._newest_first()
        await self._async_download(
            [(frame.url, RADAR_ZOOM, frame.tiles, VIEW) for frame in frames]
            # Only for the forecast animation, so after everything else
            + [(frames[0].url, RADAR_ZOOM, frames[0].tiles, WIDE_VIEW)]
        )
        await self._async_download([(MAP_URL, MAP_ZOOM, self._map, PICTURE)])
        now = dt_util.utcnow()
        # Drawing takes a while, so only when there is something new
        seen = (
            len(self._map),
            *((frame.time, len(frame.tiles)) for frame in self._newest_first()),
        )
        if seen == self._seen and self.data is not None:
            return {
                key: replace(
                    reading, arrival=reading.arrival and max(reading.arrival, now)
                )
                for key, reading in self.data.items()
                if reading.time >= now - MAX_AGE
            }
        readings = await self.hass.async_add_executor_job(self._read_all, now)
        self._seen = seen
        return readings

    async def async_refresh_all(self) -> None:
        """Check the radar and the satellite now."""
        await self.async_refresh()
        await self.clouds.async_refresh()

    @property
    def frame_times(self) -> list[datetime]:
        """Return when the radar frames were made, newest first."""
        return [frame.time for frame in self._newest_first()]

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
        self, sources: Iterable[tuple[str, int, dict[Tile, Image.Image], int]]
    ) -> None:
        """Download the tiles that are still missing, up to the limit.

        Failures and what is over the limit are tried again at the next update.
        """
        missing = {
            url.format(z=zoom, x=tile[0], y=tile[1]): (tile, tiles)
            for url, zoom, tiles, across in sources
            for tile in sorted(
                set().union(*(spot.tiles(zoom, across) for spot in self.spots.values()))
                - tiles.keys()
            )
        }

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
                self.problems.append(describe(url, err))

        now = list(missing.items())[:MAX_DOWNLOADS]
        self.requests += len(now)
        if waiting := len(missing) - len(now):
            self.problems.append(f"{waiting} images wait for the next update")
        await asyncio.gather(*(fetch(url, *where) for url, where in now))

    def _read_all(self, now: datetime) -> dict[str, Reading]:
        """Read and draw each location, from the frames that are complete there."""
        readings = {}
        for key, spot in self.spots.items():
            frames = []
            for frame in reversed(self._newest_first()):
                try:
                    frames.append(
                        (frame.time, crop(spot, RADAR_ZOOM, frame.tiles, VIEW))
                    )
                except KeyError:
                    continue
                wide = crop(spot, RADAR_ZOOM, frame.tiles, WIDE_VIEW, allow_gaps=True)
            if not frames or frames[-1][0] < now - MAX_AGE:
                continue
            time, radar = frames[-1]
            try:
                intensity = intensity_at(spot, radar)
            except UnknownColorError as err:
                _LOGGER.warning("%s; the colour table may be out of date", err)
                continue
            raining = intensity >= spot.min_intensity
            maps = [(when, rain_map(image)) for when, image in frames]
            speed = movement(maps, spot.km_per_pixel)
            forecast = f"forecast, {describe_movement(speed, spot.km_per_pixel)}"
            approaching, arrival, distance, direction = look_around(
                spot, *maps[-1], speed, now
            )
            try:
                base = crop(spot, MAP_ZOOM, self._map, PICTURE)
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
                speed_kmh=(
                    None
                    if speed is None
                    else round(math.hypot(*speed) * spot.km_per_pixel * 60)
                ),
                picture=draw(
                    spot, radar, base, f"{dt_util.as_local(time):%d/%m %H:%M}"
                ),
                animation=animate(
                    spot,
                    [(f"{clock(when)} radar", image) for when, image in frames],
                    wide,
                    speed,
                    base,
                    [
                        (ahead, f"{clock(time + timedelta(minutes=ahead))} {forecast}")
                        for ahead in range(
                            FORECAST_STEP, FORECAST_MINUTES + 1, FORECAST_STEP
                        )
                    ],
                ),
            )
        return readings


class CloudCoordinator(DataUpdateCoordinator[dict[str, Clouds]]):
    """Holds what the Meteosat satellite sees at each location.

    It is separate from the radar, so that the rain keeps working when it fails.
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
        self._limit = asyncio.Semaphore(3)
        self.problems: list[str] = []

    async def _async_get(self, url: str, params: dict[str, str]) -> bytes:
        async with self._session.get(
            url, params=params, headers=HEADERS, timeout=TIMEOUT
        ) as response:
            response.raise_for_status()
            return await response.read()

    @override
    async def _async_update_data(self) -> dict[str, Clouds]:
        """Read the newest satellite image, unless it was read before."""
        self.problems = []
        if not self._spots:
            return {}
        try:
            about = await self._async_get(CLOUDS_ABOUT_URL, CLOUDS_ABOUT)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(f"EUMETSAT did not answer: {err}") from err
        found = re.search(rb'<Dimension name="time" default="([^"]+)"', about)
        time = dt_util.parse_datetime(found[1].decode()) if found else None
        if time is None:
            raise UpdateFailed("EUMETSAT did not say how old its image is")
        if time < dt_util.utcnow() - CLOUDS_MAX_AGE:
            raise UpdateFailed(f"The newest satellite image is from {time}")

        known = {
            key: clouds
            for key, clouds in (self.data or {}).items()
            if clouds.time == time
        }

        async def read(key: str, spot: Spot) -> None:
            params = {
                **CLOUDS_IMAGE,
                "bbox": ",".join(f"{edge:.2f}" for edge in spot.sky()),
                "time": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            try:
                async with self._limit:
                    data = await self._async_get(CLOUDS_URL, params)
                cover = await self.hass.async_add_executor_job(cloud_cover, data)
            except (aiohttp.ClientError, TimeoutError, OSError) as err:
                _LOGGER.debug("Could not get the clouds of %s: %s", key, err)
                self.problems.append(describe(CLOUDS_URL, err))
                return
            if cover is None:
                self.problems.append("The satellite can't see one of the locations")
            else:
                known[key] = Clouds(time, cover)

        await asyncio.gather(
            *(read(key, spot) for key, spot in self._spots.items() if key not in known)
        )
        return known
