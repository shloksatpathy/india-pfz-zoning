import csv
import json
import sys
from collections import Counter
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.path import Path as Polygon
import numpy as np
import xarray as xr
from contourpy import contour_generator
from scipy import ndimage

import sea
from harbours import HARBOURS
from regions import BBOX, MAX_POINTS, RANKING, REGIONS, THRESHOLDS

DILATE = 2  # pixels, joins nearby front pixels into one zone
MIN_PIXELS = 50  # zones smaller than this (~240 km²) are dropped
KM_PER_DEG = 111.32
SST_RANGE = (26, 32)  # °C, overlay colour scale (web/index.html legend uses the same)
LOG_CHL_RANGE = (-1.5, 1)  # log10 mg/m³, overlay colour scale
SLA_RANGE = 15  # ±cm, eddy overlay colour scale (web/index.html legend uses the same)
OVERLAY_STEP = 2  # overlay keeps every 2nd pixel
POINT_TILE_KM = 30  # one advisory point per tile of this size
MIN_TILE_PIXELS = 20  # ~100 km²; smaller tiles get no point, except a zone's largest tile
MAX_HARBOUR_KM = 300  # zones farther than this from every harbour are dropped
CHL_FRONT_MIN = 0.02  # log10(mg/m³) per km, ~90th percentile over ocean pixels in the 8 published weeks
SLA_WINDOW = 17  # 0.25° cells (~4°); eddy anomaly = sea level anomaly minus its mean over this window
EDDY_CM = 5  # local anomaly at or beyond ±5 cm: cyclonic / anticyclonic eddy
EDDY_EDGE_MIN = 0.14  # cm/km sea level gradient, ~90th percentile in the 8 published weeks
SSS_FRONT_MIN = 0.05  # PSU/km salinity gradient (3-day SMAP mean), ~90th percentile in the 8 published weeks
KNOTS = 1.94384  # per m/s
TRAFFIC_CELL = 0.1  # degrees, GFW 4Wings LOW resolution
LANE_HOURS = 6  # merchant vessel-hours per week in a 0.1° cell: ~90th percentile of EEZ cells, 85% of merchant hours
TRAFFIC_RANGE = (0, 2)  # log10 vessel-hours per cell per week, traffic overlay colour scale (1 - 100 h)
COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def load(sst_date, chl_date, chl_days=None):
    """SST, chlorophyll and depth; chlorophyll is the weekly composite, or the daily median when chl_days is given."""
    sst = xr.open_dataset(f"data/sst_{sst_date}.nc").analysed_sst.squeeze("time").sortby("latitude")
    if chl_days is None:
        chl = xr.open_dataset(f"data/chl_n20_{chl_date}.nc").chlor_a.squeeze(["time", "altitude"]).sortby("latitude")
        chl = chl.interp_like(sst, method="nearest")
    else:
        chl = daily_chl(sst, chl_days)
    depth = -xr.open_dataset("data/etopo.nc").altitude.sortby("latitude")
    return sst, chl, depth


def daily_chl(sst, days):
    """Per-pixel median of daily chlorophyll files [(sensor, date)] on the SST grid."""
    layers = [
        xr.open_dataset(f"data/chl_daily_{sensor}_{d}.nc").chlor_a.squeeze(["time", "altitude"])
        .sortby("latitude").interp_like(sst, method="nearest").astype("float32")
        for sensor, d in days
    ]
    return xr.concat(layers, "layer").median("layer")


def load_traffic(sst_date):
    """Weekly vessel-hours per 0.1° cell (fishing, merchant presence; fishing effort) and the days covered."""
    traffic = json.load(open(f"data/traffic_{sst_date}.json"))
    lat_min, lat_max, lon_min, lon_max = BBOX
    lat = np.round(np.arange(lat_min, lat_max + TRAFFIC_CELL / 2, TRAFFIC_CELL), 1)
    lon = np.round(np.arange(lon_min, lon_max + TRAFFIC_CELL / 2, TRAFFIC_CELL), 1)
    grids = {}
    for name in ["fishing", "merchant", "effort"]:
        grid = np.zeros((len(lat), len(lon)))
        for la, lo, hours in traffic[name]:
            grid[round((la - lat_min) / TRAFFIC_CELL), round((lo - lon_min) / TRAFFIC_CELL)] += hours
        grids[name] = xr.DataArray(grid, coords={"latitude": lat, "longitude": lon}, dims=["latitude", "longitude"])
    return grids, traffic["dates"]


