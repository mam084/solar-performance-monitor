"""Score the detector on real data against evidence it never sees.

Inputs: data/processed/<id>/ (the detector's output) and data/labels/ (from fetch_labels.py).

Three independent sources:
  * Inverter logs (NIST 4902, 4903): the inverter's own fault codes and operating status.
    A sunny 15-minute interval where the inverter reports itself faulted or stopped is a
    logged "down" interval. Recall: of the days the log shows the inverter down for a real
    share of the day, how many fall inside a detected event?
  * Enclosure door switch (NIST): days someone opened the inverter cabinet, i.e. site visits.
  * Per-inverter power (2107): 24 string inverters, each metered. An inverter making under
    10% of its peers' median at midday is down. Checks recall by how many were down, how
    much of the "everyday shortfall" they explain, and whether the revenue meter agrees
    with the inverters' total.
  * NOAA GHCN-Daily (all sites): snow on the ground / snowfall, and rain. Checks whether
    "snow" events had snow, and whether soiling recoveries followed rain.

Writes data/labels/scorecard.md and scorecard.json.
Usage: python scripts/score_real.py
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
LABELS = ROOT / "data" / "labels"
PROC = ROOT / "data" / "processed"
MISSING = {-999.0, -7999.0}
SUNNY = 300  # W/m², POA
SIGNIFICANT = 0.25  # share of the day's expected energy lost to logged faults


def events(sid: int) -> pd.DataFrame:
    ev = pd.DataFrame(json.loads((PROC / str(sid) / "events.json").read_text()))
    ev["start"], ev["end"] = pd.to_datetime(ev["start"]), pd.to_datetime(ev["end"])
    return ev


def covering(ev: pd.DataFrame, s, e, pad: int = 0) -> pd.DataFrame:
    p = pd.Timedelta(days=pad)
    return ev[(ev["start"] <= e + p) & (ev["end"] >= s - p)]


# --------------------------------------------------------------------------- inverter logs

def down_mask(sid: int, df: pd.DataFrame) -> pd.Series:
    """Intervals where the inverter's own log says it's faulted or stopped."""
    def real(c):
        return df[c].notna() & ~df[c].isin(MISSING) & (df[c] != 0)
    if sid == 4902:
        status = df["InvOpStatus_Avg"].round()
        stopped = status.isin([1, 12])  # 5 = producing; 12 and 1 coincide with zero output
        faults = real("InvSystemFault_Max") | real("InvMainFault_Max") | real("InvVoltageFault_Max") \
            | real("InvGridFault_Max") | real("InvTempFault_Max")
        return stopped | faults
    return real("NumActiveFaults_Max") | real("GeneralFaults1_Max") | real("GeneralFaults2_Max")


def inverter_days(sid: int) -> pd.DataFrame:
    inv = pd.read_parquet(LABELS / str(sid) / "inverter.parquet")
    intr = pd.read_parquet(PROC / str(sid) / "intraday.parquet")
    df = intr.join(inv, how="left")
    sunny = df["poa_irradiance"] > SUNNY
    down = down_mask(sid, df) & sunny
    day = df.index.normalize()
    exp = df["expected_ac_kw"].where(sunny)
    status_cols = [c for c in inv.columns if "Fault" in c or "Status" in c]
    nolog = sunny & df[status_cols].isin(MISSING).any(axis=1)
    out = pd.DataFrame({
        "down_share": exp.where(down).groupby(day).sum() / exp.groupby(day).sum(),
        "down_intervals": down.groupby(day).sum(),
        "nolog_share": nolog.groupby(day).sum() / sunny.groupby(day).sum().replace(0, np.nan),
        "door_open": (df["DoorOpen_min15"] == -1).groupby(day).any(),
        "pi": (df["ac_power_kw"].where(sunny).groupby(day).sum() / exp.groupby(day).sum()),
    })
    return out.fillna({"down_share": 0, "door_open": False})


def episodes(days: pd.Series, bridge: int = 1) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    out = []
    for d in sorted(days):
        if out and (d - out[-1][1]).days <= bridge + 1:
            out[-1] = (out[-1][0], d)
        else:
            out.append((d, d))
    return out


def score_inverter(sid: int) -> dict:
    d = inverter_days(sid)
    ev = events(sid)
    sig = d.index[d["down_share"] >= SIGNIFICANT]
    eps = episodes(sig)
    rows = []
    for s, e in eps:
        hit = covering(ev, s, e)
        share = d.loc[s:e, "down_share"]
        rows.append({"start": str(s.date()), "end": str(e.date()), "days": (e - s).days + 1,
                     "logged_down_share": round(float(share.mean()), 2),
                     "detected": bool(len(hit)), "detected_as": ", ".join(sorted(set(hit["label"]))) or "",
                     "door_opened_within_3d": bool(d.loc[s - pd.Timedelta(days=3): e + pd.Timedelta(days=3),
                                                         "door_open"].any())})
    found = sum(r["detected"] for r in rows)
    minor = d[(d["down_share"] > 0.02) & (d["down_share"] < SIGNIFICANT)]
    minor_hit = sum(bool(len(covering(ev, t, t))) for t in minor.index)

    # Precision: which detected outage-type events does the inverter log (or a visit) back up?
    checks = []
    for e in ev.itertuples():
        if e.kind not in ("outage", "partial_outage", "snow", "data_gap"):
            continue
        w = d.loc[e.start:e.end]
        near = d.loc[e.start - pd.Timedelta(days=3): e.end + pd.Timedelta(days=3)]
        checks.append({"kind": e.kind, "start": str(e.start.date()), "end": str(e.end.date()),
                       "inverter_logged_fault": bool((w["down_share"] > 0.02).any()),
                       "inverter_log_missing": bool((w["nolog_share"] > 0.5).any()),
                       "door_opened_within_3d": bool(near["door_open"].any())})
    return {"episodes": rows, "recall": f"{found}/{len(rows)}",
            "minor_fault_days": int(len(minor)), "minor_fault_days_in_an_event": int(minor_hit),
            "door_open_days": int(d["door_open"].sum()), "outage_type_events": checks}


# --------------------------------------------------------------------------- 2107 inverters

def inverter_midday_2107() -> pd.DataFrame:
    """Daily 10:00-14:00 mean AC power (kW) per inverter, columns '01'..'24'."""
    import re
    parts = []
    for f in sorted((LABELS / "2107" / "prize_extra").glob("*_daily.parquet")):
        d = pd.read_parquet(f)
        cols = {c: re.match(r"inv_(\d+)_ac_power", c).group(1) for c in d.columns
                if re.match(r"inv_\d+_ac_power.*__midday_mean$", c)}
        parts.append(d[list(cols)].rename(columns=cols))
    return pd.concat(parts).groupby(level=0).first().sort_index()


def score_2107() -> dict:
    mid = inverter_midday_2107()
    peers = mid.median(axis=1)
    valid = peers > 5  # a sunny enough midday to judge
    down = (mid.lt(0.1 * peers, axis=0) | mid.isna()) & valid.to_numpy()[:, None]
    n_down = down.sum(axis=1).where(valid)
    daily = pd.read_parquet(PROC / "2107" / "daily.parquet")
    j = daily.join(n_down.rename("n_down"), how="inner").dropna(subset=["n_down"])
    ev = events(2107)
    inev = pd.Series(False, index=j.index)
    for e in ev.itertuples():
        inev[(j.index >= e.start) & (j.index <= e.end)] = True
    recall = {}
    for lo, hi in [(1, 2), (3, 5), (6, 11), (12, 24)]:
        m = j["n_down"].between(lo, hi)
        recall[f"{lo}-{hi} of 24 down"] = {"days": int(m.sum()), "in_an_event": int(inev[m].sum())}
    ok = j[j["flag"] == "ok"]
    health = json.loads((PROC / "2107" / "meta.json").read_text()).get("health", {})

    # Does the revenue meter agree with the inverters' total?
    intr = pd.read_parquet(PROC / "2107" / "intraday.parquet").between_time("10:00", "14:00").resample("D").mean()
    total = mid.sum(axis=1, min_count=20)
    ratio = (intr["ac_power_kw"] / total).where(valid).dropna()
    normal = float(ratio.median())
    per_event = []
    for e in ev.itertuples():
        w = j.loc[e.start:e.end]
        r = ratio.loc[e.start:e.end]
        per_event.append({"kind": e.kind, "start": str(e.start.date()), "end": str(e.end.date()), "days": e.days,
                          "inverters_down_mean": round(float(w["n_down"].mean()), 1) if len(w) else None,
                          "meter_vs_inverters": round(float(r.median() / normal), 3) if len(r) else None})
    return {"days_scored": int(len(j)),
            "days_with_an_inverter_down": int((j["n_down"] >= 1).sum()),
            "inverter_capacity_down_on_ok_days_pct": round(100 * float(ok["n_down"].mean()) / 24, 1),
            "chronic_shortfall_pct": health.get("chronic_shortfall_pct"),
            "recall_by_size": recall, "meter_vs_inverters_normal": round(normal, 3), "events": per_event}


# --------------------------------------------------------------------------- NOAA

def noaa_daily(sid: int) -> pd.DataFrame | None:
    f = LABELS / "noaa" / f"{sid}.csv"
    if not f.exists():
        return None
    w = pd.read_csv(f, parse_dates=["DATE"])
    agg = {c: "max" for c in ("SNOW", "SNWD") if c in w}
    if "PRCP" in w:
        agg["PRCP"] = "median"
    out = w.groupby("DATE").agg(agg)
    # GHCN units: PRCP tenths of mm in the access files; SNOW and SNWD in mm
    if "PRCP" in out:
        out["PRCP_mm"] = out.pop("PRCP") / 10
    return out


def score_noaa(sid: int) -> dict:
    w = noaa_daily(sid)
    if w is None:
        return {}
    ev = events(sid)
    res = {}
    snow = ev[ev["kind"] == "snow"]
    if len(snow) and ("SNWD" in w or "SNOW" in w):
        ok = []
        for e in snow.itertuples():
            win = w.loc[e.start - pd.Timedelta(days=2): e.end]
            had = bool(((win.get("SNWD", pd.Series(dtype=float)) > 0)
                        | (win.get("SNOW", pd.Series(dtype=float)) > 0)).any())
            reported = bool(win[[c for c in ("SNWD", "SNOW") if c in win]].notna().any().any())
            ok.append({"start": str(e.start.date()), "end": str(e.end.date()), "snow_recorded": had,
                       "station_reported": reported})
        rep = [o for o in ok if o["station_reported"]]
        res["snow_events"] = {"confirmed": f"{sum(o['snow_recorded'] for o in rep)}/{len(rep)}",
                              "no_station_report": len(ok) - len(rep), "rows": ok}
    # Outages/partial outages that NOAA shows snow on the ground for: possible mislabels
    if "SNWD" in w:
        miss = []
        for e in ev[ev["kind"].isin(["outage", "partial_outage"])].itertuples():
            win = w.loc[e.start - pd.Timedelta(days=1): e.end, "SNWD"]
            if (win > 25).any():
                miss.append({"kind": e.kind, "start": str(e.start.date()), "end": str(e.end.date()),
                             "max_snow_depth_mm": float(win.max())})
        res["outages_with_snow_on_ground"] = miss
    soil = ev[(ev["kind"] == "soiling")]
    if len(soil) and "PRCP_mm" in w:
        rows = []
        for e in soil.itertuples():
            rec = (e.evidence or {}).get("recovered_to")
            rain = w.loc[e.end - pd.Timedelta(days=3): e.end + pd.Timedelta(days=7), "PRCP_mm"]
            rows.append({"start": str(e.start.date()), "end": str(e.end.date()),
                         "recovered_to": rec, "rain_mm_near_end": round(float(rain.max()), 1) if rain.notna().any() else None})
        sharp = [r for r in rows if (r["recovered_to"] or 0) > 0.97 and r["rain_mm_near_end"] is not None]
        res["soiling"] = {"events": len(rows),
                          "sharp_recoveries_with_5mm_rain": f"{sum(r['rain_mm_near_end'] >= 5 for r in sharp)}/{len(sharp)}",
                          "rows": rows}
    return res


# --------------------------------------------------------------------------- report

def main() -> None:
    card = {}
    for sid in (4902, 4903):
        if (LABELS / str(sid) / "inverter.parquet").exists():
            card.setdefault(str(sid), {})["inverter"] = score_inverter(sid)
    if (LABELS / "2107" / "prize_extra").exists():
        card.setdefault("2107", {})["inverters"] = score_2107()
    for sid in (2107, 4902, 4903, 1430):
        r = score_noaa(sid)
        if r:
            card.setdefault(str(sid), {})["noaa"] = r
    (LABELS / "scorecard.json").write_text(json.dumps(card, indent=1, default=str) + "\n")
    print(f"wrote {LABELS / 'scorecard.json'}")


if __name__ == "__main__":
    main()
