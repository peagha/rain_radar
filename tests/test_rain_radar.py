"""Tests for Rain Radar."""

from datetime import timedelta
import io
import json
import re

import numpy as np
from PIL import Image
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.rain_radar.clouds import cloud_cover
from custom_components.rain_radar.const import DOMAIN
from custom_components.rain_radar.echoes import Echoes
from custom_components.rain_radar.radar import (
    UnknownColorError,
    decode_reflectivity,
    describe_movement,
    hide_weak,
    rain_rate,
)
from custom_components.rain_radar.rainbow import SNAPSHOT_URL, Rainbow
from homeassistant.components.image import async_get_image
from homeassistant.config_entries import ConfigSubentry
from homeassistant.exceptions import ServiceValidationError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from .conftest import HEAVY, HOME, LIGHT, NOWCASTS, blob, png

PARK = (HOME[0] - 0.2, HOME[1] + 0.2)
ZONES = {
    "zone": {"name": "Park", "latitude": PARK[0], "longitude": PARK[1], "radius": 100}
}
RAINING = "binary_sensor.home_raining"
INTENSITY = "sensor.home_rain_intensity"
ARRIVAL = "sensor.home_rain_expected_at"


def form(name="Away", where=HOME, radius=2000, minimum=0.5):
    """Return a filled-in map form."""
    return {
        "name": name,
        "location": {"latitude": where[0], "longitude": where[1], "radius": radius},
        "min_intensity": minimum,
    }


async def setup(hass, *, radius=2000, minimum=0.5, zones=("zone.home",)):
    """Set up the integration the way a person would."""
    hass.config.latitude, hass.config.longitude = HOME
    hass.config.location_name = "Home"
    assert await async_setup_component(hass, "zone", ZONES)
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert flow["type"] == "form"
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {"zone": list(zones), "radius": radius / 1000, "min_intensity": minimum},
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    return result["result"]


async def add(hass, entry, kind, user_input):
    """Add a location the way a person would."""
    flows = hass.config_entries.subentries
    flow = await flows.async_init(
        (entry.entry_id, "location"), context={"source": "user"}
    )
    if flow["type"] == "menu":
        flow = await flows.async_configure(flow["flow_id"], {"next_step_id": kind})
    assert flow["step_id"] == kind
    result = await flows.async_configure(flow["flow_id"], user_input)
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()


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
        assert picture.size == (512, 560)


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


def sky(cloudy, rest=(0, 192, 0)):
    """Return a satellite image with this many cloudy rows out of 30."""
    image = Image.new("RGB", (30, 30), rest)
    image.paste((255, 255, 255), (0, 0, 30, cloudy))
    return image


@pytest.mark.parametrize(
    ("image", "state"),
    [
        (sky(30), "100"),
        (sky(12), "40"),
        (sky(12, (0, 0, 255)), "40"),
        (sky(0), "0"),
        (sky(0, (174, 174, 174)), "unavailable"),
        (sky(0, (0, 0, 0)), "unavailable"),  # outside what the satellite sees
    ],
)
async def test_clouds(hass, radar, image, state):
    now = dt_util.utcnow()
    radar.serve((now, []), clouds=(now - timedelta(minutes=25), image))
    await setup(hass)
    assert hass.states.get("sensor.home_cloud_cover").state == state


def test_clouds_with_smooth_edges_and_noise():
    """The server smooths and compresses, which gives hundreds of colours."""
    image = sky(12).resize((128, 128), Image.Resampling.BICUBIC)
    output = io.BytesIO()
    image.save(output, "JPEG", quality=70)
    assert image.getcolors(256) is None or len(image.getcolors()) > 3
    assert cloud_cover(output.getvalue()) == pytest.approx(40, abs=2)


@pytest.mark.parametrize(
    ("speed", "text"),
    [
        (None, "movement unclear"),
        ((0.03, 0.02), "rain hardly moving"),
        ((0.5, 0), "rain moving E at 30 km/h"),
        ((0, 0.5), "rain moving S at 30 km/h"),
    ],
)
def test_describe_movement(speed, text):
    assert describe_movement(speed, 1) == text


async def test_old_clouds_are_unavailable(hass, radar):
    now = dt_util.utcnow()
    radar.serve((now, []), clouds=(now - timedelta(hours=2), sky(30)))
    await setup(hass)
    assert hass.states.get("sensor.home_cloud_cover").state == "unavailable"