def load_extra(sst_date, sst, traffic=True):
    """Other ocean parameters on the SST grid (bilinear), and the date of each source.
    A parameter without its data file is all NaN with date None.
    traffic=False (sweep.py): no AIS file needed, traffic hours are 0."""
    grids, dates = {}, {}
    nan = xr.full_like(sst, np.nan)

    path = Path(f"data/sla_{sst_date}.nc")
    if path.exists():
        ds = xr.open_dataset(path)
        sla = ds.sla.squeeze("time").sortby("latitude") * 100
        ok = np.isfinite(sla.values)
        with np.errstate(invalid="ignore", divide="ignore"):  # windows with no ocean
            background = ndimage.uniform_filter(np.where(ok, sla.values, 0), SLA_WINDOW) / ndimage.uniform_filter(ok * 1.0, SLA_WINDOW)
        edge = (gradient(sla) >= EDDY_EDGE_MIN).where(ok)
        grids["sla_cm"] = (sla - background).interp_like(sst)
        grids["eddy_edge"] = edge.interp_like(sst)
        dates["sla"] = str(ds.time.values[0])[:10]
    else:
        grids["sla_cm"] = grids["eddy_edge"] = nan
        dates["sla"] = None

    path = Path(f"data/wind_{sst_date}.nc")
    if path.exists():
        ds = xr.open_dataset(path).squeeze(["time", "altitude"]).sortby("latitude")
        grids["wind_ms"] = fill_nearest(ds.wind_speed).interp_like(sst)  # coastal points get the nearest ocean cell's wind
        grids["upwelling_m_day"] = (ds.ekman_upwelling * 86400).interp_like(sst)
        dates["wind"] = str(ds.time.values)[:10]
    else:
        grids["wind_ms"] = grids["upwelling_m_day"] = nan
        dates["wind"] = None

    path = Path(f"data/cur_{sst_date}.nc")
    if path.exists():
        ds = xr.open_dataset(path).squeeze("time").sortby("latitude")
        grids["u_current"] = ds.u_current.interp_like(sst)
        grids["v_current"] = ds.v_current.interp_like(sst)
        dates["cur"] = str(ds.time.values)[:10]
    else:
        grids["u_current"] = grids["v_current"] = nan
        dates["cur"] = None

    path = Path(f"data/sss_{sst_date}.nc")
    if path.exists():
        ds = xr.open_dataset(path).squeeze("altitude").sortby("latitude")
        sss = ds.sss.mean("time")
        grids["sss"] = sss.interp_like(sst)
        grids["sss_front"] = (gradient(sss) >= SSS_FRONT_MIN).where(np.isfinite(sss.values)).interp_like(sst)
        dates["sss"] = str(ds.time.values[-1])[:10]
    else:
        grids["sss"] = grids["sss_front"] = nan
        dates["sss"] = None

    if not traffic:
        for name in ["fishing", "merchant", "effort"]:
            grids[f"{name}_hours"] = xr.zeros_like(sst)
        return grids, dates
    traffic, dates["traffic"] = load_traffic(sst_date)
    for name, grid in traffic.items():
        grids[f"{name}_hours"] = grid.interp_like(sst, method="nearest")  # hours of the 0.1° cell the pixel lies in
    return grids, dates


def fill_nearest(da):
    """Missing cells take the value of the nearest cell with data."""
    idx = ndimage.distance_transform_edt(np.isnan(da.values), return_distances=False, return_indices=True)
    return da.copy(data=da.values[tuple(idx)])


def zone_mean(values, labels, ids):
    """Mean over each zone's pixels that have data; None for a zone with none."""
    ok = np.isfinite(values)
    n = ndimage.sum(ok, labels, ids)
    s = ndimage.sum(np.where(ok, values, 0), labels, ids)
    return [float(a / b) if b else None for a, b in zip(s, n)]


def point_value(grid, lat, lon):
    v = float(grid.sel(latitude=lat, longitude=lon, method="nearest"))
    return None if np.isnan(v) else v


