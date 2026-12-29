"""Constants for Rain Radar."""

from datetime import timedelta

DOMAIN = "rain_radar"
SUBENTRY_LOCATION = "location"

CONF_MIN_INTENSITY = "min_intensity"

DEFAULT_RADIUS_M = 2000
DEFAULT_MIN_INTENSITY = 0.5  # mm/h

UPDATE_INTERVAL = timedelta(minutes=5)
# Frames come every 10 minutes and arrive late. Older than this is not "now".
MAX_AGE = timedelta(minutes=40)

ATTRIBUTION = "Weather data by RainViewer (https://www.rainviewer.com)"