async def test_clouds_are_read_once_per_image(hass, radar, freezer, aioclient_mock):
    now = dt_util.utcnow()
    radar.serve((now, []), clouds=(now - timedelta(minutes=20), sky(30)))
    await setup(hass)
    aioclient_mock.mock_calls.clear()
    await later(hass, freezer, minutes=11)
    calls = [str(call[1]) for call in aioclient_mock.mock_calls]
    assert sum("msg_fes/clm/ows" in call for call in calls) == 1
    assert not any("geoserver/wms" in call for call in calls)
    assert hass.states.get("sensor.home_cloud_cover").state == "100"


async def test_new_frame_shows_within_minutes(hass, radar, freezer):
    now = dt_util.utcnow()
    radar.serve((now, []))
    entry = await setup(hass)
    before = next(iter(entry.runtime_data.data.values()))

    await later(hass, freezer, minutes=3)
    unchanged = next(iter(entry.runtime_data.data.values()))
    assert unchanged.animation is before.animation  # not drawn again

    radar.serve((now, []), (now + timedelta(minutes=5), [(*HOME, HEAVY)]))
    await later(hass, freezer, minutes=3)
    assert hass.states.get(RAINING).state == "on"


async def frames_of(hass):
    """Return how many frames the animation has, and its last one."""
    image = await async_get_image(hass, "image.home_radar_forecast")
    assert image.content_type == "image/gif"
    with Image.open(io.BytesIO(image.content)) as animation:
        animation.seek(animation.n_frames - 1)
        return animation.n_frames, animation.convert("RGB")


def is_rain(color):
    """Tell the red of heavy rain from the map and the circle."""
    red, green, blue = color
    return red > 200 and 60 < green < 160 and blue < 130


async def test_animation_moves_the_rain_here(hass, radar):
    """Rain 36 km away at 36 km/h is overhead in the last frame, an hour later."""
    radar.serve(*moving(dt_util.utcnow(), 54, 48, 42, 36))
    await setup(hass)
    count, last = await frames_of(hass)
    assert count == 4 + 12
    assert last.size == (512, 560)
    assert is_rain(last.getpixel((256, 256)))
    assert not is_rain(last.getpixel((480, 256)))


async def test_animation_without_a_forecast(hass, radar):
    """When the movement is unclear, only the real radar is shown."""
    now = dt_util.utcnow()
    radar.serve((now - timedelta(minutes=10), blob(30, 0)), (now, blob(24, 0)))
    await setup(hass)
    count, _ = await frames_of(hass)
    assert count == 2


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
    tiles = [c for c in radar_calls if "/v2/radar/" in str(c[1])]
    assert len(tiles) == 40


async def test_second_location_shares_the_download(hass, radar, aioclient_mock):
    radar.serve((dt_util.utcnow(), [(*HOME, HEAVY)]))
    entry = await setup(hass)
    aioclient_mock.mock_calls.clear()

    await add(hass, entry, "map", form("Away", (HOME[0] - 0.1, HOME[1] + 0.1)))

    assert hass.states.get(RAINING).state == "on"
    assert hass.states.get("binary_sensor.away_raining").state == "off"
    radar_calls = [c for c in aioclient_mock.mock_calls if "/v2/radar/" in str(c[1])]
    # One image, and three more for the rain that can come from further away
    assert len(radar_calls) == 4


