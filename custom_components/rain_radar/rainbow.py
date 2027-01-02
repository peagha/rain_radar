"""The forecast of Rainbow Weather (https://rainbow.ai). Optional, needs a key.

There are two kinds. The rain at one place, minute by minute, is one request and
decides about "Rain approaching". The maps are only for the animation, and take a
request for each step, so they get what is left.
"""

import asyncio
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import aiohttp
from PIL import Image

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    RAINBOW_DAILY_REQUESTS,
    RAINBOW_DRY_INTERVAL,
    RAINBOW_MIN_INTERVAL,
    UPDATE_INTERVAL,
)
from .radar import RADAR_ZOOM, VIEW, Spot, Tile, decode_reflectivity

SNAPSHOT_URL = "https://api.rainbow.ai/tiles/v1/snapshot?layer=precip-global"
# The raw reflectivity, so that it can be drawn in the colours of the radar
TILE_URL = (
    "https://api.rainbow.ai/tiles/v1/precip-global/{snapshot}/{seconds}"
    "/{z}/{x}/{y}?color=dbz_u8"
)
NOWCAST_URL = (
    "https://api.rainbow.ai/nowcast/v1/precip-global/{longitude:.2f}/{latitude:.2f}"
)
TIMEOUT = aiohttp.ClientTimeout(total=20)
STEPS = (10, 20, 30, 40, 50, 60)  # minutes ahead, for the maps
MAX_TRIES = 2  # for each tile, since every try counts as a request
MAPS_MAX_AGE = timedelta(minutes=30)
# It reaches four hours ahead, so an old one still says something about the next hour
NOWCAST_MAX_AGE = timedelta(hours=2)
# The maps may not slow down the forecast of the places to less often than this
MAPS_LEAVE = timedelta(minutes=20)
DAY = timedelta(days=1)
KEY_REFUSED = "Rainbow does not accept the key"


class RainbowError(Exception):
    """Rainbow gave no forecast. The text tells why, and has no address in it."""


class InvalidKeyError(RainbowError):
    """Rainbow does not accept the key."""


def _headers(key: str) -> dict[str, str]:
    """The key goes in a header, so that it never shows up in an address."""
    return {"Ocp-Apim-Subscription-Key": key}


async def _async_get(
    session: aiohttp.ClientSession, key: str, url: str
) -> aiohttp.ClientResponse:
    """Return an answer that was read completely."""
    try:
        async with session.get(url, headers=_headers(key), timeout=TIMEOUT) as response:
            body = await response.read()
    except (aiohttp.ClientError, TimeoutError) as err:
        raise RainbowError(f"Rainbow did not answer: {type(err).__name__}") from err
    if response.status == 429 or (response.status == 403 and b"quota" in body.lower()):
        raise RainbowError("Rainbow says that its own limit is reached")
    if response.status in (401, 403):
        raise InvalidKeyError(KEY_REFUSED)
    if response.status != 200:
        raise RainbowError(f"Rainbow did not answer: {response.status}")
    return response


async def async_get_snapshot(session: aiohttp.ClientSession, key: str) -> int:
    """Return the time of the newest maps. This doesn't count as a request."""
    response = await _async_get(session, key, SNAPSHOT_URL)
    try:
        return int((await response.json(content_type=None))["snapshot"])
    except (KeyError, TypeError, ValueError) as err:
        raise RainbowError("Unexpected answer from Rainbow") from err


@dataclass(frozen=True)
class Nowcast:
    """The rain at one place in the next hours."""

    made: datetime
    minutes: tuple[tuple[datetime, float], ...]  # start and mm/h

    @classmethod
    def parse(cls, made: datetime, answer: dict[str, Any]) -> "Nowcast":
        """Read the answer of Rainbow."""
        minutes = tuple(
            (
                dt_util.utc_from_timestamp(int(minute["timestampBegin"])),
                float(minute["precipRate"]),
            )
            for minute in answer["forecast"]
        )
        if not minutes:
            raise ValueError("No minutes in the forecast")
        return cls(made, tuple(sorted(minutes)))

    def is_usable(self, now: datetime) -> bool:
        """Tell if this still says something about the next hour."""
        return now - self.made <= NOWCAST_MAX_AGE and self.minutes[-1][0] > now

    def first_rain(self, now: datetime, minimum: float) -> datetime | None:
        """Return when it starts to rain."""
        this_minute = now - timedelta(minutes=1)
        for start, rate in self.minutes:
            if start > this_minute and rate >= minimum:
                return max(start, now)
        return None

    def strongest(self, now: datetime) -> float:
        """Return the strongest rain that is still to come, in mm/h."""
        return max((rate for start, rate in self.minutes if start >= now), default=0.0)


