"""Constants for Rain Radar."""

from datetime import timedelta

DOMAIN = "rain_radar"
SUBENTRY_LOCATION = "location"

CONF_MIN_INTENSITY = "min_intensity"

CONF_RAINBOW_KEY = "rainbow_api_key"

DEFAULT_RADIUS_M = 2000
DEFAULT_MIN_INTENSITY = 0.5  # mm/h

# Frames come every 10 minutes. Checking often shows a new one soon, and is one
# small request when there is none.
UPDATE_INTERVAL = timedelta(minutes=2)
# A frame that is older than this is not "now"
MAX_AGE = timedelta(minutes=40)

FRAMES = 4  # the newest one, and three older ones to see where the rain is going
# RainViewer allows 100 requests a minute. What doesn't fit waits for the next update.
MAX_DOWNLOADS = 40

# Rainbow's free plan has 10,000 requests a month. This leaves room for other uses.
RAINBOW_DAILY_REQUESTS = 250
RAINBOW_MONTHLY_REQUESTS = 10_000
# How often to ask for the forecast of a location, when enough requests are left
RAINBOW_MIN_INTERVAL = timedelta(minutes=10)  # Rainbow makes one every 10 minutes
RAINBOW_DRY_INTERVAL = timedelta(hours=1)
# When to ask more often: rain on the radar within this distance, or rain coming soon
RAINBOW_NEAR_KM = 50
RAINBOW_SOON = timedelta(hours=2)

# The satellite takes an image every 15 minutes, which is ready 20 to 30 minutes later
CLOUDS_UPDATE_INTERVAL = timedelta(minutes=10)
CLOUDS_MAX_AGE = timedelta(minutes=90)
CLOUDS_ATTRIBUTION = "Contains EUMETSAT Meteosat data"

ATTRIBUTION = "Weather data by RainViewer (https://www.rainviewer.com)"
