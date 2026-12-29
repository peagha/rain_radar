# Rain Radar

A Home Assistant integration that tells you whether it is raining **right now** in the places you choose, using weather radar from [RainViewer](https://www.rainviewer.com). No account or API key needed.

Each location gets:

| Entity | What it shows |
|---|---|
| **Raining** | On when the radar shows rain inside the circle you drew |
| **Rain intensity** | The strongest rain inside that circle, in mm/h |
| **Radar** | A picture of the radar around the location |
| **Radar time** | When the radar frame was made (diagnostic) |

If the radar can't be read, the entities become **unavailable**. They never report "dry" because a download failed.

## Install

Needs Home Assistant 2026.10 or newer.

1. Go to **Settings > Marketplace > Add from link** and enter `peagha/rain_radar`. You need to connect a GitHub account for this. On Home Assistant 2026.10, add it as a custom repository in HACS.
2. Install **Rain Radar** and restart Home Assistant.
3. Go to **Settings > Devices & services > Add integration** and choose **Rain Radar**.

To watch more places, open the integration and choose **Add location**.

## Settings for each location

- **Location:** drag the pin, and resize the circle to choose how close rain has to be. The default is 2 km. One radar pixel is about 1 km wide, so much smaller circles make no difference.
- **Minimum rain:** weaker rain counts as dry. The default is 0.5 mm/h.

## Limits

- Radar frames come every 10 minutes and arrive some minutes late, so a sudden storm can get there first.
- Radar sees rain in the air. Some of it may never reach the ground, and very light rain can be missed.
- Places without radar coverage look dry. Check the [RainViewer map](https://www.rainviewer.com) for yours first.
- The intensity is an estimate from the radar signal, not a measurement.

## Credits

Weather data by [RainViewer](https://www.rainviewer.com), free for personal and educational use. Map © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors.

The integration only contacts these two services. They see which map tiles are requested, not your exact location.

## License

MIT
