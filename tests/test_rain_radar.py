"""Tests for Rain Radar."""

from datetime import timedelta
import io
import re

from PIL import Image
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.rain_radar.const import DOMAIN
from custom_components.rain_radar.radar import UnknownColorError, rain_rate
from homeassistant.components.image import async_get_image
from homeassistant.config_entries import ConfigSubentry
from homeassistant.util import dt as dt_util

from .conftest import HEAVY, HOME, LIGHT, blob

RAINING = "binary_sensor.home_raining"
INTENSITY = "sensor.home_rain_intensity"
ARRIVAL = "sensor.home_rain_expected_at"


def form(name="Home", where=HOME, radius=2000, minimum=0.5):
    """Return a filled-in form."""
    return {
        "name": name,
        "location": {"latitude": where[0], "longitude": where[1], "radius": radius},
        "min_intensity": minimum,
    }


async def setup(hass, **kwargs):
    """Set up the integration the way a person would."""
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert flow["type"] == "form"
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], form(**kwargs)
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    return result["result"]


async def later(hass, freezer, **kwargs):
    """Let time pass."""
    freezer.tick(timedelta(**kwargs))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize(
    ("color", "rate"),
    [((0, 0, 0, 0), 0), (LIGHT, 0.65), (HEAVY, 23.7), ((255, 255, 255, 255), 99.9)],
)
def test_rain_rate(color, rate):
    assert rain_rate(color) == pytest.approx(rate, rel=0.01)


def test_unknown_color():
    with pytest.raises(UnknownColorError):
        rain_rate((1, 2, 3, 255))


async def test_dry(hass, radar):
    radar.serve((dt_util.utcnow(), []))
    await setup(hass)
    assert hass.states.get(RAINING).state == "off"
    assert float(hass.states.get(INTENSITY).state) == 0


async def test_raining(hass, radar):
    radar.serve((dt_util.utcnow(), [(*HOME, HEAVY)]))
    await setup(hass)
    assert hass.states.get(RAINING).state == "on"
    assert float(hass.states.get(INTENSITY).state) == 23.7
    image = await async_get_image(hass, "image.home_radar")
    with Image.open(io.BytesIO(image.content)) as picture:
        assert picture.size == (512, 512)


async def test_light_rain_below_minimum_is_dry(hass, radar):
    radar.serve((dt_util.utcnow(), [(*HOME, LIGHT)]))
    await setup(hass, minimum=1)
    assert hass.states.get(RAINING).state == "off"
    assert float(hass.states.get(INTENSITY).state) == 0.6


@pytest.mark.parametrize(("radius", "state"), [(2000, "off"), (8000, "on")])
async def test_radius(hass, radar, radius, state):
    """Rain about 5.5 km north only counts with a large enough circle."""
    radar.serve((dt_util.utcnow(), [(HOME[0] + 0.05, HOME[1], HEAVY)]))
    await setup(hass, radius=radius)
    assert hass.states.get(RAINING).state == state


async def test_failed_download_is_unavailable_not_dry(hass, radar, freezer):
    time = dt_util.utcnow()
    radar.serve((time, None))
    await setup(hass)
    assert hass.states.get(RAINING).state == "unavailable"

    radar.serve((time, [(*HOME, HEAVY)]))  # same frame, now downloadable
    await later(hass, freezer, minutes=6)
    assert hass.states.get(RAINING).state == "on"


async def test_unknown_color_is_unavailable(hass, radar):
    radar.serve((dt_util.utcnow(), [(*HOME, (1, 2, 3, 255))]))
    await setup(hass)
    assert hass.states.get(RAINING).state == "unavailable"


async def test_keeps_last_frame_until_too_old(hass, radar, freezer, aioclient_mock):
    time = dt_util.utcnow()
    rain = [(*HOME, HEAVY)]
    radar.serve((time, rain))
    await setup(hass)
    radar.serve((time, rain), (time + timedelta(minutes=10), None))
    await later(hass, freezer, minutes=11)
    assert hass.states.get(RAINING).state == "on"

    aioclient_mock.clear_requests()
    aioclient_mock.get(re.compile(".*"), status=500)  # nothing works any more
    await later(hass, freezer, minutes=20)
    assert hass.states.get(RAINING).state == "on"
    await later(hass, freezer, minutes=15)
    assert hass.states.get(RAINING).state == "unavailable"


def moving(now, *kilometers):
    """Return frames of rain at these distances east of home, 10 minutes apart."""
    first = now - timedelta(minutes=10 * (len(kilometers) - 1))
    return [
        (first + timedelta(minutes=10 * i), blob(east, 0))
        for i, east in enumerate(kilometers)
    ]