async def change(hass, entry, title, user_input):
    """Change a location the way a person would."""
    subentry = next(s for s in entry.subentries.values() if s.title == title)
    flow = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "location"),
        context={"source": "reconfigure", "subentry_id": subentry.subentry_id},
    )
    assert flow["type"] == "form"
    result = await hass.config_entries.subentries.async_configure(
        flow["flow_id"], user_input
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()


async def test_change_zone_settings(hass, radar):
    radar.serve((dt_util.utcnow(), [(*HOME, LIGHT)]))
    entry = await setup(hass, minimum=5)
    assert hass.states.get(RAINING).state == "off"
    await change(hass, entry, "Home", {"radius": 3, "min_intensity": 0.5})
    assert hass.states.get(RAINING).state == "on"
    (subentry,) = entry.subentries.values()
    assert subentry.data["radius"] == 3000
    assert subentry.data["zone"] == "zone.home"


async def test_change_point_on_the_map(hass, radar):
    radar.serve((dt_util.utcnow(), [(*HOME, HEAVY)]))
    entry = await setup(hass)
    await add(hass, entry, "map", form(where=PARK))
    assert hass.states.get("binary_sensor.away_raining").state == "off"
    await change(hass, entry, "Away", form(where=HOME))
    assert hass.states.get("binary_sensor.away_raining").state == "on"


async def test_all_zones_are_suggested(hass, radar):
    radar.serve((dt_util.utcnow(), []))
    assert await async_setup_component(hass, "zone", ZONES)
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    suggested = flow["data_schema"]({})["zone"]
    assert set(suggested) == {"zone.home", "zone.park"}


async def test_several_zones(hass, radar):
    radar.serve((dt_util.utcnow(), [(*PARK, HEAVY)]))
    await setup(hass, zones=["zone.home", "zone.park"])
    assert hass.states.get(RAINING).state == "off"
    assert hass.states.get("binary_sensor.park_raining").state == "on"


async def test_ignoring_a_zone_sticks(hass, radar):
    """A removed zone stays away after a restart, and can be added again."""
    radar.serve((dt_util.utcnow(), []))
    entry = await setup(hass, zones=["zone.home", "zone.park"])
    park = next(s for s in entry.subentries.values() if s.title == "Park")
    hass.config_entries.async_remove_subentry(entry, park.subentry_id)
    await hass.async_block_till_done()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.park_raining") is None
    assert hass.states.get(RAINING).state == "off"

    await add(
        hass, entry, "zone", {"zone": "zone.park", "radius": 2, "min_intensity": 0.5}
    )
    assert hass.states.get("binary_sensor.park_raining").state == "off"


async def test_add_zone_later(hass, radar):
    radar.serve((dt_util.utcnow(), [(*PARK, HEAVY)]))
    entry = await setup(hass)
    await add(
        hass, entry, "zone", {"zone": "zone.park", "radius": 2, "min_intensity": 0.5}
    )
    assert hass.states.get("binary_sensor.park_raining").state == "on"


async def test_follows_a_zone_that_moves_and_survives_its_removal(hass, radar):
    radar.serve((dt_util.utcnow(), [(*HOME, HEAVY)]))
    await setup(hass, zones=["zone.park"])
    assert hass.states.get("binary_sensor.park_raining").state == "off"

    zone = hass.states.get("zone.park")
    place = {"latitude": HOME[0], "longitude": HOME[1]}
    hass.states.async_set("zone.park", zone.state, {**zone.attributes, **place})
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.park_raining").state == "on"

    hass.states.async_remove("zone.park")
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.park_raining").state == "on"


async def test_no_zones(hass, radar):
    radar.serve((dt_util.utcnow(), [(*HOME, HEAVY)]))
    entry = await setup(hass, zones=[])
    await add(hass, entry, "map", form())
    assert hass.states.get("binary_sensor.away_raining").state == "on"


async def test_only_one_entry_and_unload(hass, radar):
    radar.serve((dt_util.utcnow(), []))
    entry = await setup(hass)
    again = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert again["type"] == "abort"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def refresh(hass):
    """Run the refresh action."""
    return await hass.services.async_call(
        DOMAIN, "refresh", blocking=True, return_response=True
    )


async def test_refresh_gets_new_data(hass, radar):
    now = dt_util.utcnow()
    radar.serve((now - timedelta(minutes=10), []))
    await setup(hass)
    assert hass.states.get(RAINING).state == "off"

    radar.serve(
        (now - timedelta(minutes=10), []),
        (now, [(*HOME, HEAVY)]),
        clouds=(now - timedelta(minutes=25), sky(30)),
    )
    answer = await refresh(hass)
    assert hass.states.get(RAINING).state == "on"
    assert answer["radar"]["ok"] is True
    assert len(answer["radar"]["frames"]) == 2
    assert answer["radar"]["frames"][0].endswith("(0 min ago)")
    assert answer["radar"]["problems"] == []
    assert answer["satellite"] == {"ok": True, "error": None, "problems": []}
    (home,) = answer["locations"]
    assert home["name"] == "Home"
    assert home["radar"]["raining"] is True
    assert home["radar"]["intensity_mm_h"] == 23.7
    assert home["clouds"]["cover_percent"] == 100
    json.dumps(answer)
    assert str(HOME[0])[:6] not in str(answer)


async def test_refresh_button(hass, radar):
    now = dt_util.utcnow()
    radar.serve((now, None))
    await setup(hass, zones=["zone.home", "zone.park"])
    assert hass.states.get(RAINING).state == "unavailable"
    assert len(hass.states.async_entity_ids("button")) == 1

    radar.serve((now, [(*HOME, HEAVY)]), clouds=(now, sky(30)))
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.rain_radar_refresh"}, blocking=True
    )
    assert hass.states.get(RAINING).state == "on"
    assert hass.states.get("sensor.home_cloud_cover").state == "100"


