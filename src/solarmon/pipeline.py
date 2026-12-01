"""End-to-end daily run: raw data -> expected output -> PI -> events -> draft tickets.

Writes everything the app needs to data/processed/<id>/, small enough to commit:

    intraday.parquet   15-min actual, expected, irradiance, temperature
    daily.parquet      daily PI, baseline, flags, event labels
    events.json        detected events with evidence
    tickets.json       a draft ticket per event (status: pending_review)
    meta.json          site info, calibration, model accuracy, data source
    inverters_daily.parquet   sites with per-inverter data: each inverter's output vs its
                              peers, and the meter vs the inverters' total, per day

Usage:
    python -m solarmon.pipeline build 2107            # real PVDAQ data in data/raw/2107
    python -m solarmon.pipeline build 2107 --demo     # synthetic data with injected faults
    python -m solarmon.pipeline build all --demo      # every site in sites.yaml
    python -m solarmon.pipeline build 2107 --claude   # draft tickets with Claude (needs ANTHROPIC_API_KEY)
    python -m solarmon.pipeline build 2107 --reference 2018-03-01 2019-02-28
"""

from __future__ import annotations

import argparse
import json
import warnings
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from . import config
from .config import Site, get_site
from .detect import DEFAULT_PRICE_USD_KWH, backtest, detect_events, false_alarms
from .expected import model_site, rmse_pct
from .metrics import daily_performance
from .tickets import draft_ticket


TICKET_WINDOW_DAYS = 45  # events that ended longer ago than this are filed as history


def processed_dir(system_id: int) -> Path:
    return config.DATA_DIR / "processed" / str(system_id)


def site_dict(site: Site) -> dict:
    return {k: getattr(site, k) for k in ("system_id", "name", "location", "latitude", "longitude",
                                          "timezone", "dc_capacity_kw", "mount", "tilt", "azimuth")}


