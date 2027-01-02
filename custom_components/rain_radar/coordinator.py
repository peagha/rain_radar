"""Downloads the radar and the clouds once, and reads every location from them."""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
import logging
import math
import re
from typing import override
import zlib

import aiohttp
import numpy as np
from PIL import Image
from yarl import URL

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE, CONF_RADIUS
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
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
    CONF_RAINBOW_KEY,
    DOMAIN,
    FRAMES,
    MAX_AGE,
    MAX_DOWNLOADS,
    RAINBOW_NEAR_KM,
    RAINBOW_SOON,
    UPDATE_INTERVAL,
)
from .echoes import Echoes
from .radar import (
    ESTIMATE,
    FORECAST_MINUTES,
    FORECAST_STEP,
    MAP_ZOOM,
    PICTURE,
    RADAR_ZOOM,
    RAINBOW,
    TILE,
    VIEW,
    WIDE_VIEW,
    Reading,
    Scene,
    Spot,
    Tile,
    UnknownColorError,
    animate,
    crop,
    decode,
    describe_movement,
    draw,
    fixed_echoes,
    intensity_at,
    look_around,
    movement,
    rain_map,
    sees_the_same,
    with_neighbours,
    without,
)
from .rainbow import Outlook, Rainbow

_LOGGER = logging.getLogger(__name__)

INDEX_URL = "https://api.rainviewer.com/public/weather-maps.json"
MAP_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
HEADERS = {
    "User-Agent": "HomeAssistant-RainRadar (+https://github.com/peagha/rain_radar)"
}
TIMEOUT = aiohttp.ClientTimeout(total=20)
MIN_STEPS = 2  # with fewer, the maps say too little about the next hour
HOUR = timedelta(hours=1)
SAVE_DELAY = 600  # seconds, for what was learned about the echoes

type RainRadarConfigEntry = ConfigEntry[RainRadarCoordinator]


def clock(time: datetime) -> str:
    """Return the local time of day."""
    return f"{dt_util.as_local(time):%H:%M}"


def describe(url: str, err: Exception) -> str:
    """Tell what went wrong, without the address: that shows where a location is."""
    return f"{URL(url).host}: {getattr(err, 'status', None) or type(err).__name__}"


def forecast_label(when: datetime, newest: datetime, how: str) -> str:
    """Return the text over a forecast picture."""
    minutes = round((when - newest).total_seconds() / 60)
    return f"{clock(when)} forecast, +{minutes} min ({how})"


@dataclass
class Frame:
    """One moment of the radar, with the tiles downloaded so far."""

    time: datetime
    url: str
    tiles: dict[Tile, Image.Image] = field(default_factory=dict)


