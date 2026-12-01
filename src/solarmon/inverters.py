"""Inverter-level checks, for sites that log each inverter's AC power.

The site-level model sees one number, the revenue meter. Inverter readings add two checks
it can't make on its own:

* **Inverter outages.** On a sunny day, an inverter making under 10% of the median of its
  peers is down. One dead inverter out of 24 costs ~4%, well inside a site's day-to-day
  scatter, so the site-level detector can't see it; comparing inverters with each other
  on the same day cancels the weather and the model error. Needs at least 3 inverters.
* **Meter check.** The meter normally reads a steady share of the inverters' total (losses
  between them, calibration). When it reads well under that share while the inverters
  are producing, the shortfall is in the meter or between the inverters and the meter,
  not at the panels. A site-level outage or partial outage the inverters contradict is
  relabelled a metering fault, and its ticket goes to the meter, not the inverters.
  Works with a single inverter.

On site 2107's real data (docs/real_data_validation.md): an inverter is down on 46% of
days, and several "outages" had the inverters running normally while the meter read low
or zero.
"""

from __future__ import annotations

import re

import numpy as np
import pandas as pd

from .config import Site
from .detect import Event, _r

SUNNY_POA = 300          # W/m², intervals bright enough to judge
MIN_SUNNY_INTERVALS = 8  # 2 hours of 15-min data
MIN_COVERAGE = 0.8       # an inverter must report this share of a day's sunny intervals
DOWN_RATIO = 0.10        # under this share of its peers' median = down
MIN_PEERS = 3
INVERTER_MIN_DAYS = 3    # days down within one outage; shorter is usually a trip that reset itself
INVERTER_MAX_GAP = 7     # an inverter back up for under a week in between is the same problem
METER_LOW = 0.90         # meter under 90% of its usual share of the inverters' total
METER_SEVERE = 0.50      # this low, one day is enough
METER_MIN_DAYS = 3       # low days within one event (2107's meter faults come and go)
METER_MAX_GAP = 7
RELABEL_SHARE = 0.5      # share of a site event's days the meter must be low on to relabel it
METER_MOVED = 0.05       # when meter and inverters disagree, the meter must be this far below
                         # expected, and at least twice as far off as the inverters, to be the fault
RELABEL_KINDS = ("outage", "partial_outage", "soiling")
EXPLAINED = 0.7          # inverters down account for this share of a site-level dip: it's theirs


# --------------------------------------------------------------------------- loading

def inverter_columns(site: Site) -> dict[str, list[str]]:
    """Inverter id -> raw column names (a file may spell one inverter differently)."""
    cfg = site.inverters
    if not cfg:
        return {}
    if cfg.get("columns"):
        return {str(k): [v] if isinstance(v, str) else list(v) for k, v in cfg["columns"].items()}
    from .load import _read, raw_files
    pattern = re.compile(cfg["pattern"])
    out: dict[str, list[str]] = {}
    for path in raw_files(site):
        if cfg.get("files") and cfg["files"] not in path.name:
            continue
        for col in _read(path, nrows=1).columns:
            m = pattern.search(str(col))
            if m and col not in out.setdefault(m.group(1), []):
                out[m.group(1)].append(col)
    return dict(sorted(out.items()))


def load_inverters(site: Site) -> pd.DataFrame | None:
    """15-min AC power (kW) per inverter, one column per inverter id; None if not configured."""
    cols = inverter_columns(site)
    if not cols:
        return None
    from .load import load_site
    try:
        df = load_site(site, columns=cols, freq="15min")
    except ValueError:
        return None  # configured but not downloaded
    if site.inverters.get("units", "kW") == "W":
        df = df / 1000.0
    return df.reindex(columns=[c for c in cols if c in df.columns]).astype("float32")


# --------------------------------------------------------------------------- daily view

