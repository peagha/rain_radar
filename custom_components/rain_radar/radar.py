"""Radar tile maths, colour decoding and drawing. No Home Assistant code here."""

from dataclasses import dataclass
from datetime import datetime, timedelta
import io
from itertools import pairwise
import math

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .palette import UNIVERSAL_BLUE

TILE = 256
RADAR_ZOOM = 7  # the most detailed zoom RainViewer serves for free
MAP_ZOOM = 9
MAP_SCALE = 2 ** (MAP_ZOOM - RADAR_ZOOM)
EARTH_KM = 40075.016686
VIEW = 128  # radar pixels across the picture, about 143 km in São Paulo
MAX_DBZ = 55  # stronger echoes are mostly hail and would exaggerate the rain

MAX_SPEED_KMH = 120
MAX_DISAGREEMENT_KMH = 25
FORECAST_MINUTES = 60
DIRECTIONS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")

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
    approaching: bool | None  # None when the movement can't be told
    arrival: datetime | None
    distance_km: float | None  # None when there is no rain in the picture
    direction: str | None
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


def rain_map(radar: Image.Image) -> np.ndarray:
    """Return the rain in mm/h for each pixel. Unknown colours count as none."""
    pixels = np.asarray(radar).astype(np.uint32)
    packed = pixels @ np.array([1 << 24, 1 << 16, 1 << 8, 1], dtype=np.uint32)
    colors, positions = np.unique(packed, return_inverse=True)
    rates = [
        rain_rate(color) if color in DBZ_BY_COLOR else 0.0
        for color in (tuple(int(value).to_bytes(4)) for value in colors)
    ]
    return np.array(rates)[positions].reshape(packed.shape)


def wet_pixels(rain: np.ndarray, minimum: float) -> np.ndarray:
    """Mark the pixels with rain, leaving out lone specks."""
    wet = rain >= minimum
    padded = np.pad(wet.astype(int), 1)
    height, width = wet.shape
    around = sum(
        padded[y : y + height, x : x + width] for y in range(3) for x in range(3)
    )
    return wet & (around >= 3)


def shift_between(
    older: np.ndarray, newer: np.ndarray, reach: int
) -> tuple[float, float] | None:
    """Find how many pixels the rain moved, by sliding one frame over the other."""
    a, b = np.log1p(older), np.log1p(newer)
    if (a > 0.1).sum() < 20 or (b > 0.1).sum() < 20:
        return None
    size = (2 * a.shape[0], 2 * a.shape[1])

    def slide(first: np.ndarray, second: np.ndarray) -> np.ndarray:
        product = np.conj(np.fft.rfft2(first, size)) * np.fft.rfft2(second, size)
        steps = np.arange(-reach - 1, reach + 2)
        return np.fft.irfft2(product, size)[np.ix_(steps, steps)]

    ones = np.ones_like(a)
    energy_a, energy_b = slide(a**2, ones), slide(ones, b**2)
    score = slide(a, b) / np.sqrt(np.maximum(energy_a * energy_b, 1e-9))
    # A match only counts when most of the rain is in both frames
    score[energy_a < 0.5 * (a**2).sum()] = 0
    score[energy_b < 0.5 * (b**2).sum()] = 0

    inner = score[1:-1, 1:-1]
    row, column = np.unravel_index(inner.argmax(), inner.shape)
    if inner[row, column] < 0.5:
        return None

    def between_pixels(before: float, peak: float, after: float) -> float:
        curve = before - 2 * peak + after
        return 0.5 * (before - after) / curve if curve < 0 else 0.0

    row, column = row + 1, column + 1
    across, down = score[row, column - 1 : column + 2], score[row - 1 : row + 2, column]
    return (
        float(column - reach - 1 + np.clip(between_pixels(*across), -0.5, 0.5)),
        float(row - reach - 1 + np.clip(between_pixels(*down), -0.5, 0.5)),
    )


def movement(
    frames: list[tuple[datetime, np.ndarray]], km_per_pixel: float
) -> tuple[float, float] | None:
    """Return the speed of the rain in pixels per minute, or None if unclear."""
    speeds = []
    for (time_a, older), (time_b, newer) in pairwise(frames):
        minutes = (time_b - time_a).total_seconds() / 60
        if not 0 < minutes <= 25:
            continue
        reach = math.ceil(MAX_SPEED_KMH / 60 * minutes / km_per_pixel)
        if shift := shift_between(older, newer, min(reach, VIEW // 2)):
            speeds.append((shift[0] / minutes, shift[1] / minutes))
    if len(speeds) < 2:
        return None
    x, y = np.median(speeds, axis=0)
    differences = [math.hypot(sx - x, sy - y) for sx, sy in speeds]
    if np.median(differences) * km_per_pixel * 60 > MAX_DISAGREEMENT_KMH:
        return None
    return float(x), float(y)


def look_around(
    spot: Spot, frames: list[tuple[datetime, np.ndarray]], now: datetime
) -> tuple[bool | None, datetime | None, float | None, str | None]:
    """Tell if rain is coming, when, and where the nearest rain is.

    The newest frame is moved along at the speed that the last ones show. It can't
    see rain that forms on the spot, or that fades on its way.
    """
    time, rain = frames[-1]
    wet = wet_pixels(rain, spot.min_intensity)
    if not wet.any():
        return False, None, None, None

    left, top, _ = spot.view(RADAR_ZOOM)
    x, y = spot.pixel(RADAR_ZOOM)
    rows, columns = np.nonzero(wet)
    dx, dy = columns + 0.5 - (x - left), rows + 0.5 - (y - top)
    distances = np.hypot(dx, dy)
    nearest = distances.argmin()
    bearing = math.degrees(math.atan2(dx[nearest], -dy[nearest]))
    direction = DIRECTIONS[round(bearing / 45) % 8]
    distance = round(float(distances[nearest]) * spot.km_per_pixel, 1)

    if (speed := movement(frames, spot.km_per_pixel)) is None:
        return None, None, distance, direction
    reach = max(spot.radius_km / spot.km_per_pixel, 1)
    age = max(0, int((now - time).total_seconds() / 60))
    for minutes in range(age + FORECAST_MINUTES + 1):
        moved_x, moved_y = dx + speed[0] * minutes, dy + speed[1] * minutes
        if (np.hypot(moved_x, moved_y) <= reach).any():
            arrival = max(time + timedelta(minutes=minutes), now)
            return True, arrival, distance, direction
    return False, None, distance, direction


def draw(spot: Spot, radar: Image.Image, base: Image.Image | None, label: str) -> bytes:
    """Draw the radar over the map, with the watched circle in the middle."""
    width = VIEW * MAP_SCALE
    canvas = Image.new("RGBA", (width, width), (232, 236, 239, 255))
    if base is not None:
        # Faded, so that the rain stands out
        canvas = Image.blend(base.convert("L").convert("RGBA"), canvas, 0.45)
    rain = radar.resize((width, width), Image.Resampling.NEAREST)
    # See-through, so that the map stays readable under the rain
    rain.putalpha(rain.getchannel("A").point(lambda alpha: alpha * 3 // 4))
    canvas.alpha_composite(rain)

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