@dataclass
class Outlook:
    """One set of maps, with the tiles of each step in the colours of the radar."""

    snapshot: int
    steps: dict[int, dict[Tile, Image.Image]] = field(
        default_factory=lambda: {step: {} for step in STEPS}
    )

    tries: Counter[tuple[int, Tile]] = field(default_factory=Counter)

    @property
    def size(self) -> int:
        """Return how many tiles there are."""
        return sum(len(tiles) for tiles in self.steps.values())

    def time(self, step: int) -> datetime:
        """Return the moment that a step is about."""
        return dt_util.utc_from_timestamp(self.snapshot) + timedelta(minutes=step)


class Budget:
    """Counts the requests, and spreads them over the day."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the count."""
        self._hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.rainbow")
        self._day: str | None = None
        self.today = 0
        self.this_month = 0

    async def async_load(self) -> None:
        """Get the count, also after a restart, and start again on a new day."""
        if self._day is None:
            if stored := await self._store.async_load():
                self._day = str(stored["day"])
                self.today = int(stored["today"])
                self.this_month = int(stored["month"])
            else:
                await self._async_load_old()
        day = dt_util.now().date().isoformat()
        if self._day != day:
            if (self._day or "")[:7] != day[:7]:
                self.this_month = 0
            self._day, self.today = day, 0

    async def _async_load_old(self) -> None:
        """Versions before 0.8 only counted the day. Add that to the month."""
        old: Store[dict[str, Any]] = Store(self._hass, 1, f"{DOMAIN}.requests")
        if stored := await old.async_load():
            self._day, self.this_month = str(stored["day"]), int(stored["requests"])
            await old.async_remove()

    async def async_spend(self, requests: int) -> None:
        """Count requests. This comes first, since failed ones may count too."""
        self.today += requests
        self.this_month += requests
        await self._store.async_save(
            {"day": self._day, "today": self.today, "month": self.this_month}
        )

    @property
    def left(self) -> int:
        """Return how many requests are left today."""
        return max(RAINBOW_DAILY_REQUESTS - self.today, 0)

    def interval(self, now: datetime, places: int, spending: int = 0) -> timedelta:
        """Return how often the places can be asked for, to last until midnight."""
        midnight = dt_util.start_of_local_day(dt_util.as_local(now) + DAY)
        if (left := self.left - spending) < places:
            return DAY
        return (midnight - now) * places / left

    def has_room_for_maps(self, now: datetime, places: int, requests: int) -> bool:
        """Tell if enough is left for the places after this."""
        slowest = max(MAPS_LEAVE, DAY * places / RAINBOW_DAILY_REQUESTS)
        return self.interval(now, places, requests) <= slowest


