"""Gather independent evidence to score the detector on real data (run by fetch-labels.yml).

Writes small files to data/labels/, none of it derived from the detector itself:

  listings/<id>.json        every file NREL has for the site (to spot inverter-level data)
  <id>/inverter.parquet     NIST sites: the inverter's own fault codes, operating status,
                            enclosure door switch and inverter AC power, 15-minute
  <id>/prize_extra/         2107: daily summaries of any prize file the pipeline skips
  noaa/<id>.csv             nearest GHCN-Daily stations: snow depth, snowfall, rain, temps

Usage: python scripts/fetch_labels.py
"""

from __future__ import annotations

import io
import json
import math
import re
import sys
import urllib.request
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from solarmon import ingest  # noqa: E402
from solarmon.config import get_site, load_sites  # noqa: E402
from solarmon.load import load_site  # noqa: E402

OUT = ROOT / "data" / "labels"
# Sensor names worth keeping: anything an operator would read as an event record
LABEL_SENSORS = re.compile(r"Fault|Status|Warn|DoorOpen|NumActive|InvPAC|InvPDC|InvEtot", re.I)
NOAA = "https://www.ncei.noaa.gov/pub/data/ghcn/daily"
NOAA_ACCESS = "https://www.ncei.noaa.gov/data/global-historical-climatology-network-daily/access"


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- listings

def listings(client) -> None:
    for sid, site in load_sites().items():
        try:
            if site.source == "prize":
                objs = ingest.list_keys(f"pvdaq/2023-solar-data-prize/{sid}_OEDI/", client)
            else:
                objs = ingest.site_objects(site, client=client)
            rows = [{"key": o["Key"], "mb": round(o["Size"] / 1e6, 2)} for o in objs]
            if site.source != "prize":  # thousands of daily files: summarise by year
                by_year = pd.Series([r["mb"] for r in rows],
                                    index=[re.search(r"year=(\d+)", r["key"]).group(1) if "year=" in r["key"]
                                           else "other" for r in rows])
                rows = {"files": len(rows), "mb_by_year": by_year.groupby(level=0).sum().round(1).to_dict()}
            (OUT / "listings").mkdir(parents=True, exist_ok=True)
            (OUT / "listings" / f"{sid}.json").write_text(json.dumps(rows, indent=1) + "\n")
            log(f"listing {sid}: ok")
        except Exception as e:  # noqa: BLE001
            log(f"listing {sid}: {type(e).__name__}: {e}")


# --------------------------------------------------------------------------- NIST inverter logs

def metric_table(sid: int) -> pd.DataFrame:
    """metric_id -> sensor_name, from the column report the update job committed."""
    text = (ROOT / "data" / "processed" / str(sid) / "inspect.md").read_text()
    rows = re.findall(r"^\s+(\d+)\s+(\S+)\s", text.split("## Columns in the sample")[0], re.M)
    return pd.DataFrame(rows, columns=["metric_id", "sensor_name"])


def inverter_logs(sid: int) -> None:
    site = get_site(sid)
    table = metric_table(sid)
    keep = table[table["sensor_name"].str.contains(LABEL_SENSORS)]
    if keep.empty:
        log(f"inverter {sid}: no fault/status channels")
        return
    if not any(site.raw_dir.rglob("*.parquet")):
        log(f"inverter {sid}: raw data not cached, downloading")
        ingest.download_site(sid)
    cols = {name: f"metric_{mid}" for mid, name in zip(keep["metric_id"], keep["sensor_name"])}
    raw = load_site(site, columns=cols, freq=None)  # raw resolution: codes mustn't be averaged
    power = [c for c in raw.columns if re.search(r"InvP|Etot", c)]
    agg = {c: ("mean" if c in power else "max") for c in raw.columns}
    df = raw.resample("15min").agg(agg)
    if "DoorOpen_Min" in raw:  # min over the logger interval; keep both views of the switch
        df["DoorOpen_min15"] = raw["DoorOpen_Min"].resample("15min").min()
    df = df.dropna(how="all").astype("float32")
    dest = OUT / str(sid)
    dest.mkdir(parents=True, exist_ok=True)
    df.to_parquet(dest / "inverter.parquet", compression="zstd")
    log(f"inverter {sid}: {len(df):,} rows, columns {list(df.columns)}")


# --------------------------------------------------------------------------- 2107 extra files

