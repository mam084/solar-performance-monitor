"""Daily weather from NOAA's GHCN-Daily network: snow on the ground, snowfall, rain.

The detector uses it for one thing: telling snow-covered panels from a tripped inverter.
Both make (near) zero output on a cold day, and on-site temperature can't separate them.
At site 1430 (Golden, CO), NOAA recorded snow on the ground for 11 "outages" and 12 of 16
"soiling" events before this was added (docs/real_data_validation.md).

The update job refreshes data/raw/weather/<id>.csv before each build; the pipeline reads
it if present and runs without it otherwise (demo builds, offline runs). In production,
any weather API with snow depth would slot in here.

Usage:
    python -m solarmon.weather 1430        # fetch for one site (needs internet)
"""

from __future__ import annotations

import argparse
import io
import math
import urllib.request

import pandas as pd

from . import config
from .config import Site, get_site

GHCN = "https://www.ncei.noaa.gov/pub/data/ghcn/daily"
GHCN_ACCESS = "https://www.ncei.noaa.gov/data/global-historical-climatology-network-daily/access"
MAX_STATIONS = 3
RADIUS_KM = 40


def path(site: Site):
    return config.DATA_DIR / "raw" / "weather" / f"{site.system_id}.csv"


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "solarmon (github.com/mam084/solar-performance-monitor)"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def _km(lat1, lon1, lat2, lon2) -> float:
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(a))


def stations(site: Site, first_year: int, last_year: int) -> pd.DataFrame:
    """Up to MAX_STATIONS nearest stations covering the years, preferring ones that report snow depth."""
    inv = pd.read_fwf(io.BytesIO(_get(f"{GHCN}/ghcnd-inventory.txt")), header=None,
                      colspecs=[(0, 11), (12, 20), (21, 30), (31, 35), (36, 40), (41, 45)],
                      names=["id", "lat", "lon", "element", "first", "last"])
    near = inv[(inv["lat"].sub(site.latitude).abs() < 0.5) & (inv["lon"].sub(site.longitude).abs() < 0.6)]
    near = near[(near["first"] <= first_year) & (near["last"] >= last_year)].copy()
    near["km"] = [_km(site.latitude, site.longitude, a, b) for a, b in zip(near["lat"], near["lon"])]
    near = near[near["km"] <= RADIUS_KM]
    has = near.groupby("id").agg(km=("km", "first"), elements=("element", set))
    has = has[has["elements"].map(lambda e: "PRCP" in e)]
    has["snow"] = has["elements"].map(lambda e: "SNWD" in e)
    return has.sort_values(["snow", "km"], ascending=[False, True]).head(MAX_STATIONS)


def fetch(site: Site, start: str, end: str) -> pd.DataFrame:
    """Daily median across the chosen stations, in mm: snow_depth_mm, snowfall_mm, rain_mm."""
    y0, y1 = int(start[:4]), int(end[:4])
    frames = []
    for st, row in stations(site, y0, y1).iterrows():
        raw = pd.read_csv(io.BytesIO(_get(f"{GHCN_ACCESS}/{st}.csv")), low_memory=False)
        raw["DATE"] = pd.to_datetime(raw["DATE"])
        raw = raw[(raw["DATE"] >= start) & (raw["DATE"] <= end)]
        frames.append(raw[["DATE", *[c for c in ("PRCP", "SNOW", "SNWD") if c in raw]]].assign(station=st))
    if not frames:
        return pd.DataFrame()
    w = pd.concat(frames)
    g = w.groupby("DATE")
    out = pd.DataFrame({"snow_depth_mm": g["SNWD"].median() if "SNWD" in w else None,
                        "snowfall_mm": g["SNOW"].median() if "SNOW" in w else None,
                        # GHCN access files give precipitation in tenths of a millimetre
                        "rain_mm": g["PRCP"].median() / 10 if "PRCP" in w else None,
                        "stations": g["station"].nunique()})
    out.index.name = "date"
    out.attrs["stations"] = sorted(w["station"].unique())
    return out


def refresh(site: Site, start: str, end: str) -> str:
    """Fetch and cache; returns a one-line status. Never raises: weather is optional."""
    try:
        w = fetch(site, start, end)
    except Exception as e:  # noqa: BLE001
        return f"weather: not refreshed ({type(e).__name__}: {e})"
    if w.empty:
        return "weather: no NOAA station within range"
    dest = path(site)
    dest.parent.mkdir(parents=True, exist_ok=True)
    w.to_csv(dest)
    return f"weather: {len(w)} days from {', '.join(w.attrs['stations'])}"


def load(site: Site) -> pd.DataFrame | None:
    p = path(site)
    if not p.exists():
        return None
    return pd.read_csv(p, index_col="date", parse_dates=["date"])


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("system_id", type=int)
    p.add_argument("--start", default=None)
    p.add_argument("--end", default=None)
    args = p.parse_args(argv)
    site = get_site(args.system_id)
    print(refresh(site, args.start or f"{site.years_available[0]}-01-01",
                  args.end or f"{site.years_available[-1]}-12-31"))


if __name__ == "__main__":
    main()
