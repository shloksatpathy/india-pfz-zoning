# India PFZ Zoning

Potential Fishing Zone (PFZ) mapping for the coasts of India using free satellite ocean data from NOAA ERDDAP.

## Idea

Fish gather where cold, nutrient-rich water meets warmer water (thermal fronts) and where phytoplankton is abundant. This project:

1. Downloads sea surface temperature (SST) and chlorophyll-a for Indian coastal waters.
2. Finds SST fronts from the temperature gradient.
3. Keeps fronts that overlap productive (high chlorophyll) water.
4. Labels the resulting zones by coastal region and exports maps and GeoJSON.

## Data sources

| Variable | ERDDAP dataset | Resolution | Cadence |
|---|---|---|---|
| SST | `jplMURSST41` (MUR SST v4.1) | 0.01° | Daily |
| Chlorophyll-a | `noaacwN20VIIRSchlaWeekly` (NOAA-20 VIIRS, near real time) | ~0.0375° | 7-day composite, new date daily |
| Sea level anomaly | `noaacwBLENDEDsshDaily` (multi-mission altimetry, near real time) | 0.25° | Daily; eddies = anomaly from the ~4° local mean |
| Wind speed, Ekman upwelling | `erdQCwindproducts3day` (Metop-C ASCAT, near real time) | 0.33° | 3-day composite, daily |
| Geostrophic currents | `noaacwBLENDEDNRTcurrentsDaily` (altimetry, near real time) | 0.25° | Daily |
| Sea surface salinity | `noaacwSMAPsssDaily` (SMAP, near real time) | 0.25° | Daily; mean of the 3 newest days |
| Chlorophyll-a, when the composite is > 10 days older than SST | `noaacwN20VIIRSchlaDaily`, `noaacwNPPVIIRSchlaDaily`, `noaacwS3AOLCIchlaDaily`, `noaacwS3BOLCIchlaDaily` | ~0.0375° | Daily; per-pixel median of the 7 days ending at the SST date |

Servers: https://coastwatch.pfeg.noaa.gov/erddap/ (SST) and https://coastwatch.noaa.gov/erddap/ (chlorophyll), no login required

