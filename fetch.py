import base64
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import date, timedelta
from http.client import HTTPException
from pathlib import Path

import xarray as xr

from regions import BBOX

SST_URL = "https://coastwatch.pfeg.noaa.gov/erddap/griddap/jplMURSST41.nc"
ETOPO_URL = "https://coastwatch.pfeg.noaa.gov/erddap/griddap/etopo180.nc"
# used only when PFEG fails: the same MUR v4.1 files from NASA PO.DAAC (free Earthdata login in EARTHDATA_USERNAME
# and EARTHDATA_PASSWORD), and ETOPO 2022 (also 1 arc-minute) from the CoastWatch Pacific node
CMR_URL = "https://cmr.earthdata.nasa.gov/search/granules.json?short_name=MUR-JPL-L4-GLOB-v4.1&sort_key=-start_date&page_size=1"
EARTHDATA_TOKEN_URL = "https://urs.earthdata.nasa.gov/api/users/find_or_create_token"
NASA_SST_URL = "https://opendap.earthdata.nasa.gov/collections/C1996881146-POCLOUD/granules/{day}090000-JPL-L4_GHRSST-SSTfnd-MUR-GLOB-v02.0-fv04.1.dap.nc4"
ETOPO_FALLBACK_URL = "https://oceanwatch.pifsc.noaa.gov/erddap/griddap/ETOPO_2022_v1_60s.nc"
FAILED = (OSError, HTTPException)  # URLError, HTTPError, resets and timeouts; dropped chunked responses
TIMEOUT = 300  # s without any data; PFEG sometimes accepts a request and never answers
DATES_TIMEOUT = 60  # the same for the short date queries
CHL_URL = "https://coastwatch.noaa.gov/erddap/griddap/noaacwN20VIIRSchlaWeekly.nc"
COASTWATCH = "https://coastwatch.noaa.gov/erddap/griddap/"
PFEG = "https://coastwatch.pfeg.noaa.gov/erddap/griddap/"
# daily chlorophyll, same variable and 0.0375° grid: sensor -> dataset
CHL_DAILY = {
    "n20": "noaacwN20VIIRSchlaDaily",  # NOAA-20 VIIRS
    "npp": "noaacwNPPVIIRSchlaDaily",  # S-NPP VIIRS
    "s3a": "noaacwS3AOLCIchlaDaily",  # Sentinel-3A OLCI
    "s3b": "noaacwS3BOLCIchlaDaily",  # Sentinel-3B OLCI
}
CHL_DAYS = 7  # daily composite window, ending at the SST date
# other ocean parameters, daily: name -> (dataset URL, variables, index for the extra altitude axis or "", days averaged)
EXTRA = {
    "sla": (f"{COASTWATCH}noaacwBLENDEDsshDaily", ["sla"], "", 1),
    "wind": (f"{PFEG}erdQCwindproducts3day", ["wind_speed", "ekman_upwelling"], "[(10.0)]", 1),  # Metop-C ASCAT, 3-day
    "cur": (f"{COASTWATCH}noaacwBLENDEDNRTcurrentsDaily", ["u_current", "v_current"], "", 1),  # geostrophic, altimetry
    "sss": (f"{COASTWATCH}noaacwSMAPsssDaily", ["sss"], "[(0.0)]", 3),  # SMAP; one day covers 40 - 85% of the sea, 3 days ~97%
}
EXTRA_LOOKBACK_DAYS = 10
# AIS traffic, Global Fishing Watch 4Wings API (token in GFW_TOKEN): name -> (dataset, vessel type filter or None)
GFW_URL = "https://gateway.api.globalfishingwatch.org/v3/4wings/report"
TRAFFIC = {
    "fishing": ("public-global-presence:latest", "vessel_type in ('fishing')"),
    "merchant": ("public-global-presence:latest", "vessel_type in ('cargo','passenger')"),
    "effort": ("public-global-fishing-effort:latest", None),  # apparent fishing hours
}
TRAFFIC_DAYS = 7  # ending on the newest GFW day on or before the SST date (GFW lags ~4 days)


def download(url, path):
    if path.exists():
        print(f"exists: {path}")
        return
    print(f"downloading: {path}")
    part = path.with_name(path.name + ".part")  # a dropped download must not pass for a complete file on the next try
    save(url, part)
    part.replace(path)


def save(request, path):
    with urllib.request.urlopen(request, timeout=TIMEOUT) as r:
        body = r.read()  # raises IncompleteRead when the connection drops
    path.write_bytes(body)


def erddap_dates(url):
    with urllib.request.urlopen(url, timeout=DATES_TIMEOUT) as r:
        lines = r.read().decode().splitlines()[2:]
    return [line[:10] for line in lines]