def build(system_id: int, demo: bool = False, reference: slice | None = None,
          use_claude: bool = False, out_dir: Path | None = None, verbose: bool = True,
          preflight: list[dict] | None = None, use_ml: bool = True,
          raw: pd.DataFrame | None = None, inverters: pd.DataFrame | None = None,
          weather: pd.DataFrame | None = None) -> dict:
    site = get_site(system_id)
    truth = None
    if demo:
        from .demo import make_demo
        raw, faults = make_demo(site)
        inverters = raw.attrs.pop("inverters", None)  # parquet can't store a frame in attrs
        truth = pd.DataFrame([f.__dict__ for f in faults])
        source = "demo"
    else:
        from .load import load_site
        from .qa import clean, trim_to_sensor_start
        if raw is None:  # the update job passes the frame it already loaded for preflight
            raw = clean(load_site(site), site)
        inverters = inverters if inverters is not None else raw.attrs.pop("inverters", None)
        raw = trim_to_sensor_start(raw)
        source = "pvdaq"
        if inverters is None and site.inverters:
            from .inverters import load_inverters
            inverters = load_inverters(site)
        if weather is None:
            from .weather import load as load_weather
            weather = load_weather(site)

    out = model_site(raw, site, reference=reference)
    single_axis = site.mount == "single_axis"
    daily = daily_performance(out)
    events, d = detect_events(out, daily, site.system_id, price_usd_kwh=DEFAULT_PRICE_USD_KWH,
                              single_axis=single_axis, weather=weather)

    # ML residual layer: trained on the days physics calls healthy, kept only if it beats
    # physics on held-out data (see solarmon.ml). If adopted, detect again with it.
    ml_report = {"adopted": False, "reason": "disabled"}
    if use_ml:
        from .ml import residual_model
        ml_expected, ml_report = residual_model(out, site, d.index[d["flag"] == "ok"])
        if ml_expected is not None:
            out = out.copy()
            out["expected_physics_kw"] = out["expected_ac_kw"]
            out["expected_ac_kw"] = ml_expected
            daily = daily_performance(out)
            events, d = detect_events(out, daily, site.system_id, price_usd_kwh=DEFAULT_PRICE_USD_KWH,
                                      single_axis=single_axis, weather=weather)

    # Inverter-level checks (solarmon.inverters): single dead inverters, and site-level
    # "outages" that were really the meter
    from .inverters import analyse
    events, inv_table, inv_summary = analyse(out, inverters, d, events, site.system_id, DEFAULT_PRICE_USD_KWH)
    d["event_kind"] = None
    for e in events:
        if e.kind != "inverter_outage":  # a single inverter doesn't make the site's day a problem day
            d.loc[e.start:e.end, "event_kind"] = e.kind

    # Honest model error: productive intervals on days with no event
    healthy_days = d.index[(d["flag"] == "ok")]
    healthy = pd.Series(out.index.normalize().isin(healthy_days), index=out.index)
    nrmse_healthy = rmse_pct(out["ac_power_kw"], out["expected_ac_kw"], out["poa_irradiance"], only=healthy)

    from .health import assess
    health = assess(out, d, DEFAULT_PRICE_USD_KWH)

    sd = site_dict(site)
    event_dicts = [e.to_dict() for e in events]
    # Only recent or ongoing events need someone to act; older ones are history
    cutoff = out.index.max().normalize() - pd.Timedelta(days=TICKET_WINDOW_DAYS)
    tickets = []
    for e in event_dicts:
        recent = e["active"] or pd.Timestamp(e["end"]) >= cutoff
        t = draft_ticket(e, sd, use_claude=use_claude and recent)
        if not recent:
            t["status"] = "historical"
        tickets.append(t)

    meta = {
        "site": sd,
        "source": source,
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "data_start": str(out.index.min().date()),
        "data_end": str(out.index.max().date()),
        "calibration_scale": round(out.attrs["scale"], 4),
        "ac_capacity_kw": round(out.attrs["ac_capacity_kw"], 1),
        "reference_window": out.attrs["reference"],
        "trimmed_before": raw.attrs.get("trimmed_before"),
        "shape_correction_range": ([round(min(out.attrs["shape_table"].values()), 3),
                                    round(max(out.attrs["shape_table"].values()), 3)]
                                   if out.attrs.get("shape_table") else None),
        "nrmse_healthy_pct": round(nrmse_healthy, 2),
        "price_usd_kwh": DEFAULT_PRICE_USD_KWH,
        "n_events": len(events),
        "ticket_window_days": TICKET_WINDOW_DAYS,
        "ml": ml_report,
        "health": health,
    }
    if inv_summary:
        meta["inverters"] = inv_summary
    if weather is not None and not weather.empty:
        meta["weather"] = {"source": "NOAA GHCN-Daily", "days": int(len(weather)),
                           "stations": int(weather["stations"].max()) if "stations" in weather else None}
    if preflight is not None:
        meta["preflight"] = preflight
    if truth is not None:
        bt = backtest(events, truth)
        meta["backtest"] = {
            "faults_injected": len(bt),
            "detected": int(bt["detected"].sum()),
            "correct_kind": int(bt["correct_kind"].sum()),
            "false_alarms": len(false_alarms(events, truth)),
            "median_delay_days": float(bt["delay_days"].median()),
            "rows": json.loads(bt.to_json(orient="records")),
        }

    dest = out_dir or processed_dir(site.system_id)
    dest.mkdir(parents=True, exist_ok=True)
    intraday = out[["ac_power_kw", "expected_ac_kw", "poa_irradiance", "ambient_temp"]].astype("float32")
    intraday.to_parquet(dest / "intraday.parquet", compression="zstd")
    keep = ["actual_kwh", "expected_kwh", "pi", "poa_kwh_m2", "data_gap", "actual_kwh_day",
            "expected_kwh_day", "baseline_pi", "dev", "flag", "event_kind"]
    d[keep].to_parquet(dest / "daily.parquet", compression="zstd")
    _dump(dest / "events.json", event_dicts)
    _dump(dest / "tickets.json", tickets)
    _dump(dest / "meta.json", meta)
    if inv_table is not None:
        inv_table.to_parquet(dest / "inverters_daily.parquet", compression="zstd")
    else:
        (dest / "inverters_daily.parquet").unlink(missing_ok=True)
    if truth is not None:
        truth.to_csv(dest / "injected_faults.csv", index=False)
    else:  # a real build replacing an earlier demo build: its planted faults don't apply
        (dest / "injected_faults.csv").unlink(missing_ok=True)

    if verbose:
        print(f"[{site.system_id}] {site.name} ({source}): {meta['data_start']} to {meta['data_end']}")
        print(f"  scale {meta['calibration_scale']:.3f}, AC limit {meta['ac_capacity_kw']:.0f} kW, "
              f"nRMSE on healthy days {meta['nrmse_healthy_pct']:.1f}%")
        if health.get("nrmse_full_health_pct") is not None:
            print(f"  model error on full-health days {health['nrmse_full_health_pct']:.1f}%"
                  + (f", chronic shortfall {health['chronic_shortfall_pct']:.1f}% "
                     f"(~{health['chronic_shortfall_mwh_per_year']:,.0f} MWh/yr)"
                     if "chronic_shortfall_pct" in health else ""))
        print(f"  ML residual model: {'adopted' if ml_report['adopted'] else 'not adopted'} "
              f"({ml_report.get('reason', '')})")
        for e in events:
            print(f"  {e.start} to {e.end}  {e.label:<26} {e.severity:<8} "
                  f"{e.energy_lost_kwh:>9,.0f} kWh{'  ACTIVE' if e.active else ''}")
        if "backtest" in meta:
            b = meta["backtest"]
            print(f"  backtest: {b['detected']}/{b['faults_injected']} found, {b['correct_kind']} labelled "
                  f"correctly, {b['false_alarms']} false alarms")
        print(f"  wrote {dest}")
    return meta


def _dump(path: Path, obj) -> None:
    def default(o):
        if isinstance(o, (np.integer,)):
            return int(o)
        if isinstance(o, (np.floating,)):
            return float(o)
        return str(o)
    path.write_text(json.dumps(obj, indent=2, default=default) + "\n")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="run the pipeline for one site")
    b.add_argument("system_id", help="a system id, or 'all'")
    b.add_argument("--demo", action="store_true", help="use synthetic data with injected faults")
    b.add_argument("--claude", action="store_true", help="draft tickets with Claude")
    b.add_argument("--reference", nargs=2, metavar=("START", "END"), help="known-good calibration window")
    args = p.parse_args(argv)
    ref = slice(*args.reference) if args.reference else None
    ids = sorted(config.load_sites()) if args.system_id == "all" else [int(args.system_id)]
    for sid in ids:
        build(sid, demo=args.demo, reference=ref, use_claude=args.claude)


if __name__ == "__main__":
    main()
