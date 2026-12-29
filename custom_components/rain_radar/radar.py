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
MAP_ZOOM = 11
MAP_SCALE = 2 ** (MAP_ZOOM - RADAR_ZOOM)
EARTH_KM = 40075.016686
# Areas around a location, in radar pixels. In São Paulo a pixel is about 1.1 km.
PICTURE = 32  # what the pictures show
VIEW = 128  # where rain is looked for
WIDE_VIEW = 256  # where rain can come from within the hour
MAX_DBZ = 55  # stronger echoes are mostly hail and would exaggerate the rain

SKY_KM = 15  # clouds within this distance count as overhead

MAX_SPEED_KMH = 120
MAX_DISAGREEMENT_KMH = 25
FORECAST_MINUTES = 60
FORECAST_STEP = 5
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

    def sky(self) -> tuple[float, float, float, float]:
        """South, west, north and east edge of the sky seen from here."""
        north = SKY_KM / (EARTH_KM / 360)
        east = north / math.cos(math.radians(self.latitude))
        return (
            self.latitude - north,
            self.longitude - east,
            self.latitude + north,
            self.longitude + east,
        )

    def view(self, zoom: int, across: int) -> tuple[int, int, int]:
        """Left, top and width of the area this many radar pixels across."""
        width = across * 2 ** (zoom - RADAR_ZOOM)
        x, y = self.pixel(zoom)
        return round(x) - width // 2, round(y) - width // 2, width

    def tiles(self, zoom: int, across: int) -> set[Tile]:
        """Tiles needed for the area this many radar pixels across."""
        left, top, width = self.view(zoom, across)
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
    speed_kmh: int | None  # how fast the rain moves, None when it can't be told
    picture: bytes
    animation: bytes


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


