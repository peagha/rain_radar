"""The cloud mask of the Meteosat satellite. No Home Assistant code here."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import io

from PIL import Image

CLOUDS_URL = "https://view.eumetsat.int/geoserver/wms"
CLOUDS_ABOUT_URL = "https://view.eumetsat.int/geoserver/msg_fes/clm/ows"
CLOUDS_ABOUT = {"service": "WMS", "version": "1.3.0", "request": "GetCapabilities"}
CLOUDS_IMAGE = {
    "service": "WMS",
    "version": "1.3.0",
    "request": "GetMap",
    "layers": "msg_fes:clm",
    "styles": "",
    "crs": "EPSG:4326",
    "width": "30",
    "height": "30",
    "format": "image/png",
}

CLOUD = (255, 255, 255)
CLEAR = {(0, 192, 0), (0, 0, 255)}  # over land, over water


@dataclass(frozen=True)
class Clouds:
    """What the satellite saw at one location."""

    time: datetime
    cover: int  # percent of the sky


def cloud_cover(data: bytes) -> int | None:
    """Return the cloudy part in percent, or None where the satellite can't see.

    Raises OSError if it is not a picture.
    """
    with Image.open(io.BytesIO(data)) as image:
        pixels = image.convert("RGBA")
    colors = Counter(
        {color[:3]: count for count, color in pixels.getcolors() if color[3] == 255}
    )
    cloudy = colors[CLOUD]
    known = cloudy + sum(colors[color] for color in CLEAR)
    if known < pixels.width * pixels.height / 2:
        return None
    return round(100 * cloudy / known)
