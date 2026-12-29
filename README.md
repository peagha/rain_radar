# Rain Radar

A Home Assistant integration that tells you whether it is raining **right now** in the places you choose, and whether rain is on its way, using weather radar from [RainViewer](https://www.rainviewer.com). No account or API key needed.

Add as many locations as you like. Each one gets:

| Entity | What it shows |
|---|---|
| **Raining** | On when the radar shows rain within the radius you chose |
| **Rain intensity** | The strongest rain within that radius, in mm/h |
| **Rain approaching** | On when it is dry, but rain should arrive within an hour |
| **Rain expected at** | When it should arrive |
| **Nearest rain** | How far away the nearest rain is, with its direction |
| **Cloud cover** | How much of the sky within 15 km is covered, in %, seen by the Meteosat satellite |
| **Radar** | A picture of the radar, about 18 km in each direction near São Paulo's latitude |
| **Radar forecast** | An animation of the last half hour, then the next hour as estimated (orange bar) |
| **Radar time** | When the radar frame was made (diagnostic) |

If the radar can't be read, the entities become **unavailable**. They never report "dry" because a download failed.

## Install

Needs Home Assistant 2026.10 or newer.

1. Go to **Settings > Marketplace > Add from link** and enter `peagha/rain_radar`. You need to connect a GitHub account for this. On Home Assistant 2026.10, add it as a custom repository in HACS.
2. Install **Rain Radar** and restart Home Assistant.
3. Go to **Settings > Devices & services > Add integration** and choose **Rain Radar**. Your Home Assistant zones are already selected. Remove the ones you don't need.

To watch more places, open the integration and choose **Add location**. You can pick a zone, or a point on the map. When you move a zone, its sensors follow. New zones are not added by themselves.

To stop watching a zone, delete its location from the integration. The zone itself is not touched, and you can add it again later.

## Settings for each location

- **Radius:** how close rain has to be to count. The default is 2 km. For a zone it is a number, on the map it is the circle around the pin. One radar pixel is about 1 km wide, so much smaller values make no difference. The size of the zone itself is not used.
- **Minimum rain:** weaker rain counts as dry. The default is 0.5 mm/h.

## How far to trust "Rain approaching"

It takes the last 30 minutes of radar, works out where the rain is heading, and moves it along in a straight line. It can't see rain that forms on the spot, or that fades on its way.

Replayed on recorded radar from four Australian cities, about 2 out of 3 warnings came true within an hour, and half of the arrivals were predicted to within 8 minutes. It caught a little over half of all arrivals. That is a small sample, so expect different numbers where you live.

It shows **unknown** when there is rain nearby but its movement isn't clear. The **Radar forecast** animation uses the same estimate, and leaves the forecast out in that case.

## Limits

- Radar frames come every 10 minutes and arrive some minutes late, so a sudden storm can get there first.
- Radar sees rain in the air. Some of it may never reach the ground, and very light rain can be missed.
- The nearest rain is looked for up to about 70 km in each direction, less far from the equator.
- Places without radar coverage look dry. Check the [RainViewer map](https://www.rainviewer.com) for yours first.
- Clouds are only available where Meteosat can see: Europe, Africa, the Atlantic and most of South America. Its image is 20 to 40 minutes old, and high clouds can appear some kilometers from where they are.
- The intensity is an estimate from the radar signal, not a measurement.

## Requests

The radar is checked every 2 minutes, with one small request. There is a new frame every 10 minutes. Locations that are close together share the same downloads, so a whole city usually needs one to four images every 10 minutes. The integration never downloads more than 40 radar images per update, well under RainViewer's limit of 100 requests a minute. Anything over that waits for the next update.

The satellite is checked every 10 minutes, with one small image per location when there is a new one.

## Refresh and debug

The **Refresh** button, on the device called Rain Radar, checks the radar and the satellite right away, for all locations.

The action **Rain Radar: Refresh** (`rain_radar.refresh`) does the same. Run it in **Developer tools > Actions** to also see what came back: the age of the radar and the satellite image, the number of requests, any problems, and the values of each location. Your coordinates are not in it, but the names of your locations are.

## Credits

Weather data by [RainViewer](https://www.rainviewer.com), free for personal and educational use. Cloud cover contains [EUMETSAT](https://view.eumetsat.int) Meteosat data. Map © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors.

The integration only contacts these three services. RainViewer and OpenStreetMap see which map tiles are requested. EUMETSAT is asked for an area of 30 km around each location, rounded to about 1 km.

## License

MIT
