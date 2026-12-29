"""Radar tile maths, colour decoding and drawing. No Home Assistant code here."""

from dataclasses import dataclass
from datetime import datetime
import io
import math

from PIL import Image, ImageDraw, ImageFont

from .palette import UNIVERSAL_BLUE

TILE = 256
RADAR_ZOOM = 7  # the most detailed zoom RainViewer serves for free
MAP_ZOOM = 9
MAP_SCALE = 2 ** (MAP_ZOOM - RADAR_ZOOM)
EARTH_KM = 40075.016686
VIEW = 128  # radar pixels across the picture, about 143 km in São Paulo
MAX_DBZ = 55  # stronger echoes are mostly hail and would exaggerate the rain

DBZ_BY_COLOR = {tuple(bytes.fromhex(k)): dbz for k, dbz in UNIVERSAL_BLUE.items()}

type Tile = tuple[int, int]


class UnknownColorError(Exception):
    """The radar picture has a colour that is not in the table."""


@dataclass(frozen=True)
class Spot:
    """A watched location and what counts as rain there."""

    latitude: float
    longitude: float
    radius_km: float
    min_intensity: float

    def pixel(self, zoom: int) -> tuple[float, float]:
        """Position on the world map, in pixels at this zoom."""
        size = TILE * 2**zoom
        x = (self.longitude + 180) / 360 * size
        y = (1 - math.asinh(math.tan(math.radians(self.latitude))) / math.pi) / 2 * size
        return x, y

    @property
    def km_per_pixel(self) -> float:
        """Size of one radar pixel on the ground."""
        size = TILE * 2**RADAR_ZOOM
        return EARTH_KM * math.cos(math.radians(self.latitude)) / size

    def view(self, zoom: int) -> tuple[int, int, int]:
        """Left, top and width of the picture at this zoom."""
        width = VIEW * 2 ** (zoom - RADAR_ZOOM)
        x, y = self.pixel(zoom)
        return round(x) - width // 2, round(y) - width // 2, width

    def tiles(self, zoom: int) -> set[Tile]:
        """Tiles needed for the picture. The watched circle is always inside it."""
        left, top, width = self.view(zoom)
        count = 2**zoom
        return {
            (x % count, y)
            for x in range(left // TILE, (left + width - 1) // TILE + 1)
            for y in range(top // TILE, (top + width - 1) // TILE + 1)
            if 0 <= y < count
        }


@dataclass(frozen=True)
class Reading:
    """What the radar showed at one location."""

    time: datetime
    intensity: float  # mm/h
    raining: bool
    picture: bytes


def decode(data: bytes) -> Image.Image:
    """Open a downloaded tile. Raises OSError if it is not a picture."""
    with Image.open(io.BytesIO(data)) as image:
        return image.convert("RGBA")


def rain_rate(color: tuple[int, int, int, int]) -> float:
    """Turn a radar colour into mm/h (Marshall-Palmer, Z = 200 R^1.6)."""
    if color[3] == 0:
        return 0.0
    if (dbz := DBZ_BY_COLOR.get(color)) is None:
        raise UnknownColorError(f"Unknown radar colour {bytes(color).hex()}")
    return (10 ** (min(dbz, MAX_DBZ) / 10) / 200) ** (1 / 1.6)


def crop(spot: Spot, zoom: int, tiles: dict[Tile, Image.Image]) -> Image.Image:
    """Join the tiles around a location. A missing tile raises KeyError."""
    left, top, width = spot.view(zoom)
    count = 2**zoom
    image = Image.new("RGBA", (width, width))
    for x in range(left // TILE, (left + width - 1) // TILE + 1):
        for y in range(top // TILE, (top + width - 1) // TILE + 1):
            if 0 <= y < count:
                image.paste(tiles[(x % count, y)], (x * TILE - left, y * TILE - top))
    return image


def intensity_at(spot: Spot, radar: Image.Image) -> float:
    """Strongest rain, in mm/h, inside the circle around a location."""
    left, top, width = spot.view(RADAR_ZOOM)
    x, y = spot.pixel(RADAR_ZOOM)
    x, y = x - left, y - top
    reach = spot.radius_km / spot.km_per_pixel
    home = (int(x), int(y))
    span = range(width)
    return max(
        rain_rate(radar.getpixel((px, py)))
        for px in span
        if abs(px + 0.5 - x) <= reach + 1
        for py in span
        if (px, py) == home or math.hypot(px + 0.5 - x, py + 0.5 - y) <= reach
    )


def draw(spot: Spot, radar: Image.Image, base: Image.Image | None, label: str) -> bytes:
    """Draw the radar over the map, with the watched circle in the middle."""
    width = VIEW * MAP_SCALE
    canvas = Image.new("RGBA", (width, width), (232, 236, 239, 255))
    if base is not None:
        # Faded, so that the rain stands out
        canvas = Image.blend(base.convert("L").convert("RGBA"), canvas, 0.45)
    canvas.alpha_composite(radar.resize((width, width), Image.Resampling.NEAREST))

    pen = ImageDraw.Draw(canvas)
    left, top, _ = spot.view(MAP_ZOOM)
    x, y = spot.pixel(MAP_ZOOM)
    x, y = x - left, y - top
    reach = max(spot.radius_km / spot.km_per_pixel * MAP_SCALE, 5)
    for grow, color, line in ((1, "white", 4), (0, (200, 0, 60), 2)):
        box = (x - reach - grow, y - reach - grow, x + reach + grow, y + reach + grow)
        pen.ellipse(box, outline=color, width=line)

    pen.rectangle((0, 0, width, 26), fill=(20, 28, 38))
    pen.text((8, 13), label, "white", ImageFont.load_default(15), anchor="lm")
    credit = "Weather data by RainViewer"
    if base is not None:
        credit += " | Map © OpenStreetMap contributors"
    pen.rectangle((0, width - 18, width, width), fill=(20, 28, 38))
    pen.text((8, width - 9), credit, "white", ImageFont.load_default(11), anchor="lm")

    output = io.BytesIO()
    canvas.convert("RGB").save(output, "PNG", optimize=True)
    return output.getvalue()
