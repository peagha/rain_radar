"""The radar forecast of Rainbow Weather (https://rainbow.ai). Optional, needs a key."""

import asyncio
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
STEPS = (0, 20, 40, 60)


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
        """Return the newest forecast around these places, or None if there is none."""
        self.problem = None
        try:
            snapshot = await async_get_snapshot(self._session, self._key)
        except InvalidKeyError:
            self.problem = "Rainbow does not accept the key"
            _LOGGER.warning("%s. Change it in the options of Rain Radar", self.problem)
            return None
        except (aiohttp.ClientError, TimeoutError) as err:
            reason = getattr(err, "status", None) or type(err).__name__
            self.problem = f"Rainbow did not answer: {reason}"
            return None
        except (KeyError, TypeError, ValueError):
            self.problem = "Unexpected answer from Rainbow"
            return None

        if self.outlook is None or self.outlook.snapshot != snapshot:
            self.outlook = Outlook(snapshot)
        needed = set().union(*(spot.tiles(RADAR_ZOOM, VIEW) for spot in spots))
        missing = [
            (step, tile)
            for step, tiles in self.outlook.steps.items()
            for tile in sorted(needed - tiles.keys())
        ]
        if not await self._async_count(len(missing)):
            self.problem = "Today's Rainbow requests are used up"
            return None
        await asyncio.gather(*(self._async_fetch(*item) for item in missing))
        return self.outlook

    async def _async_count(self, requests: int) -> bool:
        """Add to today's requests, unless that would be too many."""
        if self._day is None and (stored := await self._store.async_load()):
            self._day, self.requests_today = str(stored["day"]), int(stored["requests"])
        if self._day != (today := dt_util.now().date().isoformat()):
            self._day, self.requests_today = today, 0
        if self.requests_today + requests > RAINBOW_DAILY_REQUESTS:
            return False
        if requests:
            self.requests_today += requests
            await self._store.async_save(
                {"day": today, "requests": self.requests_today}
            )
        return True

    async def _async_fetch(self, step: int, tile: Tile) -> None:
        assert self.outlook is not None
        outlook = self.outlook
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