def daily_inverters(out: pd.DataFrame, inv: pd.DataFrame) -> dict[str, pd.DataFrame | pd.Series]:
    """Per day: each inverter's sunny-hours energy relative to its peers, and the meter's
    share of the inverters' total."""
    inv = inv.reindex(out.index)
    step_h = out.index.to_series().diff().median() / pd.Timedelta(hours=1)
    day = out.index.normalize()
    sunny = out["poa_irradiance"] > SUNNY_POA
    n_sunny = sunny.groupby(day).sum()
    judged_day = n_sunny >= MIN_SUNNY_INTERVALS

    present = inv.notna() & sunny.to_numpy()[:, None]
    coverage = present.groupby(day).sum().div(n_sunny.replace(0, np.nan), axis=0)
    energy = inv.where(sunny, axis=0).groupby(day).sum(min_count=1).where(coverage >= MIN_COVERAGE)
    full = inv.groupby(day).sum(min_count=1) * step_h  # whole-day kWh, for the loss estimate

    n_rep = energy.notna().sum(axis=1)
    peers = energy.median(axis=1).where(judged_day & (n_rep >= MIN_PEERS))
    ratio = energy.div(peers.where(peers > 0), axis=0)
    peers_full = full.where(energy.notna()).median(axis=1).where(peers.notna())

    # Meter vs inverters, interval by interval: only where the meter and every inverter
    # reporting that day have a reading, so a missing value can't masquerade as a gap
    reporting_today = inv.notna().groupby(day).transform("any")
    complete = (inv.notna() | ~reporting_today).all(axis=1)
    enough = reporting_today.sum(axis=1) >= max(1, int(np.ceil(0.9 * inv.shape[1])))
    meter = out["ac_power_kw"]
    match = sunny & meter.notna() & complete & enough
    inv_total = inv.sum(axis=1, min_count=1)
    m_sum = meter.where(match).groupby(day).sum(min_count=1)
    i_sum = inv_total.where(match).groupby(day).sum(min_count=1)
    n_match = match.groupby(day).sum()
    cap = float(inv_total.quantile(0.99)) if inv_total.notna().any() else 0.0
    producing = i_sum > 0.05 * cap * n_match  # inverters clearly exporting
    meter_ratio = (m_sum / i_sum).where((n_match >= MIN_SUNNY_INTERVALS) & producing)
    return {"ratio": ratio, "energy_full": full, "peers_full": peers_full, "meter_ratio": meter_ratio,
            "inv_vs_expected": (inv_total.where(match).groupby(day).sum(min_count=1)
                                / out["expected_ac_kw"].where(match).groupby(day).sum(min_count=1))}


# --------------------------------------------------------------------------- analysis

def _day_runs(flag: pd.Series, max_gap: int) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """Runs of True days, bridging up to `max_gap` days that are False or unknown."""
    days = flag[flag.fillna(False).astype(bool)].index
    runs = []
    for d in days:
        if runs and (d - runs[-1][1]).days <= max_gap + 1:
            runs[-1] = (runs[-1][0], d)
        else:
            runs.append((d, d))
    return runs