def crop(
    spot: Spot,
    zoom: int,
    tiles: dict[Tile, Image.Image],
    across: int,
    *,
    allow_gaps: bool = False,
) -> Image.Image:
    """Join the tiles around a location. A missing tile raises KeyError."""
    left, top, width = spot.view(zoom, across)
    count = 2**zoom
    image = Image.new("RGBA", (width, width))
    for x in range(left // TILE, (left + width - 1) // TILE + 1):
        for y in range(top // TILE, (top + width - 1) // TILE + 1):
            tile = (x % count, y)
            if 0 <= y < count and (tile in tiles or not allow_gaps):
                image.paste(tiles[tile], (x * TILE - left, y * TILE - top))
    return image


def intensity_at(spot: Spot, radar: Image.Image) -> float:
    """Strongest rain, in mm/h, inside the circle around a location."""
    left, top, width = spot.view(RADAR_ZOOM, VIEW)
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


def describe_movement(speed: tuple[float, float] | None, km_per_pixel: float) -> str:
    """Tell how the rain moves, so that a still forecast explains itself."""
    if speed is None:
        return "movement unclear"
    kmh = math.hypot(*speed) * km_per_pixel * 60
    if kmh < 5:
        return "rain hardly moving"
    bearing = math.degrees(math.atan2(speed[0], -speed[1]))
    return f"rain moving {DIRECTIONS[round(bearing / 45) % 8]} at {kmh:.0f} km/h"


def look_around(
    spot: Spot,
    time: datetime,
    rain: np.ndarray,
    speed: tuple[float, float] | None,
    now: datetime,
) -> tuple[bool | None, datetime | None, float | None, str | None]:
    """Tell if rain is coming, when, and where the nearest rain is.

    The rain is moved along in a straight line. This can't see rain that forms on
    the spot, or that fades on its way.
    """
    wet = wet_pixels(rain, spot.min_intensity)
    if not wet.any():
        return False, None, None, None

    left, top, _ = spot.view(RADAR_ZOOM, VIEW)
    x, y = spot.pixel(RADAR_ZOOM)
    rows, columns = np.nonzero(wet)
    dx, dy = columns + 0.5 - (x - left), rows + 0.5 - (y - top)
    distances = np.hypot(dx, dy)
    nearest = distances.argmin()
    bearing = math.degrees(math.atan2(dx[nearest], -dy[nearest]))
    direction = DIRECTIONS[round(bearing / 45) % 8]
    distance = round(float(distances[nearest]) * spot.km_per_pixel, 1)

    if speed is None:
        return None, None, distance, direction
    reach = max(spot.radius_km / spot.km_per_pixel, 1)
    age = max(0, int((now - time).total_seconds() / 60))
    for minutes in range(age + FORECAST_MINUTES + 1):
        moved_x, moved_y = dx + speed[0] * minutes, dy + speed[1] * minutes
        if (np.hypot(moved_x, moved_y) <= reach).any():
            arrival = max(time + timedelta(minutes=minutes), now)
            return True, arrival, distance, direction
    return False, None, distance, direction


def paint(
    spot: Spot,
    radar: Image.Image,
    base: Image.Image | None,
    label: str,
    *,
    moved: tuple[float, float] | None = None,
) -> Image.Image | None:
    """Draw the radar over the map, with the watched circle in the middle.

    For a forecast, the rain is moved by this many radar pixels. Returns None when
    that needs rain from outside the radar picture.
    """
    left, top, across = spot.view(RADAR_ZOOM, radar.width)
    x, y = spot.pixel(RADAR_ZOOM)
    shift_x, shift_y = moved or (0, 0)
    left, top = x - left - PICTURE / 2 - shift_x, y - top - PICTURE / 2 - shift_y
    if min(left, top) < 0 or max(left, top) + PICTURE > across:
        return None

    width = PICTURE * MAP_SCALE
    canvas = Image.new("RGBA", (width, width), (232, 236, 239, 255))
    if base is not None:
        # Faded, so that the rain stands out
        canvas = Image.blend(base.convert("L").convert("RGBA"), canvas, 0.45)
    rain = radar.resize(
        (width, width),
        Image.Resampling.BILINEAR,
        box=(left, top, left + PICTURE, top + PICTURE),
    )
    # See-through, so that the map stays readable under the rain
    rain.putalpha(rain.getchannel("A").point(lambda alpha: alpha * 2 // 3))
    canvas.alpha_composite(rain)

    pen = ImageDraw.Draw(canvas)
    middle = width / 2
    reach = max(spot.radius_km / spot.km_per_pixel * MAP_SCALE, 5)
    for grow, color, line in ((1, "white", 5), (0, (200, 0, 60), 3)):
        edge = reach + grow
        box = (middle - edge, middle - edge, middle + edge, middle + edge)
        pen.ellipse(box, outline=color, width=line)

    bar = (20, 28, 38) if moved is None else (150, 70, 0)
    pen.rectangle((0, 0, width, 26), fill=bar)
    pen.text((8, 13), label, "white", ImageFont.load_default(15), anchor="lm")
    credit = "Weather data by RainViewer"
    if base is not None:
        credit += " | Map © OpenStreetMap contributors"
    pen.rectangle((0, width - 18, width, width), fill=(20, 28, 38))
    pen.text((8, width - 9), credit, "white", ImageFont.load_default(11), anchor="lm")
    return canvas.convert("RGB")


def draw(spot: Spot, radar: Image.Image, base: Image.Image | None, label: str) -> bytes:
    """Return the picture of the newest radar frame."""
    output = io.BytesIO()
    paint(spot, radar, base, label).save(output, "PNG", optimize=True)
    return output.getvalue()


def animate(
    spot: Spot,
    frames: list[tuple[str, Image.Image]],
    wide: Image.Image,
    speed: tuple[float, float] | None,
    base: Image.Image | None,
    forecast_labels: list[tuple[int, str]],
) -> bytes:
    """Return a GIF of the last radar frames, and the next hour if it is known.

    The labels of the forecast come with their minutes after the newest frame.
    """
    pictures = [paint(spot, radar, base, label) for label, radar in frames]
    # Time passes at the same pace in the radar and the forecast
    durations = [300] * len(frames)
    if speed is not None:
        for minutes, label in forecast_labels:
            moved = (speed[0] * minutes, speed[1] * minutes)
            if (picture := paint(spot, wide, base, label, moved=moved)) is None:
                break
            pictures.append(picture)
            durations.append(150)
    durations[-1] = 1000

    # One palette for all, so that the map doesn't flicker
    width, height = pictures[0].size
    sheet = Image.new("RGB", (width, height * len(pictures)))
    for number, picture in enumerate(pictures):
        sheet.paste(picture, (0, number * height))
    palette = sheet.resize((width // 2, sheet.height // 2)).quantize(128)
    first, *rest = (
        picture.quantize(palette=palette, dither=Image.Dither.NONE)
        for picture in pictures
    )
    output = io.BytesIO()
    first.save(
        output, "GIF", save_all=True, append_images=rest, duration=durations, loop=0
    )
    return output.getvalue()