async def test_refresh_shows_problems(hass, radar):
    now = dt_util.utcnow()
    radar.serve((now, None))
    await setup(hass)
    answer = await refresh(hass)
    assert "tilecache.rainviewer.com: 503" in answer["radar"]["problems"]
    assert answer["satellite"]["ok"] is False
    assert "EUMETSAT" in answer["satellite"]["error"]
    assert answer["locations"] == [
        {
            "name": "Home",
            "covered_by_radar": True,
            "radar": None,
            "rainbow": None,
            "clouds": None,
        }
    ]


async def test_refresh_shows_a_satellite_that_cannot_see(hass, radar):
    now = dt_util.utcnow()
    radar.serve((now, []), clouds=(now, sky(0, (0, 0, 0))))
    await setup(hass)
    answer = await refresh(hass)
    assert answer["satellite"]["problems"]
    assert answer["locations"][0]["clouds"] is None


async def test_refresh_shows_the_speed(hass, radar):
    radar.serve(*moving(dt_util.utcnow(), 48, 42, 36, 30))
    await setup(hass)
    (home,) = (await refresh(hass))["locations"]
    assert home["radar"]["approaching"] is True
    assert home["radar"]["rain_speed_km_h"] == pytest.approx(36, abs=4)


async def test_refresh_when_not_running(hass, radar):
    radar.serve((dt_util.utcnow(), []))
    entry = await setup(hass)
    await hass.config_entries.async_unload(entry.entry_id)
    with pytest.raises(ServiceValidationError):
        await refresh(hass)


async def with_rainbow(hass, key="secret"):
    """Set up the integration and enter a Rainbow key."""
    entry = await setup(hass)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"rainbow_api_key": key}
    )
    await hass.async_block_till_done()
    return entry, result


APPROACHING = "binary_sensor.home_rain_approaching"
QUOTA = "sensor.rain_radar_rainbow_quota_used_today"


def tiles_asked(aioclient_mock):
    """Return the requests for maps."""
    return [c for c in aioclient_mock.mock_calls if "color=dbz" in str(c[1])]


def places_asked(aioclient_mock):
    """Return the requests for the rain at one place."""
    return [c for c in aioclient_mock.mock_calls if "/nowcast/" in str(c[1])]


def minutes_until(hass, now):
    """Return in how many minutes rain is expected."""
    arrival = dt_util.parse_datetime(hass.states.get(ARRIVAL).state)
    return (arrival - now).total_seconds() / 60


def used(today, month=None):
    """Return a stored count."""
    data = {"day": dt_util.now().date().isoformat(), "today": today}
    return {"version": 1, "data": {**data, "month": month or today}}


async def test_rainbow_decides(hass, radar, aioclient_mock):
    """The rain on the radar passes by, but Rainbow knows that it will turn."""
    now = dt_util.utcnow()
    radar.serve(
        *moving(now, 18, 24, 30, 36),
        rainbow=(now, *(blob(east, 0) for east in (36, 34, 30, 26, 20, 12, 0))),
        nowcast=(now, (40, 90)),
    )
    _, result = await with_rainbow(hass)
    assert result["type"] == "create_entry"
    assert hass.states.get(APPROACHING).state == "on"
    assert hass.states.get(APPROACHING).attributes["source"] == "Rainbow"
    assert minutes_until(hass, now) == pytest.approx(40, abs=1.1)
    count, last = await frames_of(hass)
    assert count == 4 + 6
    assert is_rain(last.getpixel((256, 256)))

    calls = tiles_asked(aioclient_mock) + places_asked(aioclient_mock)
    assert len(places_asked(aioclient_mock)) == 1
    assert all("secret" not in str(call[1]) for call in calls)
    assert all(call[3]["Ocp-Apim-Subscription-Key"] == "secret" for call in calls)
    # Precise enough for a radar, and not precise enough to find the front door
    assert "/-46.66/-23.56" in str(places_asked(aioclient_mock)[0][1])
    answer = await refresh(hass)
    assert answer["forecast"]["rainbow"] == "ok"
    assert answer["forecast"]["requests_today"] == len(calls)
    assert answer["locations"][0]["rainbow"]["strongest_mm_h"] == 5
    assert "secret" not in str(answer)
    # Nothing new, so nothing is asked again
    assert len(tiles_asked(aioclient_mock) + places_asked(aioclient_mock)) == len(calls)


async def test_rain_in_three_hours(hass, radar):
    """It is expected, but not yet approaching."""
    now = dt_util.utcnow()
    radar.serve((now, []), rainbow=(now, *[[]] * 7), nowcast=(now, (180, 200)))
    await with_rainbow(hass)
    assert hass.states.get(APPROACHING).state == "off"
    assert minutes_until(hass, now) == pytest.approx(180, abs=1.1)