def current(u, v):
    """Speed (knots) and the compass direction the current flows to."""
    if u is None or v is None:
        return None, None
    return round(float(np.hypot(u, v) * KNOTS), 1), compass(np.rad2deg(np.arctan2(u, v)) % 360)


def compass(bearing):
    return COMPASS[int((bearing + 11.25) // 22.5) % 16]


def rounded(v, digits):
    return None if v is None else round(v, digits)


def eddy(sla_cm):
    if sla_cm is None:
        return None
    return "cyclonic" if sla_cm <= -EDDY_CM else "anticyclonic" if sla_cm >= EDDY_CM else "none"


def km_xy(lon, lat):
    return np.column_stack([lon * KM_PER_DEG * np.cos(np.deg2rad(lat)), lat * KM_PER_DEG])


def threshold_grids(sst):
    """Per-pixel GRAD_MIN and CHL_MIN from the region of the nearest harbour by sea."""
    lon, lat = np.meshgrid(sst.longitude.values, sst.latitude.values)
    harbours = list(HARBOURS.values())
    nearest = sea.nearest(lat, lon)[0]
    grad_min = np.array([THRESHOLDS[h[2]][0] for h in harbours])[nearest]
    chl_min = np.array([THRESHOLDS[h[2]][1] for h in harbours])[nearest]
    return sst.copy(data=grad_min), sst.copy(data=chl_min)


def gradient(da):
    """Gradient magnitude per km."""
    y_km = da.latitude.values * KM_PER_DEG
    x_km = da.longitude.values * KM_PER_DEG
    gy, gx = np.gradient(da.values, y_km, x_km)
    gx = gx / np.cos(np.deg2rad(da.latitude.values))[:, None]
    return da.copy(data=np.hypot(gx, gy))


def chl_gradient(chl, sst):
    """Gradient of log10 chlorophyll on a 0.04° grid (close to its 0.0375° source), back on the SST grid."""
    log_chl = np.log10(chl).coarsen(latitude=2, longitude=2, boundary="trim").mean()
    return gradient(log_chl).interp_like(sst, method="nearest")


def eez_mask(sst):
    geom = json.load(open("india_eez.geojson"))["geometry"]
    lon, lat = np.meshgrid(sst.longitude.values, sst.latitude.values)
    points = np.column_stack([lon.ravel(), lat.ravel()])
    inside = np.zeros(len(points), dtype=bool)
    for polygon in geom["coordinates"]:
        inside |= Polygon(polygon[0]).contains_points(points)
    return sst.copy(data=inside.reshape(lon.shape))


def add_routes(zones, sst, eez, merchant):
    """Per advisory point: lane-penalised route from its harbour (line, km, km in lanes) and distance to the EEZ edge."""
    lat, lon = sea.edges()[:2]
    lane = (merchant.interp(latitude=lat, longitude=lon, method="nearest") >= LANE_HOURS).values
    points = [pt for z in zones for pt in z["point_list"]]
    routes = sea.lane_routes([(pt["harbour"], pt["lat"], pt["lon"]) for pt in points], lane)
    # km from each pixel to the nearest sea pixel outside the EEZ (a neighbour's waters or the high seas)
    step = np.gradient(sst.latitude.values).mean() * KM_PER_DEG
    outside, _ = ndimage.label(sst.notnull().values & ~eez.values)
    # keep the waters that reach the edge of the download box; coastal slivers outside the EEZ polygon do not
    rim = np.unique(np.concatenate([outside[0], outside[-1], outside[:, 0], outside[:, -1]]))
    outside = np.isin(outside, rim[rim > 0])
    edge_km = ndimage.distance_transform_edt(~outside, sampling=(step, step * np.cos(np.deg2rad(sst.latitude.values.mean()))))
    edge_km = sst.copy(data=edge_km)
    for pt, (line, km, lane_km) in zip(points, routes):
        pt["route_km"] = round(km)
        pt["lane_km"] = round(lane_km, 1)
        pt["eez_km"] = round(float(edge_km.sel(latitude=pt["lat"], longitude=pt["lon"], method="nearest")))
        pt["route"] = line


def label_zones(pfz, ocean):
    mask = ndimage.binary_dilation(pfz.values, iterations=DILATE) & ocean.values
    labels, n = ndimage.label(mask)
    sizes = ndimage.sum(mask, labels, range(1, n + 1))
    keep = np.flatnonzero(sizes >= MIN_PIXELS) + 1
    labels = np.where(np.isin(labels, keep), labels, 0)
    return labels, keep


def nearest_harbour(lat, lon):
    """Nearest harbour and distance by sea route; bearing is the straight compass direction from it."""
    k, km = sea.nearest([lat], [lon])
    name = list(HARBOURS)[k[0]]
    hlat, hlon, _ = HARBOURS[name]
    p1, p2 = np.deg2rad(hlat), np.deg2rad(lat)
    dlon = np.deg2rad(lon - hlon)
    y = np.sin(dlon) * np.cos(p2)
    x = np.cos(p1) * np.sin(p2) - np.sin(p1) * np.cos(p2) * np.cos(dlon)
    bearing = np.rad2deg(np.arctan2(y, x)) % 360
    return name, float(km[0]), compass(bearing)


def outline(labels, label, box, lat, lon):
    rows = slice(max(box[0].start - 1, 0), box[0].stop + 1)
    cols = slice(max(box[1].start - 1, 0), box[1].stop + 1)
    mask = (labels[rows, cols] == label).astype(float)
    rings = []
    for line in contour_generator(lon[cols], lat[rows], mask).lines(0.5):
        ring = np.round(line, 3).tolist()
        if ring[0] != ring[-1]:
            ring.append(ring[0])
        rings.append(ring)

    # a ring inside an odd number of other rings is a hole
    depth = [sum(Polygon(o).contains_point(r[0]) for o in rings if o is not r) for r in rings]
    polygons = []
    for outer, d in zip(rings, depth):
        if d % 2 == 0:
            holes = [r for r, dr in zip(rings, depth) if dr == d + 1 and Polygon(outer).contains_point(r[0])]
            polygons.append([outer, *holes])
    if len(polygons) == 1:
        return {"type": "Polygon", "coordinates": polygons[0]}
    return {"type": "MultiPolygon", "coordinates": polygons}


def advisory(lat, lon, depth):
    depth_m = int(depth.sel(latitude=lat, longitude=lon, method="nearest"))
    harbour, km, direction = nearest_harbour(lat, lon)
    return {
        "lat": round(lat, 3),
        "lon": round(lon, 3),
        "depth_m": depth_m,
        "harbour": harbour,
        "bearing": direction,
        "distance_km": round(float(km)),
        "advisory": f"{harbour}: {direction}, {km:.0f} km, depth {depth_m} m",
    }


def nearest_pixel(plat, plon, lat, lon):
    i = np.argmin((plat - lat) ** 2 + (plon - lon) ** 2)
    return float(plat[i]), float(plon[i])


def tile_points(plat, plon):
    ty = np.floor(plat * KM_PER_DEG / POINT_TILE_KM)
    tx = np.floor(plon * KM_PER_DEG * np.cos(np.deg2rad(plat.mean())) / POINT_TILE_KM)
    tiles, tile_of, counts = np.unique(np.column_stack([ty, tx]), axis=0, return_inverse=True, return_counts=True)
    points = []
    for t in range(len(tiles)):
        if counts[t] < MIN_TILE_PIXELS and t != np.argmax(counts):
            continue
        inside = tile_of.ravel() == t
        points.append(nearest_pixel(plat[inside], plon[inside], plat[inside].mean(), plon[inside].mean()))
    return points


def strength(zone):
    """Front strength: mean front gradient times front length (°C/km × km)."""
    return zone["grad"] * zone["front_km"]


def _eddy(z):
    return 1 + (z["eddy_edge"] or 0) + (z["eddy"] == "cyclonic")


def _upwelling(z):
    return 1 + ((z["upwelling_m_day"] or 0) > 0)


def _sss_front(z):
    return 1 + (z["sss_front"] or 0)


# Ranking scores (regions.RANKING picks one per region): grad x front_km raised by the other ocean parameters;
# missing values count as 0. Compared against INCOIS in sweep.py.
SCORES = {
    "grad": lambda z: z["grad"],
    "front_km": lambda z: z["front_km"],
    "grad_x_front": strength,
    "x_chl_front": lambda z: z["grad"] * (z["front_km"] + z["chl_front_km"]),
    "x_eddy": lambda z: strength(z) * _eddy(z),
    "x_upwelling": lambda z: strength(z) * _upwelling(z),
    "x_sss_front": lambda z: strength(z) * _sss_front(z),
    "x_all": lambda z: z["grad"] * (z["front_km"] + z["chl_front_km"]) * _eddy(z) * _upwelling(z) * _sss_front(z),
}


def describe_zones(sst, chl, depth, grad, pfz, labels, ids, extra, max_points=MAX_POINTS):
    lat = sst.latitude.values
    lon = sst.longitude.values
    dlat = np.gradient(lat)[:, None] * KM_PER_DEG
    dlon = np.gradient(lon)[None, :] * KM_PER_DEG * np.cos(np.deg2rad(lat))[:, None]
    cell_km2 = dlat * dlon

    core = labels * pfz.values
    areas = ndimage.sum(cell_km2, labels, ids)
    mean_sst = ndimage.mean(sst.values, core, ids)
    mean_chl = ndimage.mean(chl.values, core, ids)
    mean_grad = ndimage.mean(grad.values, core, ids)
    front_km = ndimage.sum(np.sqrt(cell_km2), core, ids)  # front pixels × pixel width
    chl_front = (chl_gradient(chl, sst) >= CHL_FRONT_MIN).values
    chl_front_km = ndimage.sum(np.sqrt(cell_km2) * chl_front, labels, ids)  # anywhere in the zone
    boxes = ndimage.find_objects(labels)
    sla_cm = zone_mean(extra["sla_cm"].values, labels, ids)
    eddy_edge = zone_mean(extra["eddy_edge"].values, labels, ids)
    wind = zone_mean(extra["wind_ms"].values, labels, ids)
    upwelling = zone_mean(extra["upwelling_m_day"].values, labels, ids)
    sss = zone_mean(extra["sss"].values, labels, ids)
    sss_front = zone_mean(extra["sss_front"].values, labels, ids)
    cell_share = np.gradient(lat)[:, None] * np.gradient(lon)[None, :] / TRAFFIC_CELL ** 2  # pixel's share of a 0.1° cell
    traffic = {name: ndimage.sum(extra[f"{name}_hours"].values * cell_share, labels, ids) for name in ["fishing", "merchant", "effort"]}

    zones = []
    for label, area, s, c, g, fkm, cfkm, sla, edge, w, up, sal, sfront, fish_h, merch_h, effort_h in zip(ids, areas, mean_sst, mean_chl, mean_grad, front_km, chl_front_km, sla_cm, eddy_edge, wind, upwelling, sss, sss_front, traffic["fishing"], traffic["merchant"], traffic["effort"]):
        rows, cols = np.nonzero(labels[boxes[label - 1]] == label)
        plat = lat[boxes[label - 1][0]][rows]
        plon = lon[boxes[label - 1][1]][cols]
        zlat, zlon = nearest_pixel(plat, plon, plat.mean(), plon.mean())
        points = []
        for plat_, plon_ in tile_points(plat, plon):
            kn, to = current(point_value(extra["u_current"], plat_, plon_), point_value(extra["v_current"], plat_, plon_))
            merchant = point_value(extra["merchant_hours"], plat_, plon_)
            points.append({
                **advisory(plat_, plon_, depth),
                "wind_ms": rounded(point_value(extra["wind_ms"], plat_, plon_), 1),
                "current_kn": kn,
                "current_to": to,
                "merchant_hours": round(merchant),
                "in_lane": merchant >= LANE_HOURS,
            })
        closest = min(points, key=lambda pt: pt["distance_km"])
        if closest["distance_km"] > MAX_HARBOUR_KM:
            continue
        # region of most points in harbour range, not of the closest point alone: a zone along several coasts touches many regions
        near = [pt for pt in points if pt["distance_km"] <= MAX_HARBOUR_KM]
        region = Counter(HARBOURS[pt["harbour"]][2] for pt in near).most_common(1)[0][0]
        closest = min((pt for pt in near if HARBOURS[pt["harbour"]][2] == region), key=lambda pt: pt["distance_km"])
        zone_id = len(zones) + 1
        points = [{"zone_id": zone_id, "point": n + 1, "region": region, **pt} for n, pt in enumerate(points)]
        zones.append({
            "id": zone_id,
            "region": region,
            "lat": round(zlat, 3),
            "lon": round(zlon, 3),
            "area_km2": round(float(area), 1),
            "sst": round(float(s), 2),
            "chl": round(float(c), 3),
            "grad": round(float(g), 3),
            "front_km": round(float(fkm), 1),
            "chl_front_km": round(float(cfkm), 1),
            "sla_cm": rounded(sla, 1),
            "eddy": eddy(sla),
            "eddy_edge": rounded(edge, 2),
            "wind_ms": rounded(w, 1),
            "upwelling_m_day": rounded(up, 2),
            "sss": rounded(sal, 2),
            "sss_front": rounded(sfront, 2),
            "fishing_hours": round(float(fish_h), 1),
            "merchant_hours": round(float(merch_h), 1),
            "effort_hours": round(float(effort_h), 1),
            "depth_m": int(depth.sel(latitude=zlat, longitude=zlon, method="nearest")),
            "harbour": closest["harbour"],
            "bearing": closest["bearing"],
            "distance_km": closest["distance_km"],
            "advisory": closest["advisory"],
            "geometry": outline(labels, label, boxes[label - 1], lat, lon),
            "all_points": points,
            "label": label,
        })

    return rank_zones(zones, {name: SCORES[RANKING[name]] for name in REGIONS}, max_points)


def rank_zones(zones, score, max_points):
    """Rank zones per region by score (one function, or region -> function); give advisory points in rank order up to max_points per region."""
    for name in REGIONS:
        key = score[name] if isinstance(score, dict) else score
        ranked = sorted((z for z in zones if z["region"] == name), key=key, reverse=True)
        budget = max_points[name]
        for n, z in enumerate(ranked):
            z["strength"] = round(strength(z), 1)
            z["rank"] = n + 1
            points = sorted(z["all_points"], key=lambda pt: pt["distance_km"])
            if budget is not None:
                points = points[:budget]
                budget -= len(points)
            z["point_list"] = [{**pt, "rank": n + 1} for pt in points]
            z["points"] = len(points)
    return zones


FIELDS = ["id", "region", "rank", "lat", "lon", "area_km2", "sst", "chl", "grad", "front_km", "chl_front_km", "sla_cm", "eddy", "eddy_edge", "wind_ms", "upwelling_m_day", "sss", "sss_front", "fishing_hours", "merchant_hours", "effort_hours", "strength", "depth_m", "points", "harbour", "bearing", "distance_km", "advisory"]
POINT_FIELDS = ["zone_id", "point", "region", "rank", "lat", "lon", "depth_m", "harbour", "bearing", "distance_km", "wind_ms", "current_kn", "current_to", "merchant_hours", "in_lane", "route_km", "lane_km", "eez_km", "advisory"]


def write_tables(out, zones, sst_date, chl_date, chl_days, extra_dates):
    rows = [{k: z[k] for k in FIELDS} for z in zones]
    points = [pt for z in zones for pt in z["point_list"]]
    with open(out / "zones.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    with open(out / "points.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=POINT_FIELDS, extrasaction="ignore")  # the route line goes to the GeoJSON only
        writer.writeheader()
        writer.writerows(points)

    features = [
        {
            "type": "Feature",
            "geometry": z["geometry"],
            "properties": row,
        }
        for z, row in zip(zones, rows)
    ] + [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [pt["lon"], pt["lat"]]},
            "properties": {"kind": "point", **pt},
        }
        for pt in points
    ]
    with open(out / "zones.geojson", "w") as f:
        json.dump({
            "type": "FeatureCollection",
            "sst_date": sst_date,
            "chl_date": chl_date,
            "chl_source": "weekly" if chl_days is None else "median",
            "chl_days": chl_days or [],
            "extra_dates": extra_dates,
            "features": features,
        }, f)


