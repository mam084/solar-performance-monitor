# Scoring the detector on real data

The demo backtest plants faults and checks that the detector finds them. That shows it works on faults shaped the way I wrote them. This page scores it on **real** sites against evidence the detector never sees:

| Evidence | Sites | What it tells us |
|---|---|---|
| Inverter fault codes and operating status | 4902, 4903 (NIST) | When the inverter itself said it was faulted or stopped |
| Inverter enclosure door switch | 4902, 4903 | When someone opened the cabinet (a site visit) |
| Per-inverter AC power, 24 string inverters | 2107 | Which inverters were down each day, and whether the revenue meter agreed with them |
| NOAA GHCN-Daily, nearest 3 stations | all four | Snow on the ground, snowfall, rain |

All of it is public. The NIST fault channels are in the same PVDAQ files the pipeline already reads (it just never mapped them). 2107's per-inverter readings are in `*_electrical_data*.csv` files in its Solar Data Prize folder, which the pipeline doesn't download. NOAA's daily records come from NCEI.

**Reproduce:** Actions → `fetch-labels` → *Run workflow* gathers everything into `data/labels/` (about 9 MB), then `python scripts/score_real.py` writes `data/labels/scorecard.json`.

## Results

### Logged inverter faults (NIST): 11 of 11 found

A day counts as a logged fault day when the inverter reports a fault or a stopped status for at least 25% of the day's expected energy (sunny intervals only). Consecutive days form an episode.

| Site | Logged fault episodes | Found by the detector | Labelled |
|---|---|---|---|
| 4902 NIST Ground | 5 | 5 | Full outage |
| 4903 NIST Roof | 6 | 6 (the winter 2017–18 failure, all of it) | Full outage |

Smaller faults, down for 2–25% of a day, happened on 17 days at each site; 7 and 9 of those fall inside an event. That's expected: a daily detector isn't built to catch a two-hour trip that resets itself.

**This found a bug.** Before this check, 4902 scored 4 of 5. On 2015-08-25 the inverter log shows it down for 62% of the day, but the outage event started on the 26th. A half-day of output is a one-day "low" run, too short to be an event, so it was dropped. 32 of the 54 full outages across the four real sites had a partly-down day like this on one side (the trip day or the reset day). Outages now absorb up to two adjacent low days. The demo backtest was unchanged (477/480 found, 474 labelled correctly, 4 false alarms).

### What's behind each detected outage (NIST)

| Site | Event type | Events | Inverter logged a fault | Inverter log silent* | Unexplained |
|---|---|---|---|---|---|
| 4902 | Full outage | 19 | 9 | 9 | 1 |
| 4902 | Partial outage | 3 | 0 | 2 | 1 |
| 4903 | Full outage | 11 | 8 | 2 | 1 |

\* The inverter stopped reporting at all (−999/−7999 placeholders) while the meter read zero: consistent with the inverter being powered down, not proof of it.

The door switch logged 27 open days at 4902 and 13 at 4903, but only one within three days of a logged fault episode. Most faults cleared without anyone visiting the site (auto-restart or a remote reset).

### Snow: 61 of 61 confirmed, but some snow is called something else

| Site | "Snow cover" events | NOAA recorded snow (±2 days) |
|---|---|---|
| 4902 | 8 | 8 |
| 4903 | 9 | 9 |
| 1430 | 44 | 44 |

When the detector says snow, it's right. The misses go the other way. At 1430 (Golden, CO), **11 outages and partial outages had 6–29 cm of snow on the ground**, and **12 of 16 "soiling" events had snowfall or snow cover in the days before**. A fully buried array makes zero output, which looks exactly like a tripped inverter, and a slow partial melt looks like a dirt slide. On-site temperature alone can't separate them.

### 2107: 24 inverters, one meter

An inverter is "down" on a day when its 10:00–14:00 average output is under 10% of the median of its peers.

**The everyday shortfall is about half inverters.** On days the detector calls normal, an average of 3.2% of the inverters are down, against the site's 6.8% chronic shortfall. Both peak in 2018–19 and are lowest in 2023. An inverter was down on 1,236 of 2,628 scored days.

**Recall rises with size, as designed.** 2107's day-to-day scatter puts its alert threshold near a 20% loss, about 5 of 24 inverters:

| Inverters down | Days | Inside a detected event |
|---|---|---|
| 1–2 | 972 | 118 (12%) |
| 3–5 | 239 | 45 (19%) |
| 6–11 | 19 | 6 (32%) |
| 12–24 | 6 | 6 (100%) |