async def test_rain_that_is_too_weak_is_not_expected(hass, radar):
    now = dt_util.utcnow()
    radar.serve((now, []), nowcast=(now, (20, 50), 0.3))
    await with_rainbow(hass)
    assert hass.states.get(APPROACHING).state == "off"
    assert hass.states.get(ARRIVAL).state == "unknown"


async def test_raining_now_expects_nothing(hass, radar):
    now = dt_util.utcnow()
    radar.serve(
        (now, blob(0, 0)), rainbow=(now, *[blob(0, 0)] * 7), nowcast=(now, (0, 90))
    )
    await with_rainbow(hass)
    assert hass.states.get(RAINING).state == "on"
    assert hass.states.get(APPROACHING).state == "off"
    assert hass.states.get(ARRIVAL).state == "unknown"


async def test_no_estimate_when_rainbow_fails(hass, radar, aioclient_mock):
    """The radar would say that rain is coming, but a guess is not what was asked."""
    now = dt_util.utcnow()
    radar.serve(*moving(now, 48, 42, 36, 30))
    aioclient_mock.get(SNAPSHOT_URL, json={"snapshot": int(now.timestamp())})
    aioclient_mock.get(NOWCASTS, status=500)
    await with_rainbow(hass)
    assert hass.states.get(APPROACHING).state == "unknown"
    assert hass.states.get(APPROACHING).attributes["source"] is None
    assert (await frames_of(hass))[0] == 4  # only the radar
    assert "500" in (await refresh(hass))["forecast"]["rainbow"]


async def test_old_forecast_covers_a_failure(hass, radar, aioclient_mock, freezer):
    now = dt_util.utcnow()
    radar.serve((now, []), nowcast=(now, (100, 130)))
    await with_rainbow(hass)
    assert hass.states.get(APPROACHING).state == "off"
    for minutes, state in ((61, "on"), (70, "unknown")):
        freezer.tick(timedelta(minutes=minutes))
        later_now = dt_util.utcnow()
        radar.serve((later_now, []))
        aioclient_mock.get(NOWCASTS, status=500)
        aioclient_mock.get(SNAPSHOT_URL, status=500)
        await later(hass, freezer, minutes=3)
        assert hass.states.get(APPROACHING).state == state


@pytest.mark.parametrize(
    ("rain", "nowcast", "expected"),
    [([], None, 2), (blob(30, 0), None, 9), ([], (150, 200), 7)],
    ids=["dry", "rain on the radar", "rain later"],
)
async def test_asks_more_often_when_it_matters(
    hass, radar, aioclient_mock, freezer, rain, nowcast, expected
):
    """In an hour and a half, from noon when there is enough to spend."""
    freezer.move_to(dt_util.start_of_local_day() + timedelta(hours=12))
    asked = 0
    start = dt_util.utcnow()
    for number in range(45):
        now = dt_util.utcnow()
        until = nowcast and [
            minute - int((now - start).total_seconds() / 60) for minute in nowcast
        ]
        radar.serve((now, rain), nowcast=(now, until))
        if number:
            await later(hass, freezer, minutes=2)
        else:
            await with_rainbow(hass)
        asked += len(places_asked(aioclient_mock))
    assert asked == pytest.approx(expected, abs=1)


async def test_never_runs_out_on_a_rainy_day(hass, radar, aioclient_mock, freezer):
    """Rain everywhere, from midnight to midnight."""
    await hass.config.async_set_time_zone("America/Sao_Paulo")
    freezer.move_to(dt_util.start_of_local_day() + timedelta(days=1, minutes=1))
    now = dt_util.utcnow()
    radar.serve((now, blob(0, 0)), nowcast=(now, (0, 240)))
    await setup(hass, zones=("zone.home", "zone.park"))
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    rainbow = Rainbow(hass, "secret")
    spots = dict(entry.runtime_data.spots)
    asked, longest, last = 0, timedelta(0), None
    day = dt_util.now().date()
    while dt_util.now().date() == day:
        now = dt_util.utcnow()
        before = rainbow.budget.today
        radar.serve(
            (now, []), nowcast=(now, (0, 240)), rainbow=(now, *[blob(0, 0)] * 7)
        )
        await rainbow.async_update_places(spots, set(spots))
        if rainbow.budget.today > before:
            asked += 1
            longest = max(longest, now - (last or now))
            last = now
        if not now.minute % 10:
            await rainbow.async_update_maps(list(spots.values()), len(spots))
        assert "Today's Rainbow requests are used up" not in rainbow.problems
        freezer.tick(timedelta(minutes=2))
    assert longest <= timedelta(minutes=24)
    assert 200 <= rainbow.budget.today <= 250
    await rainbow.async_update_places(spots, set(spots))
    assert rainbow.budget.today == 2  # a new day


