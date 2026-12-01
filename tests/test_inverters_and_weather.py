"""Inverter outages, the meter check and NOAA snow labels, on synthetic data."""

import numpy as np
import pandas as pd
import pytest

from solarmon.config import get_site
from solarmon.demo import InjectedFault, make_demo
from solarmon.detect import detect_events
from solarmon.expected import model_site
from solarmon.inverters import analyse, daily_inverters
from solarmon.metrics import daily_performance


def _run(site_id, faults, weather=None, start="2023-01-01", end="2024-01-01"):
    site = get_site(site_id)
    df, _ = make_demo(site, start=start, end=end, faults=faults)
    inv = df.attrs.pop("inverters", None)
    out = model_site(df, site)
    events, d = detect_events(out, daily_performance(out), site.system_id, weather=weather,
                              single_axis=site.mount == "single_axis")
    events, table, summary = analyse(out, inv, d, events, site.system_id, 0.12)
    return events, table, summary, out, inv


def test_single_dead_inverter_is_found_and_named():
    events, table, summary, *_ = _run(2107, [InjectedFault("inverter_outage", "2023-06-01", "2023-06-20",
                                                           "Inverter 12 tripped")])
    inv = [e for e in events if e.kind == "inverter_outage"]
    assert len(inv) == 1 and inv[0].evidence["inverter"] == "12"
    assert inv[0].start == "2023-06-01" and inv[0].end == "2023-06-20"
    assert inv[0].id.endswith("-12")
    assert 0.03 < inv[0].loss_pct / 100 < 0.06  # one of 24
    assert table is not None and table["12"].loc["2023-06-10"] < 0.1
    assert [e.kind for e in events] == ["inverter_outage"]  # too small for the site-level check


def test_meter_reading_zero_while_inverters_run_is_a_meter_fault():
    site = get_site(2107)
    df, _ = make_demo(site, start="2023-01-01", end="2024-01-01", faults=[])
    inv = df.attrs.pop("inverters")
    df.loc["2023-07-10":"2023-07-11 23:59", "ac_power_kw"] = 0.0  # meter dead, inverters fine
    out = model_site(df, site)
    events, d = detect_events(out, daily_performance(out), site.system_id)
    assert [e.kind for e in events] == ["outage"]  # from the meter alone
    events, _, summary = analyse(out, inv, d, events, site.system_id, 0.12)
    assert [e.kind for e in events] == ["meter_fault"]
    ev = events[0]
    assert ev.evidence["site_level_label"] == "Full outage"
    assert ev.energy_lost_kwh == 0 and ev.evidence["unrecorded_kwh_est"] > 0
    assert ev.evidence["meter_vs_inverters"] < 0.1


def test_meter_check_works_with_one_inverter_and_stays_quiet_when_healthy():
    events, table, summary, *_ = _run(4902, [])
    assert summary["count"] == 1 and "inverter_capacity_down_on_ok_days_pct" not in summary
    assert summary["meter_low_days"] == 0
    assert not [e for e in events if e.kind in ("meter_fault", "inverter_outage")]
    assert list(table.columns) == ["meter_vs_usual"]


def test_real_outage_with_inverters_also_down_stays_an_outage():
    events, *_ = _run(2107, [InjectedFault("outage", "2023-05-02", "2023-05-03", "Grid trip")])
    assert [e.kind for e in events] == ["outage"]


def test_missing_inverter_data_is_not_an_outage():
    site = get_site(2107)
    df, _ = make_demo(site, start="2023-01-01", end="2024-01-01", faults=[])
    inv = df.attrs.pop("inverters")
    inv.loc["2023-04-01":"2023-04-20", "05"] = np.nan  # its logger link dropped, not the inverter
    out = model_site(df, site)
    dv = daily_inverters(out, inv)
    assert dv["ratio"]["05"].loc["2023-04-01":"2023-04-20"].isna().all()
    events, d = detect_events(out, daily_performance(out), site.system_id)
    events, _, _ = analyse(out, inv, d, events, site.system_id, 0.12)
    assert not [e for e in events if e.kind == "inverter_outage"]


def _weather(index, snow_days):
    w = pd.DataFrame({"snow_depth_mm": 0.0, "snowfall_mm": 0.0}, index=index)
    w.loc[snow_days, "snow_depth_mm"] = 150.0
    return w


@pytest.mark.parametrize("snow", [True, False])
def test_buried_panels_are_snow_only_when_noaa_saw_snow(snow):
    days = pd.date_range("2023-01-01", "2023-12-31", freq="D")
    w = _weather(days, slice("2023-02-08", "2023-02-12") if snow else [])
    events, *_ = _run(4903, [InjectedFault("outage", "2023-02-10", "2023-02-11", "zero output")], weather=w)
    hit = [e for e in events if e.start <= "2023-02-11" and e.end >= "2023-02-10"]
    assert len(hit) == 1
    assert hit[0].kind == ("snow" if snow else "outage")
    if snow:
        assert hit[0].evidence["site_level_label"] == "Full outage"
        assert hit[0].evidence["snow_depth_max_mm"] == 150


def test_inverters_reading_high_is_not_blamed_on_the_meter():
    """Meter and inverters disagree, but the meter matches the physics model: the
    inverters' own readings drifted high (seen on 2107's real data). No meter ticket."""
    site = get_site(2107)
    df, _ = make_demo(site, start="2023-01-01", end="2024-01-01", faults=[])
    inv = df.attrs.pop("inverters")
    inv.loc["2023-06-01":"2023-06-30"] *= 1.15
    out = model_site(df, site)
    events, d = detect_events(out, daily_performance(out), site.system_id)
    events, _, summary = analyse(out, inv, d, events, site.system_id, 0.12)
    assert not [e for e in events if e.kind == "meter_fault"]
    assert summary["meter_low_days"] >= 25 and summary["inverter_readings_high_days"] >= 25