When the SST server fails, `fetch.py` takes the same MUR v4.1 files from NASA PO.DAAC, if `EARTHDATA_USERNAME` and `EARTHDATA_PASSWORD` are set (free [Earthdata login](https://urs.earthdata.nasa.gov); repository secrets for the workflows), and depth from ETOPO 2022 on https://oceanwatch.pifsc.noaa.gov/erddap/. Wind has no second source and stays empty for that week.

Ship traffic comes from the [Global Fishing Watch](https://globalfishingwatch.org/our-apis/) 4Wings API (free API token, non-commercial use only):

| Variable | GFW dataset | Resolution | Cadence |
|---|---|---|---|
| Fishing vessel presence | `public-global-presence:latest`, `vessel_type in ('fishing')` | 0.1° | Vessel-hours over the 7 days ending on the newest GFW day on or before the SST date (~4 days behind) |
| Merchant ship presence | `public-global-presence:latest`, `vessel_type in ('cargo','passenger')` | 0.1° | Same week |
| Apparent fishing effort | `public-global-fishing-effort:latest` | 0.1° | Same week |

AIS shows only vessels that carry a transponder. Most small Indian fishing boats do not, so fishing traffic is almost all larger trawlers on the west coast (Karnataka & Kerala, Maharashtra & Goa); on the east coast it is close to zero. Merchant traffic covers every region and marks shipping lanes reliably. A live feed from AISStream.io was tested and dropped: it sees about one vessel per 10 minutes off India.

Depth at each zone centroid comes from ETOPO1 (`etopo180` on the same SST server).

Harbour names come from the Department of Fisheries *Handbook on Fisheries Statistics 2020* (Tables 13.2 and 13.3: major harbours and commissioned fishing harbours; Lakshadweep landing centres). Coordinates come from OpenStreetMap via Nominatim (© OpenStreetMap contributors, ODbL). Dholai, Pazhayar and Petuaghat, which OpenStreetMap does not have, use INCOIS landing-centre coordinates (WFS layer `PFZ_LandingCentres:LandingCenters_29Apr2024`). Agro and Roychowk are left out because they could not be located reliably. Distances follow the sea around land (`sea.py`: shortest path over a 0.04° ocean grid from MUR's land mask, stored in `sea_mask.npz`), and the nearest harbour is the nearest by sea; the bearing is the compass direction from the harbour to the point.

Zones are clipped to India's EEZ (`india_eez.geojson`, outer boundaries of the mainland + Lakshadweep and Andaman & Nicobar EEZs) from [Marine Regions](https://www.marineregions.org), licensed CC-BY 4.0.

## Coastal regions

| Region | Coast |
|---|---|
| Gujarat | West |
| Maharashtra & Goa | West |
| Karnataka & Kerala | West |
| Lakshadweep | Arabian Sea islands |
| Tamil Nadu & Puducherry | East |
| Andhra Pradesh | East |
| Odisha & West Bengal | East |
| Andaman & Nicobar | Bay of Bengal islands |

## Layout

```
india-pfz-zoning/
├── regions.py     # coastal region bounding boxes
├── fetch.py       # download SST and chlorophyll from ERDDAP
├── pfz.py         # front detection + chlorophyll filter -> zones
├── run.py         # batch runner: SST date + newest chlorophyll on or before it
├── harbours.py    # fishing harbour coordinates for advisory text
├── web/index.html # Leaflet map page reading outputs/
├── site.py        # builds docs/site/ (latest 8 weeks + map page)
├── sea.py         # sea-route distances from every harbour (ocean grid in sea_mask.npz)
├── incois.py      # archives the current INCOIS PFZ lines to validation/incois/
├── validate.py    # compares our zones with an archived INCOIS day
├── sweep.py       # threshold sweep scored against archived INCOIS days
└── outputs/       # per-date maps (PNG), zones.csv, points.csv, zones.geojson
```

## Usage

The traffic download needs a Global Fishing Watch API token in `GFW_TOKEN`. Locally, put it in `.env` (ignored by git, never commit it):

```
GFW_TOKEN=<your token>
AISSTREAM_KEY=<your key>   # only for trying AISStream; the pipeline does not use it
```

and load it before running: `set -a; . ./.env; set +a`. For the weekly GitHub Actions job, add the same token as the repository secret `GFW_TOKEN` (Settings → Secrets and variables → Actions); `weekly.yml` passes it to the pipeline.

```
uv run run.py last
```

runs the newest SST day with the newest chlorophyll composite on or before it (chlorophyll is usually 4–10 days behind SST). When the composite is more than 10 days older than SST (`STALE_DAYS` in `run.py`), it uses the per-pixel median of every daily NOAA-20, S-NPP, Sentinel-3A and Sentinel-3B image in the 7 days ending at the SST date instead. Outputs go to `outputs/<SST date>/`, and `outputs/index.json` lists every date with its SST date, chlorophyll date and source (`weekly` or `median`, with the daily files used) and zone counts per region.

For a range, every 7th SST day counting back from the end date:

```
uv run run.py 2026-09-29 2026-11-17
```

Single steps (weekly composite) take both dates: `uv run fetch.py 2026-11-17 2026-11-09`, then `uv run pfz.py 2026-11-17 2026-11-09`.

Outputs in `outputs/<date>/`:
- `check.png`: whole-India SST fronts, chlorophyll, and PFZ mask
- `<region>.png`: per-region map with numbered zones
- `points.csv`: advisory points, one per ~30 km tile of each zone (at least one per zone), each inside the zone with its own nearest harbour, bearing, distance, depth, wind speed `wind_ms`, current `current_kn` flowing to `current_to`, merchant ship-hours last week in the point's 0.1° cell `merchant_hours` and `in_lane` (≥ 6 h, a shipping lane), the length of the sea route from the harbour `route_km` and how much of it runs through shipping lanes `lane_km`, the distance to the edge of India's EEZ `eez_km`, and advisory text such as `Veraval: SW, 45 km, depth 60 m`
- `zones.csv`: one row per zone (region, rank within region, an interior lat/lon, area_km2, sst, chl, mean front gradient `grad`, front length `front_km`, `strength` = grad × front_km, chlorophyll front length `chl_front_km` (log10 chlorophyll gradient ≥ 0.02 per km), local sea level anomaly `sla_cm` with its `eddy` label (cyclonic ≤ −5 cm, anticyclonic ≥ +5 cm) the share of the zone on an eddy edge `eddy_edge`, mean wind `wind_ms` and Ekman upwelling `upwelling_m_day`, mean salinity `sss` and the share on a salinity front `sss_front`, AIS vessel-hours in the zone last week `fishing_hours`, `merchant_hours` and fishing effort `effort_hours`, depth_m, number of points, and the advisory of the point closest to its harbour)
- `zones.geojson`: zone outlines as polygons (with holes) plus the advisory points (`kind: "point"`)
- `sst.png`, `chl.png`, `eddy.png`: map overlays (no axes, land transparent, rows resampled to Web Mercator) covering the full download box; `eddy.png` is the local sea level anomaly
- `fishing.png`, `merchant.png`: AIS traffic overlays on the 0.1° cells (log scale; `merchant.png` shows only shipping-lane cells)

`validation/effort.csv` compares each week's zones with AIS fishing effort: per region, the share of effort inside zones with advisory points against their share of the sea within 300 km of the region's harbours (ratio above 1 = effort concentrates in our zones).

## Web map

`uv run site.py` copies the latest 8 weeks of outputs, the map page and the EEZ into `docs/site/`. To view it locally:

```
uv run site.py
python -m http.server -d docs/site
```

The page has a week slider, region and harbour selection (a harbour lists only its zones, nearest first), a side panel for the selected zone, and layer switches for zones, advisory points, SST, chlorophyll, eddies, fishing vessels and shipping lanes. Points in a shipping lane carry a warning.

![Shipping lanes and zones, 2026-11-20](docs/images/lanes_2026-11-20.png)

Choosing an advisory point draws its route from the harbour. Routes come from `sea.lane_routes`: shortest path over the ocean grid where each km inside a shipping lane counts double, so routes cross lanes short (this halves the km spent in lanes; 95% of routes are at most 12% longer). The route box gives distance, first heading and travel time at a chosen boat speed, with warnings for shipping lanes, the EEZ edge (within 20 km), strong wind, the fishing ban period and stale chlorophyll. The GeoJSON carries each route line. The selection stays in the page address (`#date=<date>&zone=<id>&point=<n>`), so "Copy link" shares a point's advisory and "Print" prints the map, route, warnings and zone details.

![Route from Jakhau with warnings, 2026-11-20](docs/images/route_2026-11-20.png)

A weekly GitHub Actions workflow processes the newest SST day, rebuilds `docs/site/`, commits it and deploys it to GitHub Pages. Any other push that changes `docs/site/` is deployed by `deploy.yml`.

## Example output (2026-10-08, earlier science-quality chlorophyll)

All of India: SST with fronts outlined (left), chlorophyll-a (middle), and pixels that are both a front and productive water (right).

![SST fronts, chlorophyll and PFZ mask for India](docs/images/check_2026-10-08.png)

Gujarat: the largest zone follows the cold upwelling front along the Saurashtra coast and the Gulf of Kutch. Black hatched areas are zones (numbered), green lines enclose chlorophyll ≥ 0.3 mg/m³.

![Gujarat PFZ map](docs/images/gujarat_2026-10-08.png)

Odisha & West Bengal: zones on the shelf off the Hooghly and Subarnarekha river mouths.

![Odisha and West Bengal PFZ map](docs/images/odisha_west_bengal_2026-10-08.png)

Largest zones that day, from `zones.csv`:

| id | region | lat | lon | area_km2 | sst (°C) | chl (mg/m³) |
|---|---|---|---|---|---|---|
| 77 | Gujarat | 22.508 | 68.778 | 13938.8 | 28.75 | 2.575 |
| 52 | Andhra Pradesh | 18.522 | 84.799 | 6895.0 | 29.84 | 0.496 |
| 24 | Andhra Pradesh | 15.049 | 81.209 | 4643.2 | 30.86 | 0.536 |
| 11 | Andhra Pradesh | 13.567 | 80.923 | 3830.7 | 30.42 | 0.488 |
| 27 | Andhra Pradesh | 15.436 | 80.421 | 2919.4 | 30.50 | 0.841 |

## Status

Phase 1 of [PLAN.md](PLAN.md) is done. Phase 2 milestones 1–4, 6 and 7 are done: near-real-time chlorophyll, advisory points per zone, and a daily archive of INCOIS PFZ lines (`validation/incois/`, from the WFS layer behind the INCOIS PFZ WebGIS page). `validate.py` compares our zones with an archived day (hit rate of INCOIS line length near our zones, share of our points near INCOIS lines); first result in PLAN.md. Zones are assigned to the region of their nearest harbour. Zone outlines keep their holes. The daily job also scores each archived day against the published zones (`validation/<date>.csv`; `uv run validate.py --summary` averages them per region). Zones are ranked within their region by front strength, and `MAX_POINTS` in `regions.py` can cap advisory points per region (no cap yet); the map lists zones by rank. Thresholds are set per region in `regions.py`; `sweep.py` scores threshold combinations against the archive (preliminary results in PLAN.md). Phase 4 added the multi-sensor chlorophyll median, missing harbours and sea-route distances. Phase 5 added the chlorophyll source rule, chlorophyll fronts, sea level / eddies, wind and upwelling, currents and salinity; its final per-region values wait for ~3 weeks of INCOIS lines. Phase 6 added weekly AIS ship traffic from Global Fishing Watch (zone and point columns, shipping-lane warnings, the effort check). Phase 7 made the page interactive (harbour selection, zone panel, layer switches, week slider). Phase 8 added routes from harbour to point that cross shipping lanes short, warnings along the way (lanes, EEZ edge, wind, ban period, stale chlorophyll), shareable point links and a print view. Open: phase 5's final per-region values, once enough INCOIS days are archived.

## References

- INCOIS PFZ advisory service: https://incois.gov.in
- NOAA CoastWatch ERDDAP: https://coastwatch.pfeg.noaa.gov/erddap/