async def test_rainbow_daily_limit(hass, radar, aioclient_mock, hass_storage):
    now = dt_util.utcnow()
    hass_storage["rain_radar.rainbow"] = used(250)
    radar.serve(
        *moving(now, 48, 42, 36, 30),
        rainbow=(now, *[blob(30, 0)] * 7),
        nowcast=(now, (10, 20)),
    )
    await with_rainbow(hass)
    assert not places_asked(aioclient_mock)
    assert not tiles_asked(aioclient_mock)
    assert hass.states.get(APPROACHING).state == "unknown"
    assert "used up" in (await refresh(hass))["forecast"]["rainbow"]
    assert hass.states.get(QUOTA).state == "100.0"


async def test_places_go_before_the_animation(
    hass, radar, aioclient_mock, hass_storage, freezer
):
    """What is left is only enough for the forecast of the places."""
    freezer.move_to(dt_util.start_of_local_day() + timedelta(hours=12))
    now = dt_util.utcnow()
    hass_storage["rain_radar.rainbow"] = used(225)
    radar.serve(
        *moving(now, 42, 36, 24, 15),
        rainbow=(now, *[blob(15, 0)] * 7),
        nowcast=(now, (10, 20)),
    )
    await with_rainbow(hass)
    assert places_asked(aioclient_mock)
    assert not tiles_asked(aioclient_mock)
    assert hass.states.get(APPROACHING).state == "on"


async def test_quota_sensors(hass, radar, aioclient_mock, hass_storage):
    """The count of the version before is part of this month."""
    now = dt_util.utcnow()
    day = dt_util.now().date().isoformat()
    hass_storage["rain_radar.requests"] = {
        "version": 1,
        "data": {"day": day, "requests": 249},
    }
    radar.serve((now, []), nowcast=(now,))
    await with_rainbow(hass)
    today = hass.states.get(QUOTA)
    assert today.state == "0.4"
    assert today.attributes["requests"] == 1
    assert today.attributes["limit"] == 250
    assert today.attributes["remaining"] == 249
    month = hass.states.get("sensor.rain_radar_rainbow_quota_used_this_month")
    assert month.attributes["requests"] == 250
    assert month.state == "2.5"
    assert hass_storage["rain_radar.rainbow"]["data"]["month"] == 250


async def test_no_quota_sensors_without_a_key(hass, radar):
    radar.serve((dt_util.utcnow(), []))
    await setup(hass)
    assert hass.states.get(QUOTA) is None


async def test_rainbow_monthly_limit_is_not_a_wrong_key(hass, radar, aioclient_mock):
    now = dt_util.utcnow()
    radar.serve((now, []))
    aioclient_mock.get(SNAPSHOT_URL, json={"snapshot": int(now.timestamp())})
    aioclient_mock.get(NOWCASTS, status=403, text="Out of call volume quota.")
    await with_rainbow(hass)
    assert "own limit" in (await refresh(hass))["forecast"]["rainbow"]


async def test_key_that_stops_working(hass, radar, aioclient_mock, caplog, freezer):
    """It is in the log once, not at every update."""
    now = dt_util.utcnow()
    radar.serve((now, []), nowcast=(now,))
    await with_rainbow(hass)
    radar.serve((now, []))
    aioclient_mock.get(NOWCASTS, status=401)
    for _ in range(40):
        await later(hass, freezer, minutes=2, seconds=1)
    assert caplog.text.count("does not accept the key") == 1
    assert "-46.6" not in caplog.text


async def test_maps_without_the_echoes_of_the_radar(hass, radar):
    """Rainbow decides what is rain, so its maps are drawn for every location."""
    now = dt_util.utcnow()
    radar.serve(*moving(now, 30, 25, 20, 15), rainbow=(now, *[[]] * 7), nowcast=(now,))
    await with_rainbow(hass)
    assert hass.states.get(APPROACHING).state == "off"
    count, last = await frames_of(hass)
    assert count == 4 + 6
    assert not is_rain(last.getpixel((400, 256)))
    assert (await refresh(hass))["radar"]["problems"] == []


async def test_no_maps_when_there_is_nothing_to_see(hass, radar, aioclient_mock):
    now = dt_util.utcnow()
    radar.serve((now, []), rainbow=(now, *[[]] * 7), nowcast=(now,))
    await with_rainbow(hass)
    assert not tiles_asked(aioclient_mock)


