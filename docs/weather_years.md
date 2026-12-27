# Weather-Year Selection

PowerGenome reads the weather years for hourly demand and wind, solar and hydro profiles
from `weather_year` in `data.yml`. You can give one year or a list. Each added year adds
8,760 rows to every profile, so memory use, file sizes and solve times grow with it.
The web app's [Weather Years step](web_app.md#step-9-weather-years) (Step 9) helps you
choose which ones, for the model regions you defined in Step 1.

The step does four things:

1. **Ranks every weather year by how typical it is** in each model region and in the whole
   system.
2. **Finds the best sets of 2–4 years**, if you can afford more than one.
3. **Counts extreme events by region and year**, and lists the worst weeks, which you can add
   later.
4. **Writes the years you choose** into the exported `data.yml`.

It runs in a few seconds, in the browser, from data that ships with the app.

!!! warning "Wind and solar come only from existing plants"
    Wind and solar profiles are the existing fleet's. A model region with no existing wind
    capacity has no wind profile, and one with no existing solar capacity has no solar
    profile. For that technology the region is left out of the scores and event counts,
    and its net load has no output from it. The results name any such regions. In z90,
    28 of 90 zones have no existing wind and 4 have no solar; in z134, 53 and 8 of 134.

!!! warning "Demand is undercounted where load was shed or lost"
    The demand profiles follow metered load, so they undercount demand where load was
    shed or lost to outages. Two events cut peak demand itself:

    * Winter Storm Uri (February 2021) in TX, OK, KS and NE
    * Winter Storm Elliott (December 2022) in TN, KY, NC and SC

    Using 2021 or 2022 in those states can understate peak demand and the capacity needed
    for resource adequacy. Hurricanes, storms and the 2020 COVID-19 lockdowns mostly lower
    energy instead. The step warns whenever one of these events touches your model
    regions; see [Known demand undercounts](#known-demand-undercounts).

## Options

| Option | Default | Meaning |
|---|---|---|
| Largest set of years | 3 | The biggest set to search, from 1 to 4 years |
| Wind share, solar share (Advanced) | 25%, 30% | Stylized wind and solar energy, as a share of demand, for net load |
| Recent-year weight (Advanced) | 1 (off) | Weights rise steadily across all years, from 2007 to 2023; this sets how many times 2023 counts relative to 2007 |
| Spread weight (Advanced) | 0.5 | Weight on matching the year-to-year spread when scoring sets of years (see [Sets of years](#sets-of-years)) |
| Candidate years (Advanced) | All 15 | Only these years are ranked and combined into sets. Every year still counts in the climatology they are scored against, and in event counts and extreme weeks |
| Must-include years (Advanced) | None | Every set includes these years, for example a year with a known stress event; the other slots go to the best-scoring years. They must be among the candidate years. Sizes too small to hold them are skipped |
| Check robustness across settings (Advanced) | On | Also scores every set under 9 settings and shows the most robust set (see [Robustness](#robustness-across-settings)). Adds a few seconds |

The model-region-to-zone mapping comes from Step 1, and the zone set, `z90` or `z134`,
from the zone set chosen there. Every analysis runs for each model region and for the
whole system, labelled `System` when there is more than one region.

## Results

The step shows the recommended year and sets, the single-year ranking, the best sets of
each size, the extreme weeks to consider, and notes on hydro, long-term temperature and
the method's limits. With the robustness check on, it also shows the most robust set of
each size, when that differs from the best one, and a robustness table.

Each recommended set's card shows:

* its score;
* its event coverage, against what a random set of that size would get;
* which of the system's worst weeks it contains;
* how many other sets score within 2% of it. Several sets often do: in the 23 western
  z90 zones, seven other 3-year sets are within 2% of the best. Treat close scores as
  ties, and choose among them on the extreme weeks and events they hold.

With must-include years, the cards and table also show how much worse each set scores
than the best set of the same size without them. In the western z90 zones, requiring 2022
gives 2011, 2016 and 2022, 4.2% worse than the best triple. That set holds the system's
worst peak week, worst energy week and worst week after hydro. Click **Use** on a year or set, or type years into **Weather years
for `data.yml`**, to write them into the exported `data.yml`:

```yaml
weather_year: [2011, 2021]
```

If the candidate years include a [known demand undercount](#known-demand-undercounts) in
your model regions, the results warn about it:

* a warning above the cards for each event that cut peak demand;
* a line on each card whose years include an event;
* a column in the single-year ranking;
* a **Known demand undercounts** table.

The field below the results warns about the events in the years you type. With the field
blank, it lists the events in all 15 years, since PowerGenome then uses every year. The
exported `data.yml` names the events in your years in a comment under `weather_year`.

Use the extreme-weeks table to decide whether a stressful week, for example a winter
net-load peak, lies outside the chosen years. If it does, you can add that week's year,
or treat the week as an extreme period in time clustering.

### Total and peak demand

The **Total and peak demand vs. all 15 years** chart shows what each option keeps of the
full record. Each strip is one option or one model region:

* The gray band runs from the lowest to the highest of the 15 years, with a tick for each.
* Blue dots are the option's years.
* The dark line, and the percentage beside the strip, is the option's value: the
  **average** of its years for total demand, and the **highest** of its years for peak.

Total demand is relative to the equal-weight average of all 15 years, whatever the
recent-year weight. Peak demand is relative to the highest hourly peak in any year, so 0%
means the option includes the region's peak year. Both come from hourly demand for each
weather year's 8,760 UTC hours, the hours that `weather_year` selects. All strips in a column share one scale.

The top panel compares options for the whole system. The lower panel shows the option you
click for every model region, with the largest peak shortfall first by default. An option
can match total demand closely and still miss a region's peak by 10% or more, because
regions peak in different years. Zones in one state share a demand shape, so model regions
that split a state show the same percentages.

### Report

**Download report and CSVs (ZIP)** saves these files:

| File | Contents |
|---|---|
| `summary.md` | The recommendation, rankings, extreme weeks to consider, event counts, temperature context and caveats |
| `year_typicality.csv` | Score per region, year and variable, plus `all` and `no_temp` |
| `year_ranking.csv` | Demand-weighted mean score per year, and its worst region |
| `year_subsets.csv` | Top 5 sets for each size, which system extremes each contains, and its event coverage overall and by event type |
| `demand_by_year.csv` | Total demand (TWh) and peak (GW) by region and year, and each relative to the 15-year average and highest peak, as a fraction |
| `event_counts.csv` | Event days and independent events by event type, region and year |
| `extreme_weeks.csv` | Top 10 non-overlapping 7-day windows per region, on three net-load measures |
| `hydro_years.csv` | Annual hydro energy as % of average, and the lowest 30-day hydro |
| `temperature_context.csv` | Heat and cold days per year, 1998–2024 |
| `robustness.csv` | With the robustness check: the 5 most robust sets of each size, and the default best set, with their regret, settings won and rank under your settings |
| `robustness_scores.csv` | With the robustness check: every eligible set's score under each of the 9 settings |
| `demand_undercounts.csv` | Known demand undercounts in the candidate years that touch your model regions, with the states and regions affected |

## Method

### Data

All inputs are daily values for each ReEDS zone, in the zone's local standard time, for the
15 weather years 2007–2013 and 2016–2023. They are in `data/weather_years/<zone_set>/`.

| Variable | Source |
|---|---|
| Demand (daily mean and peak) | ReEDS EER2025 IRA-Low, 2050 (Zenodo 18435264), allocated to zones with county population weights in the PowerGenome-data 2026.12.15.v1 `reeds_load_transformed.parquet` (Zenodo 25256662) |
| Wind and solar capacity factor | Existing-fleet onshore wind and utility solar profiles from PowerGenome-data 2026.12.15.v1 existing resource groups (Zenodo 25256713): per-plant reV/SAM profiles calibrated to EIA-923. Zones without existing capacity have none. |
| Hydro | Conventional and run-of-river hydro from the same deposit: monthly EIA generation shaped to hourly |
| Temperature | ReEDS `temperature_state.h5` (Zenodo 19390491), state mean, 1998–2024 |
| Net load | Demand minus a stylized wind and solar fleet (below) |

`scripts/build_weather_year_inputs.py` rebuilds the data. It checks every input against a
pinned MD5, and it checks the temperature file against ReEDS `inputs/remote_files.csv`.
`data/weather_years/manifest.json` lists the inputs, their checksums and the outputs.

**Stylized net load.** In each ReEDS transmission group, wind and solar are sized to supply
25% and 30% of the group's demand. The capacity is spread across the group's zones in
proportion to existing wind and solar capacity. Net load is demand minus that output. The
stylized fleet has no wind in zones without existing wind, and no solar in zones without
existing solar. If no zone in a transmission group has existing wind or solar, the group
gets none of it. The data store the daily mean output, so the step can rescale it exactly
for any wind and solar share. Daily peak net load needs hourly data, so it is precomputed
for the default mix only.

**Aggregation to model regions.** Demand, hydro and net load are summed over a region's
zones. Wind and solar capacity factors are weighted by existing capacity, so a zone with a
few megawatts doesn't count as much as one with gigawatts. A region with no existing
capacity for a technology has no capacity factor for it. Temperature is weighted by mean
demand.

A region's daily peak is usually lower than the sum of its zones' daily peaks, because
zones peak at different hours. When a model region's zones match a hierarchy group
exactly (a state, transmission group, NERC region, interconnect or the whole zone set),
the step uses that group's coincident peaks, computed from hourly data. For any other
region:

* **Demand peaks are exact.** Each zone's demand is a fixed share of its state's demand,
  because ReEDS splits state demand among counties with fixed load participation factors.
  The data include hourly demand for every state, so the step rebuilds the region's
  hourly demand and takes the daily maximum.
* **Net-load peaks are an upper bound.** Net load also depends on each zone's own hourly
  wind and solar output, which isn't stored. The step adds up the zones' daily net-load
  peaks, which overstates the coincident peak, and says so in the summary.

### Single-year typicality

For each region and variable (demand, wind CF, solar CF, hydro, net load and
temperature), a year is described by its 12 monthly means and 10 deciles of daily values.
Each feature is standardized against its mean and standard deviation across years. A
variable's score is the RMS of those z-scores, and a region's score is the mean over
variables, leaving out wind or solar where the region has no existing capacity. A year
that matches the climatology scores 0. The ranking uses the
demand-weighted mean over model regions. It also reports each year's worst region, and a
score without temperature, since zones in one state share a temperature series.

### Sets of years

A single year scores its single-year typicality, so the "Most typical year" card, the
ranking table and the report always agree. One year has no spread across years, so the
spread weight doesn't apply to it.

A set of two or more years is scored on how well its years, pooled, reproduce the all-year
climatology of the same standardized features:

* **mean error:** the RMS difference between the set's mean features and the climatology.
* **spread error:** the RMS difference between the set's spread across years and the full
  record's.
* **score:** `sqrt((1 − w) · mean_error² + w · spread_error²)`, where `w` is the spread
  weight (default 0.5). At 0 only the mean error counts: the best set can be near-identical
  typical years, or a hot year and a cold one that cancel out. At 1 only the spread counts,
  and the set's average can drift.

Regions count in proportion to their mean demand, and each region's variables count
equally. The step checks every combination of up to 4 years (1,365 sets of 4 from 15
years). For each set it also reports:

* which of the system's worst weeks the set contains;
* how many model regions have their worst week in it;
* its **event coverage**, against the share expected by chance, N/15.

Event coverage counts each event type equally. For each model region and event type, it
takes the share of that type's historical event days that fall in the set's years. It
weights those shares by mean demand across the regions that have that event type, then
averages over event types. Counting days instead would let month-long hydro lulls swamp
everything else: in the western z90 zones they make up about 27,500 event days, against
about 1,300 each for heat, cold and high demand. The CSV also gives each type's coverage.

### Robustness across settings

The best set can depend on the settings. In the western z90 zones, the best triple at
spread weight 0.25, 0.5 and 0.75 is a different set each time, with no year in common.
The robustness check scores every eligible set under 9 settings: spread weight 0.25,
0.5 and 0.75, times recent-year weight 1x, 2x and 4x. Single years have no spread, so only
the 3 recent-year weights apply to them. Candidate and must-include years stay fixed.

In each setting, a set's **regret** is how much worse it scores than the best set of its
size: its score divided by the best score, minus 1. For each set the step reports:

* its worst-case and mean regret;
* how many settings it wins (ties count);
* the share of settings where it is within 5% of the best;
* its rank under your own settings.

The **most robust set** has the smallest worst-case regret; ties go to the lower mean
regret. It can win no single setting and still be the safest choice. In the western z90
zones, the most robust triple is 2011, 2021 and 2023: at most 7.3% worse than the best in
any setting. The default best triple, 2011, 2013 and 2021, is up to 19.4% worse.

### Extreme events

Each region's event days are found with thresholds pooled across all years:

* heat: daily mean temperature ≥ p99; cold: ≤ p1
* high demand: daily peak ≥ p99
* 3-day wind lull, solar lull and combined wind-and-solar drought: ≤ p1. A region with
  no wind or no solar has no lull for that technology, and one with neither has no
  drought, since a constant series has no extremes.
* high net load: daily peak ≥ p99, and 3-day mean ≥ p99
* hydro lull: 30-day generation at or below 80% of the normal for that day of year

Event days separated by at most one day count as one independent event. Rolling windows
bridge short gaps, such as a missing December 31, but never span the 2014–2015 gap.

The step also finds each region's top non-overlapping 7-day windows on three measures:

* mean net load (energy stress)
* maximum hourly net load (capacity stress)
* mean net load after subtracting hydro

The summary suggests extreme weeks to add:

* the system's worst week by maximum hourly net load;
* its worst summer and worst winter weeks by mean net load;
* its worst week after hydro;
* each region's worst week, where it doesn't overlap one already listed.

### Known demand undercounts

The ReEDS EER2025 demand profiles (Zenodo 18435264) are benchmarked to metered load for
each weather year. Metered load falls when load is shed or lost to outages, so the profiles
undercount the demand that weather and the modeled equipment would produce. ReEDS's 2024
calibration (`calibrate_hourly_state_load_to_historical_annuals` in `hourly_load.py`) adds
one offset per state and weather year, spread evenly over every hour. It doesn't fill in
the dip, so the low hours stay low. The weather-year data here come from the same
profiles. In the bundled data, February 16, 2021 was as cold in Texas as February 14,
but its peak demand is 12% lower. Florida's daily mean demand falls from about 48 GW to
31 GW during Irma.

The table below lists the windows found so far. They come from the residuals of a weather
regression on EER2025 (2025 planning year), checked against EIA-930 hourly load. Dates are
in UTC−6. Severity is the daily shortfall against weather-expected load. **Peak** marks
events at record cold, when load shedding cut the peak itself.

| Year | Event | States | Dates | Severity | Peak |
|---:|---|---|---|---|---|
| 2016 | Hurricane Matthew | SC | Oct 7–12 | 21% on the worst day | No |
| 2017 | Hurricane Irma | FL | Sep 9–18 | 44% on the worst day | No |
| 2017 | October windstorm | ME | Oct 30 – Nov 4 | 21% | No |
| 2018 | Hurricane Florence | NC, SC | Sep 13–18 | 15% | No |
| 2020 | COVID-19 lockdowns | All, largest in MI, WY, MN, ND, WI, IN, OH | Mar 15 – about Jun 30 | 1–10 percentage points, April–June | No |
| 2020 | Tropical Storm Isaias | NJ, CT | Aug 4–10 | 13% | No |
| 2020 | Hurricane Laura | LA | Aug 26 – Sep 14 | 14% | No |
| 2020 | Hurricane Delta | LA, AR, MS | Oct 8–13 | 19% | No |
| 2021 | Winter Storm Uri load shedding | TX (ERCOT); smaller SPP load shedding in OK, KS, NE | Feb 15–19 | About 20%; ERCOT fell from about 66 to 44 GW in the coldest hours | **Yes** |
| 2021 | Hurricane Ida | LA, MS, AR | Aug 29 – Sep 12 | 20% | No |
| 2022 | Hurricane Ian | FL | Sep 29 – Oct 3 | 12% | No |
| 2022 | Winter Storm Elliott rolling blackouts | TN, KY (TVA), NC, SC (Duke) | Dec 23–24 | A few hours; not measured, likely a few percent at the peak | **Yes** |
| 2023 | December storm | ME | Dec 18–21 | 28% | No |

An event touches a model region when any of the region's zones is in one of its states,
using the zone-to-state mapping from Step 1. Every zone's demand is a fixed share of its
state's demand, so every zone in an affected state carries the dip. For example, `TX_EP`
(El Paso, in WECC) shows the Uri dip, though load was shed in ERCOT.

The step only warns. It doesn't change the demand data, the scores or the extreme weeks.
Because the profiles undercount these events, the ranking and the extreme-weeks table
also see the affected stretches as milder than they were. If peak demand matters for your
study, for example resource adequacy or reserve margins, consider these options:

* choose years without a peak event;
* add the event's week back as an extreme period with demand raised;
* check peak demand against another source.

The table is `DEMAND_UNDERCOUNTS` in `web/weather_year_utils.py`. It is not exhaustive:
smaller or shorter outages may not show up in daily residuals.

### Long-term context

Temperature goes back to 1998, so the summary compares heat days in the profile years with
the full 1998–2024 record. In WECC, 2016–2024 has about 6 heat days a year against about 1
in 2007–2015, so weighting all years equally under-represents recent heat.
**Recent-year weight** gives recent years more weight in the climatology that years are
scored against. The weights rise steadily across all years, by the same factor each year,
so 2023 counts the chosen number of times as much as 2007.

## Limits

* **Demand** is one scenario: ReEDS EER2025 IRA-Low for 2050. It follows metered load,
  so it undercounts demand during load shedding, storm outages and COVID-19 lockdowns
  (see [Known demand undercounts](#known-demand-undercounts)).
* **Wind and solar** are the existing fleet's profiles only. Regions without existing wind
  or solar have no profile for that technology, even if the model will build it there.
  New-build sites, which ReEDS supply-curve profiles cover, can differ.
* **Temperature** is state-level, so zones in one state share a series.
* **Hydro** is monthly generation shaped to hourly. It is good for seasonal and drought
  analysis, not for weekly swings.
* **Net load** comes from a stylized mix. Transmission and storage are not modeled.
* **Missing years:** 2014, 2015 and 2024 are not in the demand, wind and solar profiles.
* **Days** are in each zone's local standard time. A multi-zone region sums zone days,
  which can be an hour or two apart.

## Checks against the reference analysis

The method was first developed for WECC on the z90 zones, using ReEDS supply-curve wind
and solar profiles. Run on those inputs, this code reproduces that analysis:

* the most typical years are 2018, 2008 and 2007;
* the worst 7-day mean net load starts 2022-12-17, with or without hydro;
* the worst 7-day maximum hourly net load starts 2020-08-08, then 2022-08-30.

The test runs when `WEATHER_YEAR_REFERENCE_DIR` points to the reference outputs.

With the committed existing-fleet wind and solar, the 23 western z90 zones give the
following:

* **Typical years:** 2018 is still the most typical year, by zone and by transmission group.
* **Hydro:** WECC hydro energy for 2021, 2022 and 2023 is 82%, 90% and 86% of average, and
  2011 is 129%.
* **Worst week after hydro:** starts 2022-12-18.
* **Worst 7-day mean net load:** starts 2011-12-07; the 2022 December week ranks third.
* **Worst maximum hourly net load:** the weeks starting 2022-08-31, 2017-08-26 and
  2020-08-08 come first.

The existing fleet's wind is more concentrated in a few zones than the supply-curve
potential, so the net-load weeks shift. `tests/test_weather_year_utils.py` checks these
results.
