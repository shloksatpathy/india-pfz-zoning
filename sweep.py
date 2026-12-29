import csv
import gzip
import itertools
import sys
import time
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

import fetch
import pfz
import run
import validate
from regions import REGIONS

GRADS = [0.03, 0.05, 0.07, 0.10]  # °C/km
CHLS = [0.2, 0.3, 0.5, 1.0, 2.0]  # mg/m³
SCORES = pfz.SCORES
CAPS = [5, 10, 20, None]  # advisory points per region; None = no cap
MAX_DAY_POINTS = 30  # mean advisory points a day per region, at most, for a combination to be chosen
FACTORS = {"x_chl_front", "x_eddy", "x_upwelling", "x_sss_front", "x_all"}
PHASE1 = (0.05, 0.3, "grad_x_front", "all")
OUT = "validation/sweep.csv.gz"
FETCH_WAITS = [60, 300]  # s between download tries; PFEG ERDDAP drops connections at times


def fetch_days(days):
    """SST, the ocean parameters and the chlorophyll the run.choose_chl rule picks, for each day; returns day -> (chl_date, chl_days)."""
    start = date.fromisoformat(min(days)) - timedelta(days=run.CHL_LOOKBACK_DAYS)
    weekly = fetch.erddap_dates(run.CHL_TIMES.format(start=start))
    chosen = {}
    missing = defaultdict(list)
    for day in days:
        for wait in [*FETCH_WAITS, None]:
            missing[day] = []
            try:
                fetch.fetch(day)
                for name in fetch.EXTRA:
                    try:
                        fetch.fetch_extra(name, day)
                    except fetch.FAILED as e:  # scored without it; its factor counts as 0 on that day
                        missing[day].append(name)
                        print(f"{day}: no {name} ({e})", flush=True)
                chosen[day] = run.choose_chl(day, max(c for c in weekly if c <= day))
                break
            except fetch.FAILED as e:  # URLError, HTTPError; finished files are kept
                if wait is None:
                    print(f"{day}: skipped, no SST or chlorophyll ({e})", flush=True)
                    break
                print(f"{day}: {e}, next try in {wait} s", flush=True)
                time.sleep(wait)
    gaps = {day: names for day, names in missing.items() if names}
    print(f"days without some ocean parameters: {gaps or 'none'}", flush=True)
    print(f"days skipped: {[d for d in days if d not in chosen] or 'none'}", flush=True)
    return chosen


def sweep(days):
    chosen = fetch_days(days)
    rows = []
    for day in chosen:
        sst, chl, depth = pfz.load(day, *chosen[day])
        ocean = sst.notnull() & pfz.eez_mask(sst)
        grad = pfz.gradient(sst)
        extra = pfz.load_extra(day, sst, traffic=False)[0]
        segments = validate.incois_segments(f"validation/incois/{day}.geojson")
        for g, c in itertools.product(GRADS, CHLS):
            mask = (grad >= g) & (chl >= c) & ocean
            labels, ids = pfz.label_zones(mask, ocean)
            zones = pfz.describe_zones(sst, chl, depth, grad, mask, labels, ids, extra)
            for (score_name, score), cap in itertools.product(SCORES.items(), CAPS):
                pfz.rank_zones(zones, score, {name: cap for name in REGIONS})
                shown = [z for z in zones if z["points"] > 0]
                features = [{"geometry": z["geometry"], "properties": {"region": z["region"]}} for z in shown]
                points = [pt for z in shown for pt in z["point_list"]]
                for r in validate.score(segments, features, points):
                    rows.append({"day": day, "grad_min": g, "chl_min": c, "score": score_name, "cap": cap or "all", **r})
        print(f"{day} done", flush=True)
    if not rows:
        sys.exit(f"no day could be downloaded; {OUT} unchanged")

    with gzip.open(OUT, "wt", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    summarise(rows)


def summarise(rows):
    """Per region, means over the days INCOIS has lines there. Choice: highest hit x precision among
    combinations giving at most MAX_DAY_POINTS points a day; a factor score only where it lowers neither
    hit rate nor precision against grad_x_front at the same thresholds and cap. Phase 1 values shown for comparison."""
    groups = defaultdict(list)
    for r in rows:
        if r["hit_rate"] != "" and r["region"] != "All":
            groups[(r["region"], float(r["grad_min"]), float(r["chl_min"]), r["score"], str(r["cap"]))].append(r)
    means = defaultdict(dict)
    for (region, *combo), rs in groups.items():
        n = len(rs)
        means[region][tuple(combo)] = (n, sum(float(r["hit_rate"]) for r in rs) / n,
                                       sum(float(r["precision"] or 0) for r in rs) / n, sum(int(r["our_points"]) for r in rs) / n)

    print(f"{'region':<24}{'days':>5}  {'grad':>5}{'chl':>5}{'score':>14}{'cap':>5}{'hit':>6}{'prec':>6}{'pts':>5}   phase 1 hit / prec / pts")
    for region, combos in means.items():
        ok = {}
        for (g, c, score, cap), m in combos.items():
            base = combos[(g, c, "grad_x_front", cap)]
            if m[3] <= MAX_DAY_POINTS and (score not in FACTORS or (m[1] >= base[1] and m[2] >= base[2])):
                ok[(g, c, score, cap)] = m
        best = max(ok, key=lambda k: (ok[k][1] * ok[k][2], ok[k][2], k[2] == "grad_x_front"))
        g, c, score, cap = best
        n, hit, prec, pts = ok[best]
        p1 = combos.get(PHASE1, (0, 0, 0, 0))
        print(f"{region:<24}{n:>5}  {g:>5}{c:>5}{score:>14}{cap:>5}{hit:>6.2f}{prec:>6.2f}{pts:>5.0f}   {p1[1]:.2f} / {p1[2]:.2f} / {p1[3]:.0f}")


def read_rows(path=OUT):
    with gzip.open(path, "rt", newline="") as f:
        return list(csv.DictReader(f))


if __name__ == "__main__":
    # sweep.py all: every archived INCOIS day; sweep.py --summary: choose again from validation/sweep.csv.gz
    days = sys.argv[1:]
    if days == ["--summary"]:
        summarise(read_rows())
        sys.exit()
    if days == ["all"]:
        days = sorted(p.stem for p in Path("validation/incois").glob("*.geojson"))
    sweep(days)