def plot_region(out, date, name, sst, chl, labels, zones):
    lat_min, lat_max, lon_min, lon_max = REGIONS[name]
    box = dict(latitude=slice(lat_min, lat_max), longitude=slice(lon_min, lon_max))
    s = sst.sel(**box)
    c = chl.sel(**box)
    z = sst.copy(data=labels > 0).sel(**box)

    fig, ax = plt.subplots(figsize=(8, 8), constrained_layout=True)
    s.plot(ax=ax, cmap="RdYlBu_r", cbar_kwargs={"label": "SST (°C)", "shrink": 0.7})
    chl_min = THRESHOLDS[name][1]
    ax.contour(c.longitude, c.latitude, c >= chl_min, levels=[0.5], colors="green", linewidths=0.6)
    ax.contourf(z.longitude, z.latitude, z, levels=[0.5, 1.5], colors="none", hatches=["////"])
    ax.contour(z.longitude, z.latitude, z, levels=[0.5], colors="black", linewidths=1)
    for zone in zones:
        if zone["region"] == name:
            ax.annotate(str(zone["id"]), (zone["lon"], zone["lat"]), fontsize=7, fontweight="bold")
    ax.set_aspect("equal")
    ax.set_title(f"{name} — {date}\nblack: PFZ, green: chl ≥ {chl_min} mg/m³")
    slug = name.lower().replace(" & ", "_").replace(" ", "_")
    fig.savefig(out / f"{slug}.png", dpi=110)
    plt.close(fig)