def newest_sst_date():
    try:
        return erddap_dates(f"{SST_URL.removesuffix('.nc')}.csv?time[(last)]")[0]
    except FAILED as e:
        print(f"WARNING: PFEG gives no SST dates ({e}), asking NASA")
    with urllib.request.urlopen(CMR_URL, timeout=TIMEOUT) as r:
        title = json.load(r)["feed"]["entry"][0]["title"]  # 20261227090000-JPL-...
    return f"{title[:4]}-{title[4:6]}-{title[6:8]}"


def earthdata_token():
    login = f"{os.environ['EARTHDATA_USERNAME']}:{os.environ['EARTHDATA_PASSWORD']}"
    request = urllib.request.Request(
        EARTHDATA_TOKEN_URL, method="POST", headers={"Authorization": f"Basic {base64.b64encode(login.encode()).decode()}"}
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as r:
        return json.load(r)["access_token"]


def fetch_sst_nasa(sst_date, path):
    """MUR SST from NASA, saved like PFEG's file: same pixels (every 2nd), °C, dimensions time, latitude, longitude."""
    lat_min, lat_max, lon_min, lon_max = BBOX
    # global 0.01° grid starting at 89.99° S, 179.99° W
    rows = f"[{round((lat_min + 89.99) * 100)}:2:{round((lat_max + 89.99) * 100)}]"
    cols = f"[{round((lon_min + 179.99) * 100)}:2:{round((lon_max + 179.99) * 100)}]"
    query = urllib.parse.quote(f"/analysed_sst[0:1:0]{rows}{cols};/lat{rows};/lon{cols}", safe="")
    request = urllib.request.Request(f"{NASA_SST_URL.format(day=sst_date.replace('-', ''))}?dap4.ce={query}")
    request.add_unredirected_header("Authorization", f"Bearer {earthdata_token()}")  # not passed on to other hosts
    print(f"downloading from NASA: {path}")
    raw = path.with_name(path.name + ".nasa")
    save(request, raw)
    convert_nasa_sst(raw, sst_date, path)
    raw.unlink()


def convert_nasa_sst(raw, sst_date, path):
    lat_min, lat_max, lon_min, lon_max = BBOX
    with xr.open_dataset(raw, engine="netcdf4") as ds:
        lat, lon = ds["lat"].values.astype("float64").round(2), ds["lon"].values.astype("float64").round(2)
        celsius = ds["analysed_sst"].values.reshape(1, len(lat), len(lon)) - 273.15
    corners = tuple(float(v) for v in (lat[0], lat[-1], lon[0], lon[-1]))
    if corners != (lat_min, lat_max, lon_min, lon_max):
        raise OSError(f"NASA SST covers {corners}, not {BBOX}")
    coords = {"time": [xr.date_range(f"{sst_date}T09:00", periods=1)[0]], "latitude": lat, "longitude": lon}
    part = path.with_name(path.name + ".part")
    xr.Dataset({"analysed_sst": (("time", "latitude", "longitude"), celsius, {"units": "degree_C"})}, coords).to_netcdf(part)
    part.replace(path)


def fetch_etopo_fallback(path):
    lat_min, lat_max, lon_min, lon_max = BBOX
    raw = path.with_name(path.name + ".pifsc")
    save(f"{ETOPO_FALLBACK_URL}?z[({lat_min}):1:({lat_max})][({lon_min}):1:({lon_max})]", raw)
    part = path.with_name(path.name + ".part")
    with xr.open_dataset(raw) as ds:
        ds[["z"]].rename(z="altitude").to_netcdf(part)
    part.replace(path)
    raw.unlink()


def daily_chl_days(sst_date):
    """(sensor, date) of every daily chlorophyll file in the CHL_DAYS window ending at sst_date."""
    end = date.fromisoformat(sst_date)
    start = end - timedelta(days=CHL_DAYS - 1)
    days = []
    for sensor, dataset in CHL_DAILY.items():
        times = erddap_dates(f"{COASTWATCH}{dataset}.csv?time[({start - timedelta(days=60)}):1:(last)]")
        days += [(sensor, d) for d in times if start.isoformat() <= d <= sst_date]
    return days


def fetch_daily_chl(sst_date):
    lat_min, lat_max, lon_min, lon_max = BBOX
    days = daily_chl_days(sst_date)
    for sensor, d in days:
        chl = f"chlor_a[({d})][(0.0)][({lat_min}):1:({lat_max})][({lon_min}):1:({lon_max})]"
        download(f"{COASTWATCH}{CHL_DAILY[sensor]}.nc?{chl}", Path("data") / f"chl_daily_{sensor}_{d}.nc")
    return days


def fetch_extra(name, sst_date):
    """Newest days on or before sst_date of an EXTRA dataset, saved as data/<name>_<sst_date>.nc."""
    url, variables, alt, n = EXTRA[name]
    start = date.fromisoformat(sst_date) - timedelta(days=EXTRA_LOOKBACK_DAYS)
    days = [d for d in erddap_dates(f"{url}.csv?time[({start}):1:(last)]") if d <= sst_date][-n:]
    lat_min, lat_max, lon_min, lon_max = BBOX
    box = f"[({days[0]}):1:({days[-1]})]{alt}[({lat_min}):1:({lat_max})][({lon_min}):1:({lon_max})]"
    query = ",".join(f"{v}{box}" for v in variables)
    download(f"{url}.nc?{query}", Path("data") / f"{name}_{sst_date}.nc")


def gfw_report(dataset, vessel_filter, start, end, box, temporal="ENTIRE"):
    """4Wings report rows (lat, lon = 0.1° cell centre, hours) for days start .. end - 1 in box (lat_min, lat_max, lon_min, lon_max)."""
    params = {
        "format": "JSON",
        "datasets[0]": dataset,
        "spatial-resolution": "LOW",
        "temporal-resolution": temporal,
        "date-range": f"{start},{end}",
    }
    if vessel_filter:
        params["filters[0]"] = vessel_filter
    lat_min, lat_max, lon_min, lon_max = box
    ring = [[lon_min, lat_min], [lon_max, lat_min], [lon_max, lat_max], [lon_min, lat_max], [lon_min, lat_min]]
    request = urllib.request.Request(
        f"{GFW_URL}?{urllib.parse.urlencode(params)}",
        data=json.dumps({"geojson": {"type": "Polygon", "coordinates": [ring]}}).encode(),
        # GFW refuses the default Python-urllib agent
        headers={"Authorization": f"Bearer {os.environ['GFW_TOKEN']}", "Content-Type": "application/json", "User-Agent": "india-pfz-zoning"},
    )
    with urllib.request.urlopen(request, timeout=300) as r:
        entries = json.load(r)["entries"][0]
    return list(entries.values())[0] or []


def fetch_traffic(sst_date):
    """Weekly AIS presence (fishing, merchant) and fishing effort on 0.1° cells, saved as data/traffic_<sst_date>.json."""
    path = Path("data") / f"traffic_{sst_date}.json"
    if path.exists():
        print(f"exists: {path}")
        return
    print(f"downloading: {path}")
    sst_day = date.fromisoformat(sst_date)
    # newest day with data: daily presence in a small box off Mumbai
    days = gfw_report(TRAFFIC["merchant"][0], None, sst_day - timedelta(days=14), sst_day + timedelta(days=1), (18.5, 19.5, 72.0, 73.0), "DAILY")
    end = max(date.fromisoformat(r["date"]) for r in days)
    start = end - timedelta(days=TRAFFIC_DAYS - 1)
    data = {"dates": [start.isoformat(), end.isoformat()]}
    for name, (dataset, vessel_filter) in TRAFFIC.items():
        rows = gfw_report(dataset, vessel_filter, start, end + timedelta(days=1), BBOX)
        data[name] = [[r["lat"], r["lon"], r["hours"]] for r in rows]
    json.dump(data, open(path, "w"))


def fetch(sst_date):
    lat_min, lat_max, lon_min, lon_max = BBOX
    data = Path("data")
    data.mkdir(exist_ok=True)

    sst = f"analysed_sst[({sst_date})][({lat_min}):2:({lat_max})][({lon_min}):2:({lon_max})]"
    path = data / f"sst_{sst_date}.nc"
    try:
        download(f"{SST_URL}?{sst}", path)
    except FAILED as e:
        if not (os.environ.get("EARTHDATA_USERNAME") and os.environ.get("EARTHDATA_PASSWORD")):
            print("no NASA fallback: EARTHDATA_USERNAME and EARTHDATA_PASSWORD are not set")
            raise
        print(f"WARNING: no SST from PFEG ({e}), trying NASA")
        fetch_sst_nasa(sst_date, path)

    etopo = f"altitude[({lat_min}):1:({lat_max})][({lon_min}):1:({lon_max})]"
    path = data / "etopo.nc"
    try:
        download(f"{ETOPO_URL}?{etopo}", path)
    except FAILED as e:
        print(f"WARNING: no depth from PFEG ({e}), using ETOPO 2022")
        fetch_etopo_fallback(path)


def fetch_chl(chl_date):
    lat_min, lat_max, lon_min, lon_max = BBOX
    chl = f"chlor_a[({chl_date})][(0.0)][({lat_min}):1:({lat_max})][({lon_min}):1:({lon_max})]"
    download(f"{CHL_URL}?{chl}", Path("data") / f"chl_n20_{chl_date}.nc")


if __name__ == "__main__":
    fetch(sys.argv[1])
    fetch_chl(sys.argv[2])