**Several "outages" are the meter, not the plant.** The revenue meter normally reads 98.4% of the inverters' combined output. 8 of the 18 outage-type events have it reading under 90% of the inverters' total. In 4 "full outages" (2019-02-22, 2020-01-09, 2020-01-18, 2023-03-18), the meter read zero while the inverters were exporting. They can't export without a live grid, so those are meter or data dropouts. The headline **107-day partial outage in 2025** is the same: the inverters ran at 107% of expected throughout, and the meter recorded 18% less than they produced. That points to a metering fault (a failed current transformer on one phase, say) or a loss between the inverters and the meter, not lost generation at the panels. A technician sent to the inverters would have found nothing.

## What this changed

### 1. Outages include their partial first and last days

See above. 4902 went from 4 of 5 logged fault episodes to 5 of 5.

### 2. Inverter-level detection ([`solarmon/inverters.py`](../src/solarmon/inverters.py))

Where each inverter is logged, the pipeline compares every inverter with the median of its peers on the same sunny hours. One under 10% of its peers for 3+ days (gaps under a week bridged) is an **inverter outage**, ticketed with its number. Comparing inverters with each other cancels the weather and the model error, so a single dead inverter (about 4% of 2107) shows up even though the site total can't separate it from noise. When a site-level dip is just those ticketed inverters showing through, it isn't ticketed twice.

At 2107 this found **138 inverter outages** over eight years. Days with an inverter down now fall inside a detected event 88% of the time with 1–2 down (was 12%) and 93% with 3–5 down (was 19%). Those recall numbers aren't independent: the check and the score use the same inverter readings. The independent part is the simulated backtest, where all 60 planted inverter outages were found and named correctly. The app shows a heatmap of every inverter by day.

### 3. The meter check

The meter normally reads a steady share of the inverters' total: 98.2% at 2107, 99.1% at 4902 and 102.2% at 4903, measured interval by interval on matched readings. When it reads more than 10% under that, the two disagree, and the physics model decides which one moved: it's a **metering fault** only if the meter fell at least 5% below its own usual level and at least twice as far as the inverters did.

- **2107: 23 metering faults.** That includes the 107-day 2025 stretch, the four "full outages" where the meter read zero while the inverters exported, and 11 stretches where the meter read 11–23% under its usual share of the inverters' output. Those 11 were too small for the site-level detector (2107 alerts at about a 20% loss), so they were invisible before. Each ticket gives both shifts, for example "the meter read 77% of its usual level and the inverters 99% of theirs".
- **The tiebreak mattered.** On 44 days the meter and inverters disagreed but the meter matched the model and the inverters read high. That's an inverter data quirk, so it's counted in `meta.json` but not ticketed. Without the tiebreak, one 87-day stretch in 2020 would have sent someone to replace a working meter.
- **NIST: zero.** Both meters stayed within 3% of their usual share on every day, so the check added no false alarms there.

### 4. Snow from NOAA ([`solarmon/weather.py`](../src/solarmon/weather.py))

The update job pulls daily snow depth and snowfall from the three nearest GHCN-Daily stations. An outage, partial outage or soiling event with 25 mm or more of snow on the ground for at least half its days, or fresh snowfall just before it began, is labelled snow, and the ticket keeps what it looked like from the power data alone.

| Site | Before | After |
|---|---|---|
| 1430 outages/partial outages with snow on the ground | 11 | 1 |
| 1430 "soiling" events | 16 | 11 (7 have some nearby snow, but on fewer than half their days, so they're left alone) |
| 1430 snow events NOAA confirms | 44 of 44 | 60 of 60 |
| NIST outages relabelled | n/a | 0: the inverter fault logs say they were real, and the rule left every one alone |

## Limits

- The NIST fault codes aren't decoded (no manufacturer code table in the dataset), so "fault" means any nonzero code that coincides with stopped output, and a stop with no code isn't counted.
- NOAA stations sit 2–40 km from the sites, and CoCoRaHS volunteers don't report every day. Weather is local, especially snow at 1430's altitude.
- "Down" at 2107 means near-zero midday output. An inverter running at half power because of failed strings isn't counted, so 3.2% is a lower bound on what inverters explain.
- 2107's 2025 electrical file may share the 2025 irradiance file's UTC clock. That doesn't affect "down", which compares inverters with each other on the same day.