def plot_check(out, date, sst, grad, grad_min, chl, pfz):
    fig, axes = plt.subplots(1, 3, figsize=(18, 6), constrained_layout=True)

    sst.plot(ax=axes[0], cmap="RdYlBu_r", cbar_kwargs={"label": "SST (°C)"})
    axes[0].contour(sst.longitude, sst.latitude, grad >= grad_min, levels=[0.5], colors="k", linewidths=0.4)
    axes[0].set_title("SST + fronts (per-region gradient threshold)")

    np.log10(chl).plot(ax=axes[1], cmap="viridis", vmin=LOG_CHL_RANGE[0], vmax=LOG_CHL_RANGE[1], cbar_kwargs={"label": "log10 chl (mg/m³)"})
    axes[1].set_title("Chlorophyll-a")

    land = sst.isnull()
    land.where(land).plot(ax=axes[2], cmap="Greys", add_colorbar=False, vmin=0, vmax=2)
    pfz.where(pfz).plot(ax=axes[2], cmap="autumn", add_colorbar=False)
    axes[2].set_title("PFZ mask (front AND productive water)")

    for ax in axes:
        ax.set_aspect("equal")
    fig.suptitle(date)
    fig.savefig(out / "check.png", dpi=110)
    plt.close(fig)


def mercator_rows(da, step=OVERLAY_STEP):
    lat = da.latitude.values
    y = np.log(np.tan(np.pi / 4 + np.deg2rad(lat) / 2))
    target = np.rad2deg(2 * np.arctan(np.exp(np.linspace(y[0], y[-1], len(lat) // step))) - np.pi / 2)
    return da.sel(latitude=target, method="nearest").isel(longitude=slice(None, None, step))


def write_overlays(out, sst, chl, sla_cm):
    plt.imsave(out / "sst.png", mercator_rows(sst).values[::-1], cmap="RdYlBu_r", vmin=SST_RANGE[0], vmax=SST_RANGE[1])
    log_chl = np.log10(mercator_rows(chl).values[::-1])
    plt.imsave(out / "chl.png", log_chl, cmap="viridis", vmin=LOG_CHL_RANGE[0], vmax=LOG_CHL_RANGE[1])
    write_eddy_overlay(out, sla_cm)


def write_eddy_overlay(out, sla_cm):
    # sea level is 0.25°, so a quarter of the overlay resolution loses nothing
    plt.imsave(out / "eddy.png", mercator_rows(sla_cm).values[::-4, ::4], cmap="RdBu_r", vmin=-SLA_RANGE, vmax=SLA_RANGE)


def write_traffic_overlays(out, traffic):
    """fishing.png: log10 vessel-hours per 0.1° cell, cells without traffic transparent;
    merchant.png: the same for shipping lanes only (cells with at least LANE_HOURS)."""
    for name, cmap, low in [("fishing", "Oranges", 0), ("merchant", "RdPu", LANE_HOURS)]:
        grid = mercator_rows(traffic[name], 1)
        log_hours = np.log10(grid.where(grid >= max(low, 1)).values[::-1])
        plt.imsave(out / f"{name}.png", log_hours, cmap=cmap, vmin=TRAFFIC_RANGE[0], vmax=TRAFFIC_RANGE[1])


def effort_check(sst_date, sst, ocean, labels, zones, effort):
    """Per region: share of AIS fishing effort inside zones with advisory points against their share of the sea
    (ocean within MAX_HARBOUR_KM of the region's harbours); written to validation/effort.csv."""
    lon, lat = np.meshgrid(sst.longitude.values, sst.latitude.values)
    nearest, km = sea.nearest(lat, lon)
    region_of = np.array([h[2] for h in HARBOURS.values()])[nearest]
    cell_km2 = (np.gradient(sst.latitude.values)[:, None] * KM_PER_DEG) * (np.gradient(sst.longitude.values)[None, :] * KM_PER_DEG * np.cos(np.deg2rad(lat)))
    effort_px = effort.values * np.gradient(sst.latitude.values)[:, None] * np.gradient(sst.longitude.values)[None, :] / TRAFFIC_CELL ** 2
    rows = []
    for name in REGIONS:
        sea_px = ocean.values & (region_of == name) & (km <= MAX_HARBOUR_KM)
        zone_px = np.isin(labels, [z["label"] for z in zones if z["region"] == name and z["points"] > 0])
        sea_km2, zone_km2 = cell_km2[sea_px].sum(), cell_km2[zone_px].sum()
        sea_h, zone_h = effort_px[sea_px].sum(), effort_px[zone_px].sum()
        rows.append({
            "date": sst_date,
            "region": name,
            "sea_km2": round(sea_km2),
            "zone_km2": round(zone_km2),
            "effort_hours": round(sea_h, 1),
            "zone_effort_hours": round(zone_h, 1),
            "area_share": round(zone_km2 / sea_km2, 3),
            "effort_share": round(zone_h / sea_h, 3) if sea_h else None,
            "ratio": round(zone_h / sea_h / (zone_km2 / sea_km2), 2) if sea_h and zone_km2 else None,
        })
    path = Path("validation/effort.csv")
    old = [r for r in csv.DictReader(open(path))] if path.exists() else []
    rows = sorted([r for r in old if r["date"] != sst_date] + rows, key=lambda r: (r["date"], list(REGIONS).index(r["region"])))
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def run(sst_date, chl_date, chl_days=None):
    out = Path("outputs") / sst_date
    out.mkdir(parents=True, exist_ok=True)

    sst, chl, depth = load(sst_date, chl_date, chl_days)
    extra, extra_dates = load_extra(sst_date, sst)
    eez = eez_mask(sst)
    ocean = sst.notnull() & eez
    grad = gradient(sst)
    grad_min, chl_min = threshold_grids(sst)
    pfz = (grad >= grad_min) & (chl >= chl_min) & ocean
    labels, ids = label_zones(pfz, ocean)
    zones = describe_zones(sst, chl, depth, grad, pfz, labels, ids, extra)
    traffic = load_traffic(sst_date)[0]
    add_routes(zones, sst, eez, traffic["merchant"])

    plot_check(out, sst_date, sst, grad, grad_min, chl, pfz)
    write_tables(out, zones, sst_date, chl_date, chl_days, extra_dates)
    write_overlays(out, sst, chl, extra["sla_cm"])
    write_traffic_overlays(out, traffic)
    effort_check(sst_date, sst, ocean, labels, zones, extra["effort_hours"])
    for name in REGIONS:
        plot_region(out, sst_date, name, sst, chl, labels, zones)

    source = "weekly" if chl_days is None else f"median of {len(chl_days)} daily files"
    print(f"{len(zones)} zones written to {out} (chlorophyll {chl_date}, {source})")
    for name in REGIONS:
        count = sum(z["region"] == name for z in zones)
        print(f"  {name}: {count}")
    return zones


if __name__ == "__main__":
    run(sys.argv[1], sys.argv[2])
