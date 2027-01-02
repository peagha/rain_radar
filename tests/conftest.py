"""Fake radar for the tests."""

import io
import re

import aiohttp
from PIL import Image
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.rain_radar.clouds import CLOUDS_ABOUT_URL, CLOUDS_URL
from custom_components.rain_radar.radar import RADAR_ZOOM, TILE, Spot
from custom_components.rain_radar.rainbow import SNAPSHOT_URL

NOWCASTS = re.compile(r"https://api\.rainbow\.ai/nowcast/.*")

HOME = (-23.5614, -46.6560)
LIGHT = (0x00, 0xA3, 0xE0, 0xFF)  # 20 dBZ, 0.6 mm/h
HEAVY = (0xFF, 0x44, 0x00, 0xFF)  # 45 dBZ, 23.7 mm/h
INDEX_URL = "https://api.rainviewer.com/public/weather-maps.json"
HOST = "https://tilecache.rainviewer.com"


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations):
    """Let Home Assistant load the integration."""


@pytest.fixture(autouse=True)
def _strict_answers(monkeypatch):
    """Like a real connection, an answer can't be read after it was closed."""
    leave, read = AiohttpClientMockResponse.__aexit__, AiohttpClientMockResponse.read

    async def strict_leave(self, *args):
        self.was_closed = True
        return await leave(self, *args)

    async def strict_read(self, *args):
        if getattr(self, "was_closed", False):
            raise aiohttp.ClientConnectionError("Connection closed")
        return await read(self, *args)

    async def strict_enter(self):
        self.was_closed = False
        return self

    monkeypatch.setattr(AiohttpClientMockResponse, "__aenter__", strict_enter)
    monkeypatch.setattr(AiohttpClientMockResponse, "__aexit__", strict_leave)
    monkeypatch.setattr(AiohttpClientMockResponse, "read", strict_read)


class FakeRadar:
    """Serves radar frames with rain painted at chosen coordinates."""

    def __init__(self, mock) -> None:
        self.mock = mock

    def serve(
        self, *frames, clouds=None, covered=True, rainbow=None, nowcast=None
    ) -> None:
        """Replace everything served. A frame is (time, rain) or (time, None)."""
        self.mock.clear_requests()
        past = [
            {"time": int(time.timestamp()), "path": f"/v2/radar/{time.timestamp():.0f}"}
            for time, _ in frames
        ]
        self.mock.get(INDEX_URL, json={"host": HOST, "radar": {"past": past}})
        for entry, (_, rain) in zip(past, frames, strict=True):
            self._serve_frame(entry["path"], rain)
        shade = (0, 0, 0, 0 if covered else 120)
        self.mock.get(
            re.compile(rf"{HOST}/v2/coverage/.*"),
            content=png(Image.new("RGBA", (TILE, TILE), shade)),
        )
        if rainbow is not None:
            self.serve_rainbow(*rainbow)
        if nowcast is not None:
            self.serve_nowcast(*nowcast)
            if rainbow is None:
                self.serve_rainbow(nowcast[0], *[[]] * 7)
        self.mock.get(
            re.compile(r"https://tile\.openstreetmap\.org/11/\d+/\d+\.png"),
            content=png(Image.new("RGB", (TILE, TILE), (200, 220, 200))),
        )
        if clouds is None:
            self.mock.get(CLOUDS_ABOUT_URL, status=500)
            return
        time, image = clouds
        self.mock.get(
            CLOUDS_ABOUT_URL,
            text=f'<Dimension name="time" default="{time:%Y-%m-%dT%H:%M:%SZ}" '
            'units="ISO8601" nearestValue="1">',
        )
        self.mock.get(CLOUDS_URL, content=png(image))

    def serve_nowcast(self, time, rain=None, rate=5.0) -> None:
        """Serve four hours, with rain from and until these minutes."""
        start = int(time.timestamp()) // 60 * 60
        first, last = rain or (0, 0)
        forecast = [
            {
                "precipRate": rate if first <= minute < last else 0,
                "precipType": "rain",
                "timestampBegin": start + minute * 60,
                "timestampEnd": start + minute * 60 + 60,
            }
            for minute in range(240)
        ]
        self.mock.get(NOWCASTS, json={"forecast": forecast})

    def serve_rainbow(self, time, *steps) -> None:
        """Serve a forecast: the rain now, and every 10 minutes after that."""
        snapshot = int(time.timestamp())
        self.mock.get(SNAPSHOT_URL, json={"snapshot": snapshot})
        for number, rain in enumerate(steps):
            pixels = {}
            for lat, lon, _ in rain:
                x, y = (int(v) for v in Spot(lat, lon, 2, 0.5).pixel(RADAR_ZOOM))
                tile = pixels.setdefault(
                    (x // TILE, y // TILE),
                    Image.new("RGBA", (TILE, TILE), (0, 0, 0, 255)),
                )
                tile.putpixel((x % TILE, y % TILE), (45 + 32, 0, 0, 255))
            url = (
                f"https://api.rainbow.ai/tiles/v1/precip-global/{snapshot}"
                f"/{number * 600}/7/{{}}/{{}}?color=dbz_u8"
            )
            for tile, image in pixels.items():
                self.mock.get(url.format(*tile), content=png(image))
            empty = png(Image.new("RGBA", (TILE, TILE), (0, 0, 0, 255)))
            pattern = re.escape(url).replace(r"\{\}", r"\d+")
            self.mock.get(re.compile(pattern), content=empty)

    def _serve_frame(self, path, rain) -> None:
        url = f"{HOST}{path}/256/7/{{}}/{{}}/2/0_0.png"
        if rain is None:
            self.mock.get(re.compile(url.format(r"\d+", r"\d+")), status=503)
            return
        painted = {}
        for lat, lon, color in rain:
            x, y = (int(v) for v in Spot(lat, lon, 2, 0.5).pixel(RADAR_ZOOM))
            tile = painted.setdefault(
                (x // TILE, y // TILE), Image.new("RGBA", (TILE, TILE))
            )
            tile.putpixel((x % TILE, y % TILE), color)
        for tile, image in painted.items():
            self.mock.get(url.format(*tile), content=png(image))
        self.mock.get(
            re.compile(url.format(r"\d+", r"\d+")),
            content=png(Image.new("RGBA", (TILE, TILE))),
        )


def blob(east_km, north_km, size_km=8):
    """Paint a patch of heavy rain at a distance from home."""
    steps = range(-size_km, size_km + 1)
    return [
        (HOME[0] + (north_km + dy) / 111.2, HOME[1] + (east_km + dx) / 101.9, HEAVY)
        for dx in steps
        for dy in steps
        if dx * dx + 2 * dy * dy <= size_km**2
    ]


def png(image: Image.Image) -> bytes:
    """Encode a picture."""
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


@pytest.fixture
def radar(aioclient_mock) -> FakeRadar:
    """Return the fake radar."""
    return FakeRadar(aioclient_mock)