async def test_new_maps_without_a_new_radar_frame(hass, radar, freezer):
    """Rainbow is often a bit later than the radar."""
    now = dt_util.utcnow()
    frames = moving(now, 30, 25, 20, 15)
    old = now - timedelta(minutes=10)
    radar.serve(*frames, rainbow=(old, *[blob(15, 0)] * 7), nowcast=(now,))
    await with_rainbow(hass)
    assert (await frames_of(hass))[0] == 4 + 5  # the first step is not in the future
    radar.serve(*frames, rainbow=(now, *[blob(15, 0)] * 7), nowcast=(now,))
    await later(hass, freezer, minutes=3)
    assert (await frames_of(hass))[0] == 4 + 6


async def test_failed_maps_do_not_use_up_the_limit(
    hass, radar, aioclient_mock, freezer
):
    now = dt_util.utcnow()
    radar.serve(*moving(now, 30, 25, 20, 15))
    radar.serve_nowcast(now)
    aioclient_mock.get(SNAPSHOT_URL, json={"snapshot": int(now.timestamp())})
    aioclient_mock.get(re.compile(r"https://api\.rainbow\.ai/.*color.*"), status=500)
    await with_rainbow(hass)
    per_try = len(tiles_asked(aioclient_mock))
    assert per_try
    for _ in range(4):
        await later(hass, freezer, minutes=2, seconds=5)
    assert len(tiles_asked(aioclient_mock)) == 2 * per_try


@pytest.mark.parametrize(
    ("status", "error"), [(401, "invalid_key"), (500, "cannot_connect")]
)
async def test_rainbow_key_is_checked(hass, radar, aioclient_mock, status, error):
    radar.serve((dt_util.utcnow(), []))
    aioclient_mock.get(SNAPSHOT_URL, status=status)
    entry, result = await with_rainbow(hass, "wrong")
    assert result["errors"] == {"base": error}
    assert not entry.options


async def test_rainbow_key_can_be_removed(hass, radar):
    now = dt_util.utcnow()
    radar.serve((now, []), nowcast=(now,))
    entry, _ = await with_rainbow(hass)
    assert entry.options == {"rainbow_api_key": "secret"}
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(flow["flow_id"], {})
    await hass.async_block_till_done()
    assert not entry.options
    assert (await refresh(hass))["forecast"] == {"rainbow": "no key"}


async def test_no_radar_coverage_is_unavailable_not_dry(hass, radar):
    radar.serve((dt_util.utcnow(), []), covered=False)
    await setup(hass)
    assert hass.states.get(RAINING).state == "unavailable"
    (home,) = (await refresh(hass))["locations"]
    assert home["covered_by_radar"] is False


def test_reflectivity_gets_the_colours_of_the_radar():
    image = Image.new("RGBA", (4, 1), (0, 0, 0, 0))
    image.putpixel((0, 0), (20 + 32, 9, 9, 255))
    image.putpixel((1, 0), (45 + 32 + 128, 9, 9, 255))  # snow
    image.putpixel((2, 0), (0, 0, 0, 255))
    drawn = decode_reflectivity(png(image))
    assert drawn.getpixel((0, 0)) == LIGHT
    assert drawn.getpixel((1, 0)) == HEAVY
    assert drawn.getpixel((2, 0))[3] == 0
    assert drawn.getpixel((3, 0))[3] == 0


def test_weak_echoes_are_hidden():
    image = Image.new("RGBA", (2, 1), LIGHT)
    image.putpixel((1, 0), HEAVY)
    hidden = hide_weak(image, 1)
    assert hidden.getpixel((0, 0))[3] == 0
    assert hidden.getpixel((1, 0)) == HEAVY


def hill(east_km, north_km):
    """Return an echo that is always the same."""
    return [
        (HOME[0] + (north_km + dy) / 111.2, HOME[1] + (east_km + dx) / 101.9, LIGHT)
        for dx in range(-3, 4)
        for dy in range(-3, 4)
    ]


async def test_hill_is_not_rain(hass, radar):
    now = dt_util.utcnow()
    frames = [(now - timedelta(minutes=10 * i), hill(0, 0)) for i in (3, 2, 1, 0)]
    radar.serve(*frames)
    await setup(hass)
    assert hass.states.get(RAINING).state == "off"
    assert hass.states.get("sensor.home_nearest_rain").state == "unknown"
    image = await async_get_image(hass, "image.home_radar")
    with Image.open(io.BytesIO(image.content)) as picture:
        red, green, blue = picture.convert("RGB").getpixel((256, 256))
    assert max(red, green, blue) - min(red, green, blue) < 40  # no colour
    assert (await refresh(hass))["locations"][0]["radar"]["ignored_echoes"] > 0