def analyse(out: pd.DataFrame, inv: pd.DataFrame | None, d: pd.DataFrame, events: list[Event],
            site_id: int, price_usd_kwh: float) -> tuple[list[Event], pd.DataFrame | None, dict]:
    """Add inverter outages and metering faults to the site-level events.

    Returns (events, a daily per-inverter table for the app, a summary for meta.json).
    """
    if inv is None or inv.empty:
        return events, None, {}
    dv = daily_inverters(out, inv)
    ratio, meter_ratio = dv["ratio"], dv["meter_ratio"]
    last_day = d.index[d["flag"] != "none"].max()
    summary: dict = {"count": int(inv.shape[1])}

    # ---- meter check
    normal = float(meter_ratio.median()) if meter_ratio.notna().sum() >= 30 else np.nan
    meter_dev = meter_ratio / normal if pd.notna(normal) else meter_ratio * np.nan
    low = meter_dev < METER_LOW
    summary["meter_vs_inverters_normal"] = _r(normal)
    summary["meter_low_days"] = int(low.sum())
    # Each signal against its own recent level (90-day rolling median of agreeing days),
    # as the site-level `dev` already is for the meter: the model's fit drifts with season
    inv_exp = dv["inv_vs_expected"]
    inv_base = (inv_exp.where(~low).rolling("90D", min_periods=15).median().shift(1)
                .fillna(inv_exp.where(~low).median()))
    inv_dev = inv_exp / inv_base
    shifts: dict = {}

    def meter_moved(s, e) -> bool:
        """Meter and inverters disagree; the physics model says which one moved. If the
        meter stayed on its usual level and the inverters read high, it's the inverters' data."""
        days = low.loc[s:e]
        days = days[days].index
        site = d["dev"].reindex(days).median()
        inv = inv_dev.reindex(days).median()
        if pd.isna(site):
            return False
        meter_shift = 1 - float(site)
        inv_shift = float(inv) - 1 if pd.notna(inv) else 0.0
        shifts[s] = {"meter_vs_its_usual": _r(1 - meter_shift), "inverters_vs_their_usual": _r(1 + inv_shift)}
        return meter_shift >= METER_MOVED and meter_shift >= 2 * abs(inv_shift)

    def meter_evidence(s, e) -> dict:
        md = meter_dev.loc[s:e].dropna()
        n_low = int((md < METER_LOW).sum())
        md = md[md < METER_LOW] if n_low else md  # how low it read on its bad days
        ie = dv["inv_vs_expected"].loc[s:e].dropna()
        full_inv = dv["energy_full"].loc[s:e].sum(axis=1, min_count=1)
        unrec = (full_inv * normal - d.loc[s:e, "actual_kwh_day"]).clip(lower=0).sum() if pd.notna(normal) else None
        return {"meter_vs_inverters": _r(md.median()), "meter_vs_inverters_normal": _r(normal),
                "meter_low_days": n_low,
                "inverters_vs_expected": _r(ie.median()), "unrecorded_kwh_est": _r(unrec, 0),
                "reason": ("The inverters kept producing, but the revenue meter recorded "
                           f"{_pct(1 - md.median())} less than usual for their output. The shortfall is at the "
                           "meter (a failed current transformer, a wiring or communication fault) or between the "
                           "inverters and the meter, not at the panels.")}

    def to_meter_fault(ev: Event | None, s, e) -> Event:
        win = d.loc[s:e]
        evidence = {"daily_pi": {k.strftime("%Y-%m-%d"): _r(v) for k, v in win["pi"].items() if pd.notna(v)},
                    **meter_evidence(s, e)}
        if ev is not None:
            evidence["site_level_label"] = ev.label
        evidence.update(shifts.get(s, {}))
        active = bool(e >= last_day - pd.Timedelta(days=1))
        return Event(site_id=site_id, kind="meter_fault", start=s.strftime("%Y-%m-%d"),
                     end=e.strftime("%Y-%m-%d"), days=(e - s).days + 1, active=active,
                     severity="high" if active else "medium",
                     pi_before=ev.pi_before if ev else None, pi_during=_r(win["pi"].median()),
                     energy_lost_kwh=0.0, est_cost_usd=0.0, loss_pct=None, evidence=evidence)

    result: list[Event] = []
    for ev in events:
        s, e = pd.Timestamp(ev.start), pd.Timestamp(ev.end)
        md = meter_dev.loc[s:e].dropna()
        if (ev.kind in RELABEL_KINDS and len(md) and (md < METER_LOW).mean() >= RELABEL_SHARE
                and meter_moved(s, e)):
            result.append(to_meter_fault(ev, s, e))
        else:
            result.append(ev)
    covered = [(pd.Timestamp(ev.start), pd.Timestamp(ev.end)) for ev in result]
    readings_high = 0
    for s, e in _day_runs(low, max_gap=METER_MAX_GAP):
        n = int(low.loc[s:e].sum())
        severe = (meter_dev.loc[s:e] < METER_SEVERE).any()
        if n < METER_MIN_DAYS and not severe:
            continue
        if any(cs <= e and ce >= s for cs, ce in covered):
            continue  # a site-level event already covers it (relabelled above if the meter explains it)
        if not meter_moved(s, e):
            readings_high += int(low.loc[s:e].sum())
            continue
        result.append(to_meter_fault(None, s, e))
    # Days the inverters' own readings ran high against both the meter and the model:
    # a monitoring-data quirk worth knowing about, but nothing to send a technician to
    summary["inverter_readings_high_days"] = readings_high

    # ---- inverter outages
    table = None
    if ratio.notna().any().any() and inv.shape[1] >= MIN_PEERS:
        down = ratio < DOWN_RATIO
        ok_days = d.index[d["flag"] == "ok"]
        judged = ratio.notna().any(axis=1)
        summary["inverter_capacity_down_on_ok_days_pct"] = _r(
            100 * down.reindex(ok_days).sum(axis=1)[judged.reindex(ok_days, fill_value=False)].mean()
            / inv.shape[1], 1)
        summary["days_with_an_inverter_down"] = int((down.sum(axis=1) >= 1).sum())
        site_spans = [(pd.Timestamp(ev.start), pd.Timestamp(ev.end), ev) for ev in result
                      if ev.kind in ("outage", "partial_outage", "snow", "soiling")]
        lost_all = dv["energy_full"].rsub(dv["peers_full"], axis=0).clip(lower=0)
        for inv_id in ratio.columns:
            for s, e in _day_runs(down[inv_id].where(ratio[inv_id].notna()), INVERTER_MAX_GAP):
                n_down = int(down.loc[s:e, inv_id].sum())
                if n_down < INVERTER_MIN_DAYS:
                    continue
                # Mostly within a site-level event: that event's ticket covers it (and names it)
                overlap = max([((min(ce, e) - max(cs, s)).days + 1) for cs, ce, _ in site_spans
                               if cs <= e and ce >= s] or [0])
                inside = overlap >= 0.5 * ((e - s).days + 1)
                for cs, ce, ev in site_spans:  # name the inverters in the site-level event too
                    if cs <= e and ce >= s:
                        ev.evidence.setdefault("inverters_down", [])
                        if inv_id not in ev.evidence["inverters_down"]:
                            ev.evidence["inverters_down"].append(inv_id)
                if inside:
                    continue  # the site-level event already covers it
                lost = float(lost_all.loc[s:e, inv_id].where(down.loc[s:e, inv_id]).sum())
                site_expected = float((d.loc[s:e, "expected_kwh_day"] * d.loc[s:e, "baseline_pi"]).sum())
                active = bool(e >= last_day - pd.Timedelta(days=1))
                days = (e - s).days + 1
                result.append(Event(
                    site_id=site_id, kind="inverter_outage", start=s.strftime("%Y-%m-%d"),
                    end=e.strftime("%Y-%m-%d"), days=days, active=active,
                    severity="high" if active and days >= 7 else "medium" if (active or days >= 7) else "low",
                    pi_before=None, pi_during=_r(d.loc[s:e, "pi"].median()),
                    energy_lost_kwh=round(lost, 1), est_cost_usd=round(lost * price_usd_kwh, 2),
                    loss_pct=_r(100 * lost / site_expected) if site_expected > 0 else None,
                    evidence={
                        "inverter": inv_id, "inverters_total": int(inv.shape[1]),
                        "days_down": n_down,
                        "output_vs_peers": _r(ratio.loc[s:e, inv_id].median()),
                        "reason": ("Comparing inverters with each other on the same days cancels out weather and "
                                   "model error, so this catches a single inverter whose loss is too small to "
                                   "separate from noise in the site's total."),
                    }))
        # A site-level dip that's just the inverter outages already ticketed above, showing
        # through in the site total, is the same problem twice: keep the inverter tickets
        own = {}
        for ev in result:
            if ev.kind == "inverter_outage":
                own.setdefault(ev.evidence["inverter"], []).append((pd.Timestamp(ev.start), pd.Timestamp(ev.end)))
        keep = []
        for ev in result:
            names = ev.evidence.get("inverters_down")
            if names:
                ev.evidence["inverters_down"] = sorted(names)
            if names and ev.kind in ("partial_outage", "soiling") and ev.pi_before and ev.pi_during is not None:
                s, e = pd.Timestamp(ev.start), pd.Timestamp(ev.end)
                ticketed = all(any(a <= e and b >= s for a, b in own.get(n, [])) for n in names)
                share = float(down.loc[s:e].sum(axis=1).mean()) / inv.shape[1]
                shortfall = 1 - ev.pi_during / ev.pi_before
                if ticketed and share >= EXPLAINED * shortfall:
                    continue
            keep.append(ev)
        result = keep
        table = ratio.round(3).astype("float32")
    if meter_ratio.notna().any():
        mr = meter_dev.round(3).astype("float32").rename("meter_vs_usual")
        table = mr.to_frame() if table is None else table.join(mr)
    return sorted(result, key=lambda ev: (ev.start, ev.kind)), table, summary


def _pct(x) -> str:
    return "?" if x is None or pd.isna(x) else f"{100 * float(x):.0f}%"