def prize_extras(sid: int, client, max_mb: float = 800) -> None:
    """Download prize files the pipeline skips and keep a daily summary of each column."""
    from solarmon.update import INCLUDE
    objs = ingest.list_keys(f"pvdaq/2023-solar-data-prize/{sid}_OEDI/data/", client)
    meta = f"pvdaq/2023-solar-data-prize/{sid}_OEDI/metadata/{sid}_system_metadata.json"
    (OUT / str(sid)).mkdir(parents=True, exist_ok=True)
    client.download_file(ingest.BUCKET, meta, str(OUT / str(sid) / "system_metadata.json"))
    extra = [o for o in objs if not o["Key"].endswith("/") and o["Size"] > 0
             and not o["Key"].endswith("_v1.csv")  # same size as the main file: a duplicate
             and not any(s in o["Key"].rsplit("/", 1)[-1] for s in INCLUDE)]
    if not extra:
        log(f"prize {sid}: no extra data files")
        return
    dest = OUT / str(sid) / "prize_extra"
    dest.mkdir(parents=True, exist_ok=True)
    total = 0.0
    for o in sorted(extra, key=lambda o: o["Size"]):
        mb = o["Size"] / 1e6
        if total + mb > max_mb:
            log(f"prize {sid}: skipping {o['Key']} ({mb:.0f} MB, over budget)")
            continue
        total += mb
        name = o["Key"].rsplit("/", 1)[-1]
        local = ROOT / "data" / "raw" / "prize_extra" / name
        local.parent.mkdir(parents=True, exist_ok=True)
        if not local.exists():
            client.download_file(ingest.BUCKET, o["Key"], str(local))
        df = pd.read_csv(local, low_memory=False)
        tcol = next((c for c in df.columns if re.search(r"time|date|measured", c, re.I)), df.columns[0])
        df[tcol] = pd.to_datetime(df[tcol], errors="coerce")
        df = df.dropna(subset=[tcol]).set_index(tcol).sort_index()
        num = df.apply(pd.to_numeric, errors="coerce").dropna(axis=1, how="all")
        # Daily max, min and non-null count: enough to see an inverter going to zero or a code appearing
        daily = num.resample("D").agg(["max", "min", "count"])
        daily.columns = [f"{c}__{s}" for c, s in daily.columns]
        midday = num.between_time("10:00", "14:00").resample("D").mean().add_suffix("__midday_mean")
        daily = daily.join(midday)
        stem = name.rsplit(".", 1)[0]
        daily.astype("float32").to_parquet(dest / f"{stem}_daily.parquet", compression="zstd")
        (dest / f"{stem}_columns.txt").write_text("\n".join(map(str, df.columns)) + "\n")
        log(f"prize {sid}: {name} -> {daily.shape[1]} daily columns, {num.shape[1]} numeric channels")


# --------------------------------------------------------------------------- NOAA weather

def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "solarmon-labels (github.com/mam084)"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def _km(lat1, lon1, lat2, lon2) -> float:
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return 12742 * math.asin(math.sqrt(a))


def noaa(n_stations: int = 3, radius_km: float = 40) -> None:
    inv = pd.read_fwf(io.BytesIO(_get(f"{NOAA}/ghcnd-inventory.txt")), header=None,
                      colspecs=[(0, 11), (12, 20), (21, 30), (31, 35), (36, 40), (41, 45)],
                      names=["id", "lat", "lon", "element", "first", "last"])
    names = pd.read_fwf(io.BytesIO(_get(f"{NOAA}/ghcnd-stations.txt")), header=None,
                        colspecs=[(0, 11), (38, 40), (41, 71)], names=["id", "state", "name"]).set_index("id")
    (OUT / "noaa").mkdir(parents=True, exist_ok=True)
    chosen = {}
    for sid, site in load_sites().items():
        meta = ROOT / "data" / "processed" / str(sid) / "meta.json"
        if not meta.exists():
            continue
        m = json.loads(meta.read_text())
        y0, y1 = int(m["data_start"][:4]), int(m["data_end"][:4])
        near = inv[(inv["lat"].sub(site.latitude).abs() < 0.5) & (inv["lon"].sub(site.longitude).abs() < 0.6)].copy()
        near["km"] = [_km(site.latitude, site.longitude, a, b) for a, b in zip(near["lat"], near["lon"])]
        near = near[near["km"] <= radius_km]
        cover = near[(near["first"] <= y0) & (near["last"] >= y1)]
        need = ["PRCP", "SNWD"] if site.latitude > 36 and sid != 2107 else ["PRCP"]
        ok = cover.groupby("id").filter(lambda g: set(need) <= set(g["element"]))
        ids = ok.groupby("id")["km"].first().sort_values().head(n_stations)
        frames = []
        for st, km in ids.items():
            try:
                raw = pd.read_csv(io.BytesIO(_get(f"{NOAA_ACCESS}/{st}.csv")), low_memory=False)
            except Exception as e:  # noqa: BLE001
                log(f"noaa {sid}: {st} failed ({e})")
                continue
            raw["DATE"] = pd.to_datetime(raw["DATE"])
            raw = raw[(raw["DATE"].dt.year >= y0) & (raw["DATE"].dt.year <= y1)]
            keep = [c for c in ("PRCP", "SNOW", "SNWD", "TMAX", "TMIN") if c in raw.columns]
            frames.append(raw[["STATION", "DATE", *keep]].assign(KM=round(km, 1)))
            chosen.setdefault(sid, []).append({"station": st, "km": round(km, 1),
                                               "name": str(names["name"].get(st, "")).strip()})
        if frames:
            pd.concat(frames).to_csv(OUT / "noaa" / f"{sid}.csv", index=False)
            log(f"noaa {sid}: {[c['station'] for c in chosen[sid]]}")
        else:
            log(f"noaa {sid}: no station within {radius_km} km with {need} for {y0}-{y1}")
    (OUT / "noaa" / "stations.json").write_text(json.dumps(chosen, indent=1) + "\n")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    client = ingest.s3_client()
    steps = [("listings", lambda: listings(client)), ("inverter 4902", lambda: inverter_logs(4902)),
             ("inverter 4903", lambda: inverter_logs(4903)), ("prize 2107", lambda: prize_extras(2107, client)),
             ("noaa", noaa)]
    only = set(sys.argv[1:])  # e.g. `prize 2107` to rerun one step
    steps = [(n, f) for n, f in steps if not only or n in only or n.split()[0] in only]
    for name, fn in steps:
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - keep going; the log says what failed
            import traceback
            log(f"STEP {name} FAILED: {type(e).__name__}: {e}")
            traceback.print_exc()


if __name__ == "__main__":
    main()
