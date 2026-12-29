"""Radar tile maths, colour decoding and drawing. No Home Assistant code here."""

from dataclasses import dataclass
from datetime import datetime, timedelta
import io
import itertools
import math

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFont, ImageOps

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

# Hills and buildings echo too. Unlike rain, they keep the same strength in the same
# place. On recorded rain this is true for almost no pixel.
FIXED_MINUTES = 25
FIXED_DB = 3
FIXED_MIN_PIXELS = 5
FIXED_SHARE = 0.3  # with this much of a patch fixed, its flickering edges are too

MAX_SPEED_KMH = 120
MAX_DISAGREEMENT_KMH = 25
FORECAST_MINUTES = 60
FORECAST_STEP = 5
DIRECTIONS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")

DBZ_BY_COLOR = {tuple(bytes.fromhex(k)): dbz for k, dbz in UNIVERSAL_BLUE.items()}

type Tile = tuple[int, int]

# Rainbow gives the reflectivity as a number. These are the colours of the radar for it.
_KNOWN = sorted((dbz, tuple(bytes.fromhex(k))) for k, dbz in UNIVERSAL_BLUE.items())
COLOR_BY_DBZ = {
    dbz: max((known for known in _KNOWN if known[0] <= dbz), default=(0, (0, 0, 0, 0)))[
        1
    ]
    for dbz in range(-32, 96)
}

# The colour bar under the pictures: where each colour starts in dBZ, and a word
LEGEND = (
    (15, "drizzle"),
    (20, "light"),
    (25, "light"),
    (30, "moderate"),
    (35, "moderate"),
    (40, "heavy"),
    (45, "heavy"),
    (50, "heavy"),
    (55, "hail"),
)
LEGEND_HEIGHT = 48
RAIN_OPACITY = 0.72

# The forecast of Rainbow starts from its own view of the rain now. Where that misses
# most of the rain on the radar, the forecast is about the wrong rain.
MATCH_RINGS_KM = (10, 50)
MATCH_MIN_SHARE = 0.01  # below this it is one small shower, or noise
MATCH_MIN_PIXELS = 20
MATCH_SEEN = 1 / 3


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


RAINBOW = "Rainbow"
ESTIMATE = "estimate"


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
    forecast_from: str  # RAINBOW or ESTIMATE
    ignored_pixels: int  # that echo, but never change
    picture: bytes
    animation: bytes


def decode(data: bytes) -> Image.Image:
    """Open a downloaded tile. Raises OSError if it is not a picture."""
    with Image.open(io.BytesIO(data)) as image:
        return image.convert("RGBA")


def decode_reflectivity(data: bytes) -> Image.Image:
    """Open a tile with dBZ values, and draw it in the colours of the radar.

    The value is in red, 32 too high. Its top bit is snow. Transparent is no data.
    """
    pixels = np.asarray(decode(data))
    colors = np.array(
        [COLOR_BY_DBZ[(value & 127) - 32] for value in range(256)], dtype=np.uint8
    )
    drawn = colors[pixels[..., 0]]
    drawn[pixels[..., 3] == 0] = 0
    return Image.fromarray(drawn, "RGBA")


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


