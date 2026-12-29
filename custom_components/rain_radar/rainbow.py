"""The radar forecast of Rainbow Weather (https://rainbow.ai). Optional, needs a key."""

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging

import aiohttp
from PIL import Image

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, RAINBOW_DAILY_REQUESTS
from .radar import RADAR_ZOOM, VIEW, Spot, Tile, decode_reflectivity

_LOGGER = logging.getLogger(__name__)

SNAPSHOT_URL = "https://api.rainbow.ai/tiles/v1/snapshot?layer=precip-global"
# The raw reflectivity, so that it can be drawn in the colours of the radar
TILE_URL = (
    "https://api.rainbow.ai/tiles/v1/precip-global/{snapshot}/{seconds}"
    "/{z}/{x}/{y}?color=dbz_u8"
)
TIMEOUT = aiohttp.ClientTimeout(total=20)
# Minutes ahead. The first one is Rainbow's own view of now, to compare with the radar.
STEPS = (0, 10, 20, 30, 40, 50, 60)
MAX_TRIES = 2  # for each tile, since every try counts as a request
MAX_AGE = timedelta(minutes=30)


class InvalidKeyError(Exception):
    """Rainbow does not accept the key."""


async def async_get_snapshot(session: aiohttp.ClientSession, key: str) -> int:
    """Return the time of the newest forecast. This doesn't count as a request."""
    async with session.get(
        SNAPSHOT_URL, headers=_headers(key), timeout=TIMEOUT
    ) as response:
        if response.status in (401, 403):
            raise InvalidKeyError
        response.raise_for_status()
        return int((await response.json(content_type=None))["snapshot"])


def _headers(key: str) -> dict[str, str]:
    """The key goes in a header, so that it never shows up in an address."""
    return {"Ocp-Apim-Subscription-Key": key}


@dataclass
class Outlook:
    """One forecast, with the tiles of each step in the colours of the radar."""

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


class Rainbow:
    """Downloads forecasts, and keeps the requests under the daily limit."""

    def __init__(self, hass: HomeAssistant, key: str) -> None:
        """Initialize the client."""
        self._hass = hass
        self._session = async_get_clientsession(hass)
        self._key = key
        self._store: Store[dict[str, str | int]] = Store(hass, 1, f"{DOMAIN}.requests")
        self._day: str | None = None
        self.requests_today = 0
        self.outlook: Outlook | None = None
        self.problem: str | None = None

    async def async_update(self, spots: list[Spot]) -> Outlook | None:
        """Return the newest forecast around these places, or None if there is none.

        When Rainbow fails, the forecast from before is used until it is too old.
        """
        await self._async_get_newest(spots)
        if self.outlook and self.outlook.time(0) >= dt_util.utcnow() - MAX_AGE:
            return self.outlook
        return None

    async def _async_get_newest(self, spots: list[Spot]) -> None:
        self.problem = None
        try:
            snapshot = await async_get_snapshot(self._session, self._key)
        except InvalidKeyError:
            self.problem = "Rainbow does not accept the key"
            _LOGGER.warning("%s. Change it in the options of Rain Radar", self.problem)
            return
        except (aiohttp.ClientError, TimeoutError) as err:
            reason = getattr(err, "status", None) or type(err).__name__
            self.problem = f"Rainbow did not answer: {reason}"
            return
        except (KeyError, TypeError, ValueError):
            self.problem = "Unexpected answer from Rainbow"
            return

        newest = self.outlook
        if newest is None or newest.snapshot != snapshot:
            newest = Outlook(snapshot)
        # Every other step will do when a lot was used already
        await self._async_load_count()
        used_a_lot = self.requests_today >= RAINBOW_DAILY_REQUESTS / 2
        needed = set().union(*(spot.tiles(RADAR_ZOOM, VIEW) for spot in spots))
        missing = [
            (step, tile)
            for step in (STEPS[::2] if used_a_lot else STEPS)
            for tile in sorted(needed - newest.steps[step].keys())
            if newest.tries[step, tile] < MAX_TRIES
        ]
        if self.requests_today + len(missing) > RAINBOW_DAILY_REQUESTS:
            self.problem = "Today's Rainbow requests are used up"
            return
        if missing:
            await self._async_add_count(len(missing))
            newest.tries.update(missing)
            await asyncio.gather(
                *(self._async_fetch(newest, *item) for item in missing)
            )
        self.outlook = newest

    async def _async_load_count(self) -> None:
        """Get the number of requests of today, also after a restart."""
        if self._day is None and (stored := await self._store.async_load()):
            self._day, self.requests_today = str(stored["day"]), int(stored["requests"])
        if self._day != (today := dt_util.now().date().isoformat()):
            self._day, self.requests_today = today, 0

    async def _async_add_count(self, requests: int) -> None:
        self.requests_today += requests
        await self._store.async_save(
            {"day": str(self._day), "requests": self.requests_today}
        )

    async def _async_fetch(self, outlook: Outlook, step: int, tile: Tile) -> None:
        url = TILE_URL.format(
            snapshot=outlook.snapshot,
            seconds=step * 60,
            z=RADAR_ZOOM,
            x=tile[0],
            y=tile[1],
        )
        try:
            async with self._session.get(
                url, headers=_headers(self._key), timeout=TIMEOUT
            ) as response:
                response.raise_for_status()
                data = await response.read()
            outlook.steps[step][tile] = await self._hass.async_add_executor_job(
                decode_reflectivity, data
            )
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            reason = getattr(err, "status", None) or type(err).__name__
            self.problem = f"Could not get part of the Rainbow forecast: {reason}"