async def test_approaching(hass, radar):
    """Rain 30 km away, coming at 36 km/h. Its edge is 22 km away."""
    now = dt_util.utcnow()
    radar.serve(*moving(now, 48, 42, 36, 30))
    await setup(hass)
    assert hass.states.get(RAINING).state == "off"
    assert hass.states.get("binary_sensor.home_rain_approaching").state == "on"
    arrival = dt_util.parse_datetime(hass.states.get(ARRIVAL).state)
    minutes = (arrival - now).total_seconds() / 60
    assert minutes == pytest.approx(33, abs=5)
    nearest = hass.states.get("sensor.home_nearest_rain")
    assert float(nearest.state) == pytest.approx(22, abs=2)
    assert nearest.attributes["direction"] == "E"


async def test_leaving(hass, radar):
    radar.serve(*moving(dt_util.utcnow(), 18, 24, 30, 36))
    await setup(hass)
    assert hass.states.get("binary_sensor.home_rain_approaching").state == "off"
    assert hass.states.get(ARRIVAL).state == "unknown"


async def test_movement_unclear(hass, radar):
    """With one frame there is no telling where the rain goes."""
    radar.serve(*moving(dt_util.utcnow(), 30))
    await setup(hass)
    assert hass.states.get("binary_sensor.home_rain_approaching").state == "unknown"
    assert float(hass.states.get("sensor.home_nearest_rain").state) > 0


async def test_no_rain_nearby(hass, radar):
    radar.serve((dt_util.utcnow(), []))
    await setup(hass)
    assert hass.states.get("binary_sensor.home_rain_approaching").state == "off"
    assert hass.states.get("sensor.home_nearest_rain").state == "unknown"


async def test_clouds(hass, radar):
    radar.serve((dt_util.utcnow(), []), clouds={"current": {"cloud_cover": 83}})
    await setup(hass)
    assert hass.states.get("sensor.home_cloud_cover").state == "83.0"


async def test_clouds_failing_leaves_the_rain_alone(hass, radar):
    radar.serve((dt_util.utcnow(), []))
    await setup(hass)
    assert hass.states.get("sensor.home_cloud_cover").state == "unavailable"
    assert hass.states.get(RAINING).state == "off"


async def test_never_over_the_request_limit(hass, radar, aioclient_mock):
    """Many locations all over the world still stay under the limit."""
    now = dt_util.utcnow()
    radar.serve(*((now - timedelta(minutes=10 * i), []) for i in range(4)))
    entry = await setup(hass)
    for number in range(20):
        hass.config_entries.async_add_subentry(
            entry,
            ConfigSubentry(
                subentry_type="location",
                title=f"Place {number}",
                unique_id=None,
                data={
                    "latitude": number * 2.9,
                    "longitude": number * 11.3,
                    "radius": 2000,
                    "min_intensity": 0.5,
                },
            ),
        )
    await hass.async_block_till_done()
    aioclient_mock.mock_calls.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    radar_calls = [c for c in aioclient_mock.mock_calls if "rainviewer" in str(c[1])]
    assert len(radar_calls) == 41  # the list of frames, and 40 tiles


async def test_second_location_shares_the_download(hass, radar, aioclient_mock):
    radar.serve((dt_util.utcnow(), [(*HOME, HEAVY)]))
    entry = await setup(hass)
    aioclient_mock.mock_calls.clear()

    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "location"), context={"source": "user"}
    )
    result = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], form("Away", (HOME[0] - 0.1, HOME[1] + 0.1))
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()

    assert hass.states.get(RAINING).state == "on"
    assert hass.states.get("binary_sensor.away_raining").state == "off"
    radar_calls = [c for c in aioclient_mock.mock_calls if "/v2/radar/" in str(c[1])]
    assert len(radar_calls) == 1


async def test_change_location(hass, radar):
    radar.serve((dt_util.utcnow(), [(*HOME, LIGHT)]))
    entry = await setup(hass, minimum=5)
    assert hass.states.get(RAINING).state == "off"
    subentry_id = next(iter(entry.subentries))
    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "location"),
        context={"source": "reconfigure", "subentry_id": subentry_id},
    )
    assert flow["type"] == "form"
    result = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], form(minimum=0.5)
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert hass.states.get(RAINING).state == "on"


async def test_only_one_entry_and_unload(hass, radar):
    radar.serve((dt_util.utcnow(), []))
    entry = await setup(hass)
    again = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert again["type"] == "abort"
    assert await hass.config_entries.async_unload(entry.entry_id)
