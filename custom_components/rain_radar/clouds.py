"""The cloud mask of the Meteosat satellite. No Home Assistant code here."""

from dataclasses import dataclass
from datetime import datetime
import io

import numpy as np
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
    # The server answers a very small size with a white picture, which means cloud
    "width": "128",
    "height": "128",
    "format": "image/png",
    "transparent": "true",
}


@dataclass(frozen=True)
class Clouds:
    """What the satellite saw at one location."""

    time: datetime
    cover: int  # percent of the sky


def cloud_cover(data: bytes) -> int | None:
    """Return the cloudy part in percent, or None where the satellite can't see.

    Clouds are white, clear land is green and clear water is blue. Anything else,
    such as grey or transparent, is not known. Raises OSError if it is no picture.
    """
    with Image.open(io.BytesIO(data)) as image:
        pixels = np.asarray(image.convert("RGBA")).astype(int)
    red, seen = pixels[..., 0], pixels[..., 3] > 250
    cloudy = seen & (pixels[..., :3].min(axis=-1) >= 215)
    clear = seen & (red < 100) & (pixels[..., 1:3].max(axis=-1) >= 140)
    known = cloudy.sum() + clear.sum()
    if known < red.size / 2:
        return None
    return round(100 * cloudy.sum() / known)
