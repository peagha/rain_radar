"""Fake radar for the tests."""

import io

from PIL import Image
import pytest

from custom_components.rain_radar.radar import RADAR_ZOOM, TILE, Spot

HOME = (-23.5614, -46.6560)
LIGHT = (0x00, 0xA3, 0xE0, 0xFF)  # 20 dBZ, 0.6 mm/h
HEAVY = (0xFF, 0x44, 0x00, 0xFF)  # 45 dBZ, 23.7 mm/h
INDEX_URL = "https://api.rainviewer.com/public/weather-maps.json"
HOST = "https://tilecache.rainviewer.com"


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations):
    """Let Home Assistant load the integration."""


class FakeRadar:
    """Serves radar frames with rain painted at chosen coordinates."""

    def __init__(self, mock) -> None:
        self.mock = mock

    def serve(self, time, rain=(), *, frame="aaa", status=200) -> None:
        """Replace everything served with one frame."""
        self.mock.clear_requests()
        path = f"/v2/radar/{frame}"
        self.mock.get(
            INDEX_URL,
            json={
                "host": HOST,
                "radar": {"past": [{"time": int(time.timestamp()), "path": path}]},
            },
        )
        x, y = (int(v) // TILE for v in Spot(*HOME, 2, 0.5).pixel(RADAR_ZOOM))
        for tx in range(x - 1, x + 2):
            for ty in range(y - 1, y + 2):
                tile = Image.new("RGBA", (TILE, TILE))
                for lat, lon, color in rain:
                    px, py = Spot(lat, lon, 2, 0.5).pixel(RADAR_ZOOM)
                    if (int(px) // TILE, int(py) // TILE) == (tx, ty):
                        tile.putpixel((int(px) % TILE, int(py) % TILE), color)
                self.mock.get(
                    f"{HOST}{path}/256/7/{tx}/{ty}/2/0_0.png",
                    content=png(tile),
                    status=status,
                )
        x, y = (int(v) // TILE for v in Spot(*HOME, 2, 0.5).pixel(9))
        for tx in range(x - 3, x + 4):
            for ty in range(y - 3, y + 4):
                self.mock.get(
                    f"https://tile.openstreetmap.org/9/{tx}/{ty}.png",
                    content=png(Image.new("RGB", (TILE, TILE), (200, 220, 200))),
                )


def png(image: Image.Image) -> bytes:
    """Encode a picture."""
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


@pytest.fixture
def radar(aioclient_mock) -> FakeRadar:
    """Return the fake radar."""
    return FakeRadar(aioclient_mock)
