# RadarMon-Databases

Automated daily OpenStreetMap speed camera snapshots for **Spain** and **Portugal**, built for [RadarMon](https://github.com/Rulob/RadarMon).

## Published Feeds

Updated automatically every day at **04:00 UTC** via GitHub Actions from [Geofabrik](https://download.geofabrik.de/europe.html) OpenStreetMap extracts (`osmium-tool`):

- **Spain**: `https://raw.githubusercontent.com/Rulob/RadarMon-Databases/main/data/es_osm.json`
- **Portugal**: `https://raw.githubusercontent.com/Rulob/RadarMon-Databases/main/data/pt_osm.json`
- **Metadata**: `https://raw.githubusercontent.com/Rulob/RadarMon-Databases/main/data/metadata.json`

## Included OpenStreetMap Data

- `node["highway"="speed_camera"]`
- `node["enforcement"]`
- `relation["type"="enforcement"]` + direct member node coordinates (`device`, `force`, `from`, `to`) so RadarMon can infer exact unidirectional bearings without downloading road geometries.

## Attribution & License

Map data © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors, licensed under the [Open Database License (ODbL 1.0)](https://opendatacommons.org/licenses/odbl/1-0/).