def intensity_at(
    spot: Spot, radar: Image.Image, ignored: np.ndarray | None = None
) -> float:
    """Strongest rain, in mm/h, inside the circle around a location."""
    left, top, width = spot.view(RADAR_ZOOM, VIEW)
    x, y = spot.pixel(RADAR_ZOOM)
    x, y = x - left, y - top
    reach = spot.radius_km / spot.km_per_pixel
    home = (int(x), int(y))
    span = range(width)
    return max(
        0.0
        if ignored is not None and ignored[py, px]
        else rain_rate(radar.getpixel((px, py)))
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


def hide_weak(radar: Image.Image, minimum: float) -> Image.Image:
    """Leave out what is too weak to count as rain, so the picture says the same."""
    pixels = np.array(radar)
    pixels[rain_map(radar) < minimum] = 0
    return Image.fromarray(pixels, "RGBA")


def distances_km(spot: Spot, across: int = VIEW) -> np.ndarray:
    """Return how far each radar pixel is from the location."""
    left, top, width = spot.view(RADAR_ZOOM, across)
    x, y = spot.pixel(RADAR_ZOOM)
    steps = np.arange(width) + 0.5
    return np.hypot(steps[None, :] - (x - left), steps[:, None] - (y - top)) * (
        spot.km_per_pixel
    )


def sees_the_same(spot: Spot, radar: np.ndarray, other: np.ndarray) -> bool:
    """Tell if another view of the rain now has most of what the radar shows."""
    away = distances_km(spot)
    for ring in MATCH_RINGS_KM:
        near = away <= ring
        rain = radar[near] >= spot.min_intensity
        share = rain.mean()
        seen = (other[near] >= spot.min_intensity).mean()
        if share < MATCH_MIN_SHARE or rain.sum() < MATCH_MIN_PIXELS:
            continue
        if seen < share * MATCH_SEEN:
            return False
    return True


def first_rain(
    spot: Spot, steps: list[tuple[datetime, np.ndarray]], now: datetime
) -> datetime | None:
    """Return when a forecast has rain here, within the hour.

    The steps are far apart, so this looks between them where the limit is reached.
    """
    here = distances_km(spot) <= max(spot.radius_km, spot.km_per_pixel)
    last = now + timedelta(minutes=FORECAST_MINUTES)
    before: tuple[datetime, float] | None = None
    for time, rain in steps:
        strongest = float(rain[here].max())
        if time >= now and strongest >= spot.min_intensity:
            if before is not None and before[1] < spot.min_intensity:
                part = (spot.min_intensity - before[1]) / (strongest - before[1])
                time = before[0] + (time - before[0]) * part
            return max(time, now) if time <= last else None
        before = (time, strongest)
    return None


def fixed_echoes(
    frames: list[tuple[datetime, np.ndarray]], minimum: float
) -> np.ndarray:
    """Mark the pixels that show rain, but behave like a hill or a building."""
    rain = np.stack([image for _, image in frames])
    minutes = (frames[-1][0] - frames[0][0]).total_seconds() / 60
    if len(frames) < 3 or minutes < FIXED_MINUTES:
        return np.zeros(rain.shape[1:], bool)
    # The same step in dB is the same factor in mm/h
    factor = 10 ** (FIXED_DB / 10 / 1.6) + 1e-6
    low, high = rain.min(axis=0), rain.max(axis=0)
    fixed = (low >= minimum) & (high <= low * factor)
    if fixed.sum() < FIXED_MIN_PIXELS:
        return np.zeros_like(fixed)
    return fixed | whole_patches(rain[-1] >= minimum, fixed)


def whole_patches(wet: np.ndarray, fixed: np.ndarray) -> np.ndarray:
    """Mark the patches of rain that are fixed for a good part."""
    marked = np.zeros_like(wet)
    todo = {(int(y), int(x)) for y, x in zip(*np.nonzero(wet), strict=True)}
    for start in zip(*np.nonzero(wet & fixed), strict=True):
        if (start := (int(start[0]), int(start[1]))) not in todo:
            continue
        todo.remove(start)
        patch, waiting = [], [start]
        while waiting:
            y, x = waiting.pop()
            patch.append((y, x))
            for near in itertools.product(range(y - 1, y + 2), range(x - 1, x + 2)):
                if near in todo:
                    todo.remove(near)
                    waiting.append(near)
        places = tuple(zip(*patch, strict=True))
        if fixed[places].mean() >= FIXED_SHARE:
            marked[places] = True
    return marked


def without(radar: Image.Image, mask: np.ndarray) -> Image.Image:
    """Empty the marked pixels. The picture can be wider than the mask."""
    pixels = np.array(radar)
    edge = (pixels.shape[0] - mask.shape[0]) // 2
    pixels[edge : edge + mask.shape[0], edge : edge + mask.shape[1]][mask] = 0
    return Image.fromarray(pixels, "RGBA")


def with_neighbours(mask: np.ndarray) -> np.ndarray:
    """Add the pixels next to the marked ones."""
    padded = np.pad(mask, 1)
    height, width = mask.shape
    return np.any(
        [padded[y : y + height, x : x + width] for y in range(3) for x in range(3)],
        axis=0,
    )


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
    for (time_a, older), (time_b, newer) in itertools.pairwise(frames):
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


def pale(base: Image.Image) -> Image.Image:
    """Return the map in light grey, with its names still dark."""
    grey = ImageEnhance.Brightness(ImageOps.grayscale(base)).enhance(1.15)
    return ImageOps.colorize(grey, black=(40, 40, 40), white=(252, 252, 252))


def legend(credit: str) -> Image.Image:
    """Return the colour bar with its words, and who made the data."""
    width = PICTURE * MAP_SCALE
    panel = Image.new("RGB", (width, LEGEND_HEIGHT), (250, 250, 250))
    pen = ImageDraw.Draw(panel)
    font = ImageFont.load_default(12)
    part = (width - 16) / len(LEGEND)
    words: dict[str, list[float]] = {}
    for number, (dbz, word) in enumerate(LEGEND):
        left = 8 + number * part
        pen.rectangle((left, 5, left + part - 1, 14), fill=on_map(COLOR_BY_DBZ[dbz]))
        words.setdefault(word, []).append(left + part / 2)
    for word, places in words.items():
        middle = (places[0] + places[-1]) / 2
        pen.text((middle, 23), word, (60, 60, 60), font, anchor="mm")
    pen.text((8, 39), credit, (90, 90, 90), ImageFont.load_default(11), anchor="lm")
    return panel


def on_map(color: tuple[int, ...]) -> tuple[int, ...]:
    """Return how a radar colour looks over an empty part of the map."""
    return tuple(
        round(value * RAIN_OPACITY + 255 * (1 - RAIN_OPACITY)) for value in color[:3]
    )


def paint(
    spot: Spot,
    radar: Image.Image,
    base: Image.Image | None,
    label: str,
    *,
    moved: tuple[float, float] = (0, 0),
    forecast: bool = False,
    progress: float | None = None,
    credit: str = "RainViewer",
) -> Image.Image | None:
    """Draw the radar and the map, with the watched circle in the middle.

    The rain can be moved by a number of radar pixels. Returns None when that needs
    rain from outside the radar picture.
    """
    left, top, across = spot.view(RADAR_ZOOM, radar.width)
    x, y = spot.pixel(RADAR_ZOOM)
    left, top = x - left - PICTURE / 2 - moved[0], y - top - PICTURE / 2 - moved[1]
    if min(left, top) < 0 or max(left, top) + PICTURE > across:
        return None

    width = PICTURE * MAP_SCALE
    rain = radar.resize(
        (width, width),
        Image.Resampling.BILINEAR,
        box=(left, top, left + PICTURE, top + PICTURE),
    )
    rain.putalpha(rain.getchannel("A").point(lambda alpha: alpha * RAIN_OPACITY))
    canvas = Image.new("RGBA", (width, width), "white")
    canvas.alpha_composite(rain)
    canvas = canvas.convert("RGB")
    if base is not None:
        # The map goes over the rain like ink on glass, so its names stay readable
        canvas = ImageChops.multiply(canvas, pale(base))

    pen = ImageDraw.Draw(canvas)
    middle = width / 2
    reach = max(spot.radius_km / spot.km_per_pixel * MAP_SCALE, 5)
    for grow, color, line in ((1, "white", 6), (0, (200, 0, 60), 3)):
        edge = reach + grow
        box = (middle - edge, middle - edge, middle + edge, middle + edge)
        pen.ellipse(box, outline=color, width=line)

    pen.rectangle((0, 0, width, 26), fill=(150, 70, 0) if forecast else (20, 28, 38))
    pen.text((8, 13), label, "white", ImageFont.load_default(15), anchor="lm")
    if progress is not None:
        pen.rectangle((0, 26, width * progress, 28), fill=(216, 90, 48))
    if base is not None:
        credit += " · Map © OpenStreetMap contributors"
    picture = Image.new("RGB", (width, width + LEGEND_HEIGHT))
    picture.paste(canvas, (0, 0))
    picture.paste(legend(credit), (0, width))
    return picture


def draw(spot: Spot, radar: Image.Image, base: Image.Image | None, label: str) -> bytes:
    """Return the picture of the newest radar frame."""
    output = io.BytesIO()
    paint(spot, hide_weak(radar, spot.min_intensity), base, label).save(
        output, "PNG", optimize=True
    )
    return output.getvalue()


@dataclass(frozen=True)
class Scene:
    """One moment of the animation."""

    label: str
    radar: Image.Image
    milliseconds: int
    moved: tuple[float, float] = (0, 0)
    forecast: bool = False


def animate(
    spot: Spot, scenes: list[Scene], base: Image.Image | None, credit: str
) -> bytes:
    """Return the scenes as a GIF."""
    clean = {
        id(scene.radar): hide_weak(scene.radar, spot.min_intensity) for scene in scenes
    }
    pictures, durations = [], []
    for number, scene in enumerate(scenes, 1):
        picture = paint(
            spot,
            clean[id(scene.radar)],
            base,
            scene.label,
            moved=scene.moved,
            forecast=scene.forecast,
            progress=number / len(scenes),
            credit=credit,
        )
        if picture is None:
            break
        pictures.append(picture)
        durations.append(scene.milliseconds)
    durations[-1] = 1500

    # One palette for all, so that the map doesn't flicker. The radar colours get their
    # own places in it, or the rare ones would turn into something else.
    width, height = pictures[0].size
    sheet = Image.new("RGB", (width, height * len(pictures)))
    for number, picture in enumerate(pictures):
        sheet.paste(picture, (0, number * height))
    own = [value for dbz, _ in LEGEND for value in on_map(COLOR_BY_DBZ[dbz])]
    common = sheet.resize((width // 2, sheet.height // 2), Image.Resampling.NEAREST)
    room = 256 - len(LEGEND)
    colors = common.quantize(room, Image.Quantize.MEDIANCUT).getpalette()[: room * 3]
    palette = Image.new("P", (1, 1))
    palette.putpalette(colors + own)
    first, *rest = (
        picture.quantize(palette=palette, dither=Image.Dither.NONE)
        for picture in pictures
    )
    output = io.BytesIO()
    first.save(
        output, "GIF", save_all=True, append_images=rest, duration=durations, loop=0
    )
    return output.getvalue()