async def test_new_rain_is_not_a_hill(hass, radar):
    """It takes half an hour to tell. Until then it counts as rain."""
    now = dt_util.utcnow()
    radar.serve(*((now - timedelta(minutes=10 * i), hill(0, 0)) for i in (1, 0)))
    await setup(hass)
    assert hass.states.get(RAINING).state == "on"


async def test_rain_over_a_hill_counts(hass, radar):
    now = dt_util.utcnow()
    radar.serve(
        *((now - timedelta(minutes=10 * i), hill(0, 0)) for i in (3, 2, 1)),
        (now, [*hill(0, 0), *blob(0, 0)]),
    )
    await setup(hass)
    assert hass.states.get(RAINING).state == "on"


async def test_hill_does_not_hold_back_the_rain(hass, radar):
    """The hill is larger than the rain, and would make it seem to stand still."""
    now = dt_util.utcnow()
    hills = [*hill(-30, 0), *hill(-30, 20), *hill(-20, 30), *hill(-30, -20)]
    radar.serve(
        *((time, [*rain, *hills]) for time, rain in moving(now, 48, 42, 36, 30))
    )
    await setup(hass)
    assert hass.states.get("binary_sensor.home_rain_approaching").state == "on"


async def test_hill_does_not_rule_out_the_maps(hass, radar):
    """Rainbow filters hills out, which is not the same as missing rain."""
    now = dt_util.utcnow()
    hills = [*hill(-20, 0), *hill(-20, 20), *hill(0, 20)]
    radar.serve(
        *((now - timedelta(minutes=10 * i), hills) for i in (3, 2, 1, 0)),
        rainbow=(now, *[[]] * 7),
        nowcast=(now, (20, 40)),
    )
    await with_rainbow(hass)
    assert (await frames_of(hass))[0] == 4 + 6


def tower(rng, rain):
    """Add an echo that flickers, like those of a city."""
    rain = rain.copy()
    patch = rng.random((6, 8)) < 0.6
    rain[60:66, 58:66] = np.maximum(
        rain[60:66, 58:66], patch * rng.uniform(0.5, 2.5, (6, 8))
    )
    return rain


def taught(rng, frames=150):
    """Return what is learned from dry days with a shower now and then."""
    echoes, time = Echoes(), dt_util.utcnow()
    for number in range(frames):
        rain = np.zeros((128, 128))
        if number % 30 == 0:
            y, x = rng.integers(0, 110, 2)
            rain[y : y + 15, x : x + 15] = 10
        echoes.learn(time + timedelta(minutes=10 * number), tower(rng, rain))
    return echoes


def test_learns_echoes_that_flicker():
    rng = np.random.default_rng(1)
    echoes = taught(rng)
    dry = tower(rng, np.zeros((128, 128)))
    left = (dry >= 0.5) & ~echoes.find(dry, 0.5)
    assert left.sum() == 0
    assert not taught(rng, 50).find(dry, 0.5).any()  # too early to tell


def test_real_rain_over_such_a_place_counts():
    rng = np.random.default_rng(2)
    echoes = taught(rng)
    strong = np.zeros((128, 128))
    strong[55:72, 50:72] = 15
    assert not echoes.find(strong, 0.5).any()
    # Weak, but everywhere around it too
    wide = tower(rng, np.full((128, 128), 1.0))
    assert not echoes.find(wide, 0.5).any()


def test_a_rainy_week_teaches_nothing():
    rng = np.random.default_rng(3)
    echoes, time = taught(rng), dt_util.utcnow() + timedelta(days=9)
    frames = echoes.frames
    for number in range(1000):
        echoes.learn(time + timedelta(minutes=10 * number), np.ones((128, 128)))
    assert echoes.frames == frames


async def test_what_was_learned_survives_a_restart(hass, radar, hass_storage):
    now = dt_util.utcnow()
    radar.serve((now, []))
    entry = await setup(hass)
    (key,) = entry.runtime_data.spots
    rng = np.random.default_rng(4)
    echoes = entry.runtime_data._echoes[key] = taught(rng)
    dry = tower(rng, np.zeros((128, 128)))
    assert await hass.config_entries.async_reload(entry.entry_id)
    again = entry.runtime_data._echoes[key]
    assert again is not echoes
    assert again.frames >= echoes.frames
    assert (again.find(dry, 0.5) == echoes.find(dry, 0.5)).all()


async def test_broken_storage_starts_again(hass, radar, hass_storage):
    hass_storage["rain_radar.echoes"] = {
        "version": 1,
        "data": {"6033,9287": {"frames": 99, "share": "!", "strength": ""}},
    }
    radar.serve((dt_util.utcnow(), [(*HOME, HEAVY)]))
    await setup(hass)
    assert hass.states.get(RAINING).state == "on"