@dataclass(frozen=True)
class Look:
    """What the radar shows around one location, before it is drawn."""

    frames: list[tuple[Frame, Image.Image]]  # oldest first, without false echoes
    intensity: float
    raining: bool
    approaching: bool | None  # the estimate
    arrival: datetime | None
    distance_km: float | None
    direction: str | None
    speed: tuple[float, float] | None
    rain: np.ndarray  # of the newest frame
    ignored: np.ndarray
    ignored_pixels: int

    @property
    def time(self) -> datetime:
        """Return when the newest frame was made."""
        return self.frames[-1][0].time

    def has_rain_within(self, kilometers: float) -> bool:
        """Tell if there is rain this close."""
        return self.raining or (
            self.distance_km is not None and self.distance_km <= kilometers
        )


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
        self._coverage: dict[Tile, Image.Image] = {}
        self._coverage_url: str | None = None
        self._coverage_day: date | None = None
        self._seen: tuple[object, ...] | None = None
        self._foreseen: tuple[int, int] | None = None
        self._looks: dict[str, Look] = {}
        self._echoes: dict[str, Echoes] = {}
        self._echo_store: Store[dict[str, dict]] = Store(hass, 1, f"{DOMAIN}.echoes")
        key = entry.options.get(CONF_RAINBOW_KEY)
        self.rainbow = Rainbow(hass, key) if key else None
        self._key_refused = False
        # About the last update, for the refresh action
        self.requests = 0
        self.problems: list[str] = []
        self._notes: list[str] = []  # from the last time that something was new

    @override
    async def _async_setup(self) -> None:
        """Load what was learned about the echoes before the restart."""
        stored = await self._echo_store.async_load() or {}
        for key, spot in self.spots.items():
            try:
                self._echoes[key] = Echoes.from_dict(stored[self._place(spot)])
            except (KeyError, TypeError, ValueError, zlib.error):
                self._echoes[key] = Echoes()

    @staticmethod
    def _place(spot: Spot) -> str:
        """Name the part of the radar around a location, which changes when it moves."""
        left, top, _ = spot.view(RADAR_ZOOM, VIEW)
        return f"{left},{top}"

    def _stored_echoes(self) -> dict[str, dict]:
        return {
            self._place(spot): self._echoes[key].as_dict()
            for key, spot in self.spots.items()
        }

    async def async_save(self) -> None:
        """Save what was learned, before a reload."""
        await self._echo_store.async_save(self._stored_echoes())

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
            # Only for the estimate in the animation, so after everything else
            + [
                (frame.url, RADAR_ZOOM, frame.tiles, WIDE_VIEW)
                for frame in frames[:1]
                if not self.rainbow
            ]
        )
        await self._async_download([(MAP_URL, MAP_ZOOM, self._map, PICTURE)])
        if self._coverage_day != (today := dt_util.now().date()):
            self._coverage, self._coverage_day = {}, today
        if self._coverage_url:
            await self._async_download(
                [(self._coverage_url, RADAR_ZOOM, self._coverage, 1)]
            )
        now = dt_util.utcnow()
        # Drawing takes a while, so only when there is something new
        seen = (
            len(self._map),
            len(self._coverage),
            *((frame.time, len(frame.tiles)) for frame in self._newest_first()),
        )
        if seen != self._seen:
            self._looks = await self.hass.async_add_executor_job(self._look_at_all, now)
            self._echo_store.async_delay_save(self._stored_echoes, SAVE_DELAY)
        outlook = await self._async_ask_rainbow(now) if self.rainbow else None
        foreseen = (outlook.snapshot, outlook.size) if outlook else None
        if (seen, foreseen) == (self._seen, self._foreseen) and self.data is not None:
            readings = self.data
        else:
            self._notes = []
            readings = await self.hass.async_add_executor_job(self._read_all, outlook)
            self._seen, self._foreseen = seen, foreseen
        self.problems += dict.fromkeys(self._notes)  # once, not for every location
        return {
            key: self._with_forecast(key, reading, now)
            for key, reading in readings.items()
            if reading.time >= now - MAX_AGE
        }

    async def _async_ask_rainbow(self, now: datetime) -> Outlook | None:
        """Get the forecasts that are due. Return the maps, for the animation."""
        rainbow = self.rainbow
        await rainbow.async_update_places(
            self.spots,
            {
                key
                for key in self.spots
                if self._has_rain_ahead(key, now, RAINBOW_SOON)
                or (
                    (look := self._looks.get(key))
                    and look.has_rain_within(RAINBOW_NEAR_KM)
                )
            },
        )
        to_show = [
            spot
            for key, spot in self.spots.items()
            if (look := self._looks.get(key))
            and (
                look.has_rain_within(PICTURE / 2 * spot.km_per_pixel)
                or self._has_rain_ahead(key, now, HOUR)
            )
        ]
        outlook = None
        if to_show:
            # Asking if there are new maps is free
            outlook = await rainbow.async_update_maps(to_show, len(self.spots))
        self.problems += rainbow.problems
        if rainbow.key_refused and not self._key_refused:
            _LOGGER.warning(
                "Rainbow does not accept the key. Change it in the options of Rain Radar"
            )
        self._key_refused = rainbow.key_refused
        return outlook

    def _has_rain_ahead(self, key: str, now: datetime, within: timedelta) -> bool:
        """Tell if Rainbow expects rain soon."""
        nowcast = self.rainbow.nowcast(key, now)
        start = nowcast and nowcast.first_rain(now, self.spots[key].min_intensity)
        return start is not None and start <= now + within

    def _with_forecast(self, key: str, reading: Reading, now: datetime) -> Reading:
        """Add the forecast, which changes more often than the pictures."""
        if self.rainbow is None:
            return replace(
                reading, arrival=reading.arrival and max(reading.arrival, now)
            )
        nowcast = self.rainbow.nowcast(key, now)
        if nowcast is None:
            return replace(
                reading,
                approaching=False if reading.raining else None,
                arrival=None,
                forecast_from=None,
            )
        arrival = None
        if not reading.raining:
            arrival = nowcast.first_rain(now, self.spots[key].min_intensity)
        return replace(
            reading,
            approaching=arrival is not None and arrival <= now + HOUR,
            arrival=arrival,
            forecast_from=RAINBOW,
        )

    async def async_refresh_all(self) -> None:
        """Check the radar, the forecast and the satellite now."""
        if self.rainbow:
            self.rainbow.hurry = True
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
            self._coverage_url = (
                f"{index['host']}/v2/coverage/0/256/{{z}}/{{x}}/{{y}}/0/0_0.png"
            )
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

    def is_covered(self, key: str) -> bool:
        """Tell if radars reach a location. Without them it would always look dry."""
        spot = self.spots[key]
        x, y = (int(value) for value in spot.pixel(RADAR_ZOOM))
        tile = self._coverage.get((x // TILE, y // TILE))
        # The picture shades what is not covered
        return tile is None or tile.getpixel((x % TILE, y % TILE))[3] == 0

    def _radar_at(self, spot: Spot) -> list[tuple[Frame, Image.Image]]:
        """Return the frames that are complete around a location, oldest first."""
        frames = []
        for frame in reversed(self._newest_first()):
            try:
                frames.append((frame, crop(spot, RADAR_ZOOM, frame.tiles, VIEW)))
            except KeyError:
                continue
        return frames

    def _look_at_all(self, now: datetime) -> dict[str, Look]:
        """Measure the rain around each location."""
        looks = {}
        for key, spot in self.spots.items():
            frames = self._radar_at(spot)
            if not frames or frames[-1][0].time < now - MAX_AGE:
                continue
            if not self.is_covered(key):
                continue
            try:
                looks[key] = self._look_at(key, spot, frames, now)
            except UnknownColorError as err:
                _LOGGER.warning("%s; the colour table may be out of date", err)
        return looks

    def _look_at(
        self,
        key: str,
        spot: Spot,
        frames: list[tuple[Frame, Image.Image]],
        now: datetime,
    ) -> Look:
        """Measure the rain around one location."""
        maps = [(frame.time, rain_map(image)) for frame, image in frames]
        echoes = self._echoes[key]
        echoes.learn(*maps[-1])
        fixed = fixed_echoes(maps, spot.min_intensity)
        ignored = fixed | echoes.find(maps[-1][1], spot.min_intensity)
        intensity = intensity_at(spot, frames[-1][1], ignored)
        # They would hold back the measured movement, and Rainbow leaves them out
        around = with_neighbours(fixed)
        cleaned, cleaned_maps = [], []
        for (frame, image), (when, rain) in zip(frames, maps, strict=True):
            false = around | echoes.find(rain, spot.min_intensity)
            cleaned.append((frame, without(image, false)))
            cleaned_maps.append((when, np.where(false, 0, rain)))
        # Rainbow knows better where the rain is going
        speed = None if self.rainbow else movement(cleaned_maps, spot.km_per_pixel)
        approaching, arrival, distance, direction = look_around(
            spot, *cleaned_maps[-1], speed, now
        )
        return Look(
            frames=cleaned,
            intensity=intensity,
            raining=intensity >= spot.min_intensity,
            approaching=approaching,
            arrival=arrival,
            distance_km=distance,
            direction=direction,
            speed=speed,
            rain=cleaned_maps[-1][1],
            ignored=false,
            ignored_pixels=int(ignored.sum()),
        )

    def _read_all(self, outlook: Outlook | None) -> dict[str, Reading]:
        """Draw each location."""
        return {
            key: self._read(self.spots[key], look, outlook)
            for key, look in self._looks.items()
        }

    def _read(self, spot: Spot, look: Look, outlook: Outlook | None) -> Reading:
        """Draw one location."""
        newest, radar = look.frames[-1]
        time, speed, raining = look.time, look.speed, look.raining
        try:
            base = crop(spot, MAP_ZOOM, self._map, PICTURE)
        except KeyError:
            base = None

        scenes = [
            Scene(f"{clock(frame.time)} radar", image, 300)
            for frame, image in look.frames
        ]
        credit = "RainViewer"
        if outlook and (ahead := self._maps_at(spot, look, outlook)):
            credit += " · forecast © Rainbow Weather"
            scenes += [
                Scene(forecast_label(when, time, RAINBOW), image, 300, forecast=True)
                for when, image in ahead
            ]
        elif speed is not None:
            wide = crop(spot, RADAR_ZOOM, newest.tiles, WIDE_VIEW, allow_gaps=True)
            wide = without(wide, look.ignored)
            how = f"{ESTIMATE}, {describe_movement(speed, spot.km_per_pixel)}"
            for minutes in range(FORECAST_STEP, FORECAST_MINUTES + 1, FORECAST_STEP):
                when = time + timedelta(minutes=minutes)
                moved = (speed[0] * minutes, speed[1] * minutes)
                label = forecast_label(when, time, how)
                scenes.append(Scene(label, wide, 150, moved, forecast=True))

        return Reading(
            time=time,
            intensity=round(look.intensity, 1),
            raining=raining,
            approaching=False if raining else look.approaching,
            arrival=None if raining else look.arrival,
            distance_km=0 if raining else look.distance_km,
            direction=None if raining else look.direction,
            speed_kmh=(
                None
                if speed is None
                else round(math.hypot(*speed) * spot.km_per_pixel * 60)
            ),
            forecast_from=ESTIMATE,
            ignored_pixels=look.ignored_pixels,
            picture=draw(spot, radar, base, f"{dt_util.as_local(time):%d/%m %H:%M}"),
            animation=animate(spot, scenes, base, credit),
        )

    def _maps_at(
        self, spot: Spot, look: Look, outlook: Outlook
    ) -> list[tuple[datetime, Image.Image]] | None:
        """Return the maps after this radar frame, or None if they can't be used."""
        time = look.time
        steps = []
        for step, tiles in outlook.steps.items():
            try:
                image = crop(spot, RADAR_ZOOM, tiles, VIEW)
            except KeyError:
                continue
            steps.append((outlook.time(step), image))
        ahead = [step for step in steps if step[0] > time]
        if len(ahead) < MIN_STEPS:
            return None
        # Rainbow can be a bit behind the radar, so compare the same moment
        _, same = min(steps, key=lambda step: abs(step[0] - time))
        if not sees_the_same(spot, look.rain, rain_map(same)):
            self._notes.append(
                "Rainbow's maps miss rain that the radar shows, so they are not drawn"
            )
            return None
        return ahead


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