class Rainbow:
    """Downloads forecasts, and decides which ones are worth a request."""

    def __init__(self, hass: HomeAssistant, key: str) -> None:
        """Initialize the client."""
        self._hass = hass
        self._session = async_get_clientsession(hass)
        self._key = key
        self._tried: dict[str, datetime] = {}
        self._trouble: dict[str, str] = {}  # of the last try, for each place
        self.budget = Budget(hass)
        self.nowcasts: dict[str, Nowcast] = {}
        self.outlook: Outlook | None = None
        self.hurry = False  # a person asked for new data
        self.problems: list[str] = []

    @property
    def key_refused(self) -> bool:
        """Tell if the key is the problem."""
        return KEY_REFUSED in self.problems

    def nowcast(self, key: str, now: datetime) -> Nowcast | None:
        """Return the forecast of a place, unless it is too old."""
        nowcast = self.nowcasts.get(key)
        return nowcast if nowcast and nowcast.is_usable(now) else None

    async def async_update_places(
        self, spots: dict[str, Spot], rainy: Collection[str]
    ) -> None:
        """Get the forecast of the places that are due, the rainy ones more often."""
        await self.budget.async_load()
        now = dt_util.utcnow()
        sustainable = self.budget.interval(now, len(spots)) if spots else DAY
        due = []
        for key in spots:
            often = key in rainy or key in self._trouble
            interval = RAINBOW_MIN_INTERVAL if often else RAINBOW_DRY_INTERVAL
            interval = max(interval, sustainable)
            if self.hurry and self.budget.left >= len(spots):
                interval = RAINBOW_MIN_INTERVAL
            # The updates are some time apart, so don't wait for the one after
            tried = self._tried.get(key)
            if tried is None or now - tried >= interval - UPDATE_INTERVAL / 2:
                due.append(key)
        self.hurry = False
        if len(due) > self.budget.left:
            self.problems = ["Today's Rainbow requests are used up"]
            return
        if due:
            await self.budget.async_spend(len(due))
            self._tried.update(dict.fromkeys(due, now))
            await asyncio.gather(*(self._async_get_place(k, spots[k]) for k in due))
        # These stay until a next try works
        self.problems = list(dict.fromkeys(self._trouble.values()))

    async def _async_get_place(self, key: str, spot: Spot) -> None:
        url = NOWCAST_URL.format(longitude=spot.longitude, latitude=spot.latitude)
        try:
            response = await _async_get(self._session, self._key, url)
            answer = await response.json(content_type=None)
            self.nowcasts[key] = Nowcast.parse(dt_util.utcnow(), answer)
        except RainbowError as err:
            self._trouble[key] = str(err)
        except (KeyError, TypeError, ValueError):
            self._trouble[key] = "Unexpected answer from Rainbow"
        else:
            self._trouble.pop(key, None)

    async def async_update_maps(self, spots: list[Spot], places: int) -> Outlook | None:
        """Return the newest maps around these places, or None if there are none."""
        try:
            await self._async_get_maps(spots, places)
        except RainbowError as err:
            self._note(str(err))
        now = dt_util.utcnow()
        if self.outlook and self.outlook.time(0) >= now - MAPS_MAX_AGE:
            return self.outlook
        return None

    async def _async_get_maps(self, spots: list[Spot], places: int) -> None:
        snapshot = await async_get_snapshot(self._session, self._key)
        newest = self.outlook
        if newest is None or newest.snapshot != snapshot:
            newest = Outlook(snapshot)
        needed = set().union(*(spot.tiles(RADAR_ZOOM, VIEW) for spot in spots))
        missing = [
            (step, tile)
            for step in STEPS
            for tile in sorted(needed - newest.steps[step].keys())
            if newest.tries[step, tile] < MAX_TRIES
        ]
        if missing:
            await self.budget.async_load()
            now = dt_util.utcnow()
            if not self.budget.has_room_for_maps(now, places, len(missing)):
                self._note("No requests to spare for the animation")
                return
            await self.budget.async_spend(len(missing))
            newest.tries.update(missing)
            await asyncio.gather(
                *(self._async_get_tile(newest, *item) for item in missing)
            )
        self.outlook = newest

    async def _async_get_tile(self, outlook: Outlook, step: int, tile: Tile) -> None:
        url = TILE_URL.format(
            snapshot=outlook.snapshot,
            seconds=step * 60,
            z=RADAR_ZOOM,
            x=tile[0],
            y=tile[1],
        )
        try:
            response = await _async_get(self._session, self._key, url)
            outlook.steps[step][tile] = await self._hass.async_add_executor_job(
                decode_reflectivity, await response.read()
            )
        except RainbowError as err:
            self._note(str(err))
        except OSError:
            self._note("Rainbow sent a map that can't be read")

    def _note(self, problem: str) -> None:
        if problem not in self.problems:
            self.problems.append(problem)
