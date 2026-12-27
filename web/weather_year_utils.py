"""Weather-year selection for PowerGenome model regions.

Ranks the ReEDS weather years by how typical each is, finds the best sets of a few
years, counts extreme events and lists extreme weeks, all from the daily zone-level
data built by ``scripts/build_weather_year_inputs.py``.

This module depends only on numpy and pandas (plus PyYAML to read settings) so it
can run in the browser app as well as from ``scripts/select_weather_years.py``.

Method, ported from the WECC z90 reference analysis:

* Typicality: for each region and variable, a year's 12 monthly means and 10 deciles
  of daily values are standardized against the mean and standard deviation across
  years. A variable's score is the RMS over those features; a region's score is the
  mean over variables. Lower is more typical.
* Subsets: a set of two or more years is scored on how well its pooled features
  match the all-year climatology, both the mean and the spread across years. A
  single year scores its typicality, so the ranking and the sets agree.
* Robustness: optionally, every set is scored under a grid of spread and recent-year
  weights; the most robust set has the smallest worst-case regret.
* Events: event-day thresholds are pooled across all years for each region; event
  days separated by at most one day count as one independent event. Constant series
  (no wind or solar) have no events. Event coverage averages, over event types, the
  demand-weighted share of each type's days that falls in a set's years.
* Known demand undercounts: :data:`DEMAND_UNDERCOUNTS` lists windows where metered
  load, and so the demand profiles, fell short of weather-driven demand (load
  shedding, storm outages, COVID-19). The results warn when one touches the model
  regions; the demand data are not changed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path

import numpy as np
import pandas as pd

DEFAULT_WIND_SHARE = 0.25
DEFAULT_SOLAR_SHARE = 0.30
SYSTEM = "System"
PCT = 0.99
HYDRO_LULL_RATIO = 0.8
MAX_BRIDGED_GAP_DAYS = 7
QUANTILES = np.linspace(0.05, 0.95, 10)
VARIABLES = {
    "demand_mean_mw": "demand",
    "wind_cf": "wind CF",
    "solar_cf": "solar CF",
    "hydro_mw": "hydro",
    "netload_mean_mw": "net load",
    "temp_mean_c": "temperature",
}
WEEK_METRICS = {
    "7-day mean net load": ("netload_mean_mw", "mean"),
    "7-day max hourly net load": ("netload_peak_mw", "max"),
    "7-day mean net load after hydro": ("netload_after_hydro_mw", "mean"),
}
HYDRO_EVENT = "Hydro lull (30-day generation <= 80% of normal)"
EVENT_KEYS = {
    "Heat (daily mean temp >= p99)": "heat",
    "Cold (daily mean temp <= p1)": "cold",
    "High demand (daily peak >= p99)": "high_demand",
    "Wind lull (3-day wind CF <= p1)": "wind_lull",
    "Solar lull (3-day solar CF <= p1)": "solar_lull",
    "VRE drought (3-day wind+solar output <= p1)": "vre_drought",
    "High net load, peak (daily peak >= p99)": "netload_peak",
    "High net load, 3-day energy (>= p99)": "netload_3day",
    HYDRO_EVENT: "hydro_lull",
}
NEAR_TIE = 0.02
ROBUST_WITHIN = 0.05
ROBUST_SPREAD_WEIGHTS = (0.25, 0.5, 0.75)
ROBUST_RECENT_WEIGHTS = (1.0, 2.0, 4.0)


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


@dataclass
class WeatherData:
    """Daily zone-level inputs for one zone set."""

    zone_set: str
    zone_daily: pd.DataFrame
    zones: pd.DataFrame
    group_peaks: pd.DataFrame
    state_temperature: pd.DataFrame | None = None
    state_demand: pd.DataFrame | None = None

    def __post_init__(self):
        self.zone_daily = decode_zone_daily(self.zone_daily, self.zones)
        self.group_peaks = decode_integers(self.group_peaks)
        if self.state_temperature is not None:
            self.state_temperature = decode_integers(self.state_temperature)
        if self.state_demand is not None and "utc_hour" in self.state_demand:
            demand = self.state_demand.drop(columns="utc_hour")
            demand.index = pd.to_datetime(
                self.state_demand["utc_hour"].astype("int64"), unit="h"
            ).rename("datetime_utc")
            self.state_demand = demand


def decode_integers(frame: pd.DataFrame) -> pd.DataFrame:
    """Turn the builder's integer columns back into floats.

    A column ``<name>_x<N>`` holds ``round(value * N)``; other integer value columns
    hold whole MW. Columns that are already floats pass through.
    """
    out = frame.copy()
    for col in list(out.columns):
        if col in ("utc_offset",) or not pd.api.types.is_integer_dtype(out[col]):
            continue
        name, _, scale = col.rpartition("_x")
        values = out.pop(col).astype("float64")
        if name and scale.isdigit():
            out[name] = values / int(scale)
        else:
            out[col] = values
    return out


def decode_zone_daily(zone_daily: pd.DataFrame, zones: pd.DataFrame) -> pd.DataFrame:
    """Float zone-day columns, with stylized wind and solar output added if absent.

    Stylized output is the zone's daily capacity factor times its stylized capacity.
    """
    out = decode_integers(zone_daily)
    for tech in ("wind", "solar"):
        if f"{tech}_gen_mw" not in out:
            cap = out["zone"].map(zones[f"{tech}_stylized_mw"]).fillna(0.0)
            out[f"{tech}_gen_mw"] = out[f"{tech}_cf"].fillna(0.0) * cap
    return out


def load_weather_data(data_dir: str | Path, zone_set: str) -> WeatherData:
    """Read the committed inputs for a zone set from ``data/weather_years``."""
    root = Path(data_dir)
    folder = root / zone_set
    if not (folder / "zone_daily.parquet").exists():
        raise FileNotFoundError(f"No weather-year data for {zone_set} in {root}")
    temps = root / "state_temperature_daily.parquet"
    demand = root / "state_hourly_demand.parquet"
    return WeatherData(
        zone_set=zone_set,
        zone_daily=pd.read_parquet(folder / "zone_daily.parquet"),
        zones=pd.read_csv(folder / "zones.csv").set_index("zone"),
        group_peaks=pd.read_parquet(folder / "group_daily_peaks.parquet"),
        state_temperature=pd.read_parquet(temps) if temps.exists() else None,
        state_demand=pd.read_parquet(demand) if demand.exists() else None,
    )


def read_model_definition(path: str | Path) -> dict:
    """Load model_definition.yml, or the YAML file defining model_regions in a folder."""
    import yaml

    path = Path(path)
    candidates = (
        sorted(path.glob("*.yml")) + sorted(path.glob("*.yaml"))
        if path.is_dir()
        else [path]
    )
    for candidate in candidates:
        with open(candidate) as f:
            settings = yaml.safe_load(f) or {}
        if isinstance(settings, dict) and settings.get("model_regions"):
            return settings
    raise ValueError(f"No settings file with model_regions found at {path}")


def region_zone_map(
    model_regions: list[str],
    region_aggregations: dict[str, list[str]] | None,
    known_zones,
) -> dict[str, list[str]]:
    """Map each model region to its ReEDS zones.

    A model region is either a key of ``region_aggregations`` or a zone itself.
    """
    known = set(known_zones)
    aggregations = region_aggregations or {}
    mapping, seen, problems = {}, {}, []
    for region in model_regions:
        region = str(region)
        zones = [str(z) for z in aggregations.get(region, [region])]
        unknown = sorted(set(zones) - known)
        if unknown:
            problems.append(f"{region}: unknown zones {', '.join(unknown)}")
        for zone in zones:
            if zone in seen and seen[zone] != region:
                problems.append(f"zone {zone} is in both {seen[zone]} and {region}")
            seen[zone] = region
        mapping[region] = list(dict.fromkeys(zones))
    if problems:
        raise ValueError(
            "Model regions do not map to known zones:\n  " + "\n  ".join(problems)
        )
    if not mapping:
        raise ValueError("No model regions given")
    return mapping


def detect_zone_set(zones, zone_sets: dict[str, set]) -> str:
    """Name the one zone set that contains every zone."""
    zones = set(zones)
    matches = [name for name, members in zone_sets.items() if zones <= set(members)]
    if len(matches) != 1:
        raise ValueError(
            "Cannot tell the zone set from the region names; pass --zone-set "
            f"(matches: {matches or 'none'})"
        )
    return matches[0]


# ---------------------------------------------------------------------------
# Aggregation to model regions
# ---------------------------------------------------------------------------


@dataclass
class RegionData:
    """Daily series by model region (columns) for each variable (dict key)."""

    daily: dict[str, pd.DataFrame]
    weights: pd.Series
    regions: list[str]
    exact_peaks: dict[str, str]
    notes: list[str] = field(default_factory=list)
    no_existing: dict[str, list[str]] = field(default_factory=dict)
    # (mean MW, peak MW) by weather year and region, from hourly demand if available.
    yearly_demand: tuple[pd.DataFrame, pd.DataFrame] | None = None

    @property
    def all_regions(self) -> list[str]:
        return list(self.daily["demand_mean_mw"].columns)


def _weighted_mean(frame, weights):
    w = weights[weights > 0]
    if w.empty:
        return pd.Series(np.nan, index=frame.index)
    return frame[w.index] @ (w / w.sum())


def _group_lookup(
    zones: pd.DataFrame, peaks: pd.DataFrame
) -> dict[frozenset, tuple[str, str]]:
    """Zone sets of hierarchy groups that have precomputed coincident peaks."""
    available = set(zip(peaks["level"], peaks["group"].astype(str)))
    candidates = [(frozenset(zones.index), "all", "all")]
    for level in ("interconnect", "nercr", "transreg", "transgrp", "st"):
        if level in zones.columns:
            for group, idx in zones.groupby(level).groups.items():
                candidates.append((frozenset(idx), level, str(group)))
    lookup = {}
    for key, level, group in candidates:
        if (level, group) in available:
            lookup.setdefault(key, (level, group))
    return lookup


def coincident_demand_peak(data: WeatherData, zones: list[str]) -> pd.Series | None:
    """Exact daily coincident demand peak of a set of zones, from hourly state demand.

    Each zone's hourly demand is its ``state_demand_share`` of its state's series. Days
    are local standard days in the UTC offset holding most of the zones' demand, and
    only full days count. Returns None when hourly state demand is not available.
    """
    meta = data.zones
    if data.state_demand is None or "state_demand_share" not in meta.columns:
        return None
    m = meta.loc[zones]
    weights = m.groupby("st")["state_demand_share"].sum()
    hourly = data.state_demand[list(weights.index.astype(str))]
    total = hourly.to_numpy(dtype="float64") @ weights.to_numpy()
    offset = int(m.groupby("utc_offset")["mean_demand_mw"].sum().idxmax())
    day = (pd.DatetimeIndex(hourly.index) + pd.Timedelta(hours=offset)).floor("D")
    grouped = pd.Series(total, index=day).groupby(level=0)
    peak = grouped.max()[grouped.size() == 24]
    peak.index = peak.index.rename("date")
    return peak


def yearly_hourly_demand(
    data: WeatherData, members: dict[str, list[str]]
) -> tuple[pd.DataFrame, pd.DataFrame] | None:
    """Mean and coincident peak demand (MW) by weather year for each set of zones.

    A weather year is a block of UTC hours, as ``weather_year`` selects it. Local-day
    data would move the evening of December 31 into the wrong year. Returns None when
    hourly state demand is not available.
    """
    meta = data.zones
    if data.state_demand is None or "state_demand_share" not in meta.columns:
        return None
    states = data.state_demand.columns
    shares = pd.DataFrame(
        {
            region: meta.loc[zones].groupby("st")["state_demand_share"].sum()
            for region, zones in members.items()
        }
    )
    shares = shares.reindex(states).fillna(0.0)
    hourly = data.state_demand.to_numpy(dtype="float64")
    years = data.state_demand.index.year
    mean, peak = {}, {}
    for year in sorted(set(years)):
        demand = hourly[years == year] @ shares.to_numpy()
        mean[year], peak[year] = demand.mean(axis=0), demand.max(axis=0)
    return tuple(
        pd.DataFrame.from_dict(d, orient="index", columns=shares.columns)
        for d in (mean, peak)
    )


def aggregate_regions(
    data: WeatherData,
    region_map: dict[str, list[str]],
    wind_share: float = DEFAULT_WIND_SHARE,
    solar_share: float = DEFAULT_SOLAR_SHARE,
) -> RegionData:
    """Aggregate daily zone data to model regions and the whole system.

    Demand, hydro and net load are summed. Wind and solar capacity factors are
    weighted by existing capacity; temperature by mean demand. Mean net load uses
    the stylized wind and solar sized per transmission group, scaled to the given
    energy shares. Daily peaks do not add across zones: a region whose zones match a
    hierarchy group exactly uses that group's coincident peaks. Otherwise the demand
    peak is computed exactly from hourly state demand (when available) and the net-load
    peak is the sum of zone peaks (an upper bound).
    """
    zones = data.zones
    model_zones = [z for zs in region_map.values() for z in zs]
    zd = data.zone_daily[data.zone_daily["zone"].isin(model_zones)]
    cols = [
        "demand_mean_mw",
        "demand_peak_mw",
        "wind_cf",
        "solar_cf",
        "wind_gen_mw",
        "solar_gen_mw",
        "netload_peak_mw",
        "hydro_mw",
        "temp_mean_c",
    ]
    wide = {
        c: zd.pivot(index="date", columns="zone", values=c).astype(float) for c in cols
    }
    complete = wide["demand_mean_mw"][model_zones].notna().all(axis=1)
    wide = {c: f.loc[complete] for c, f in wide.items()}
    wind_scale = wind_share / DEFAULT_WIND_SHARE
    solar_scale = solar_share / DEFAULT_SOLAR_SHARE

    peaks = data.group_peaks.copy()
    peaks["date"] = pd.to_datetime(peaks["date"])
    lookup = _group_lookup(zones, peaks)
    regions = list(region_map)
    members = dict(region_map)
    if len(regions) > 1:
        members[SYSTEM] = model_zones

    out = {
        k: {}
        for k in list(VARIABLES)
        + [
            "demand_peak_mw",
            "netload_peak_mw",
            "vre_output_frac",
            "wind_gen_mw",
            "solar_gen_mw",
        ]
    }
    exact, exact_demand = {}, []
    for region, zs in members.items():
        demand = wide["demand_mean_mw"][zs].sum(axis=1)
        wind_gen = wide["wind_gen_mw"][zs].sum(axis=1) * wind_scale
        solar_gen = wide["solar_gen_mw"][zs].sum(axis=1) * solar_scale
        out["demand_mean_mw"][region] = demand
        out["wind_gen_mw"][region] = wind_gen
        out["solar_gen_mw"][region] = solar_gen
        out["netload_mean_mw"][region] = demand - wind_gen - solar_gen
        out["vre_output_frac"][region] = (wind_gen + solar_gen) / demand.mean()
        out["hydro_mw"][region] = wide["hydro_mw"][zs].sum(axis=1)
        out["wind_cf"][region] = _weighted_mean(
            wide["wind_cf"][zs].fillna(0.0), zones.loc[zs, "wind_existing_mw"]
        )
        out["solar_cf"][region] = _weighted_mean(
            wide["solar_cf"][zs].fillna(0.0), zones.loc[zs, "solar_existing_mw"]
        )
        out["temp_mean_c"][region] = _weighted_mean(
            wide["temp_mean_c"][zs], zones.loc[zs, "mean_demand_mw"]
        )
        key = frozenset(zs)
        if len(zs) == 1:
            out["demand_peak_mw"][region] = wide["demand_peak_mw"][zs[0]]
            out["netload_peak_mw"][region] = wide["netload_peak_mw"][zs[0]]
            exact[region] = f"zone {zs[0]}"
        elif key in lookup:
            level, group = lookup[key]
            p = peaks[(peaks["level"] == level) & (peaks["group"] == group)]
            p = p.set_index("date").reindex(demand.index)
            out["demand_peak_mw"][region] = p["demand_peak_mw"].astype(float)
            out["netload_peak_mw"][region] = p["netload_peak_mw"].astype(float)
            exact[region] = f"{level} {group}"
        else:
            coincident = coincident_demand_peak(data, zs)
            if coincident is None:
                out["demand_peak_mw"][region] = wide["demand_peak_mw"][zs].sum(axis=1)
            else:
                out["demand_peak_mw"][region] = coincident.reindex(demand.index)
                exact_demand.append(region)
            out["netload_peak_mw"][region] = wide["netload_peak_mw"][zs].sum(axis=1)

    daily = {k: pd.DataFrame(v) for k, v in out.items()}
    daily["netload_after_hydro_mw"] = daily["netload_mean_mw"] - daily["hydro_mw"]
    weights = pd.Series(
        {r: daily["demand_mean_mw"][r].mean() for r in regions}, name="mean_demand_mw"
    )
    notes = []
    approx = [r for r in members if r not in exact]
    if approx and set(approx) <= set(exact_demand):
        notes.append(
            "Daily net-load peaks for "
            + ", ".join(approx)
            + " are sums of zone peaks, an upper bound on the coincident peak (no "
            "hierarchy group matches their zones). Their demand peaks are exact, "
            "from hourly state demand."
        )
    elif approx:
        notes.append(
            "Daily peaks for "
            + ", ".join(approx)
            + " are sums of zone peaks, an upper "
            "bound on the coincident peak (no hierarchy group matches their zones)."
        )
    if (wind_share, solar_share) != (DEFAULT_WIND_SHARE, DEFAULT_SOLAR_SHARE):
        notes.append(
            "Peak net load uses the default 25% wind / 30% solar mix; mean net load uses "
            f"the requested {wind_share:.0%} / {solar_share:.0%} mix."
        )
    no_existing = {
        tech: [r for r in regions if daily[f"{tech}_cf"][r].isna().all()]
        for tech in ("wind", "solar")
    }
    return RegionData(
        daily=daily,
        weights=weights,
        regions=regions,
        exact_peaks=exact,
        notes=notes,
        no_existing={k: v for k, v in no_existing.items() if v},
        yearly_demand=yearly_hourly_demand(data, members),
    )


VRE_SOURCE_NOTE = (
    "Wind and solar profiles come only from existing plants. A model region with no "
    "existing wind or solar capacity has no profile for that technology."
)


def vre_coverage_note(rd: RegionData) -> str | None:
    """Which model regions have no existing wind or solar, and what that changes."""
    if not rd.no_existing:
        return None
    parts = [
        f"No existing {tech} capacity in {', '.join(regions)}: {tech} is left out of "
        f"{'its' if len(regions) == 1 else 'their'} scores and event counts, and "
        f"{'its' if len(regions) == 1 else 'their'} net load has no {tech} output."
        for tech, regions in rd.no_existing.items()
    ]
    return VRE_SOURCE_NOTE + " " + " ".join(parts)


# ---------------------------------------------------------------------------
# Known demand undercounts
# ---------------------------------------------------------------------------

ALL_STATES = "all"

# Weather-year windows where metered load, and so the ReEDS EER2025 demand profiles
# benchmarked to it, fell short of the demand that weather would produce. Found from
# residuals of a weather regression on EER2025 (2025 planning year), checked against
# EIA-930. Dates are in UTC-6. ``affects_peak`` marks events at or near record peak
# demand, where load shedding cut the peak itself.
DEMAND_UNDERCOUNTS = [
    {
        "weather_year": 2016,
        "event": "Hurricane Matthew",
        "states": ("SC",),
        "start": "2016-10-07",
        "end": "2016-10-12",
        "severity": "21% below expected on the worst day",
        "affects_peak": False,
        "note": "Storm outages.",
    },
    {
        "weather_year": 2017,
        "event": "Hurricane Irma",
        "states": ("FL",),
        "start": "2017-09-09",
        "end": "2017-09-18",
        "severity": "44% below expected on the worst day",
        "affects_peak": False,
        "note": "Storm outages.",
    },
    {
        "weather_year": 2017,
        "event": "October windstorm",
        "states": ("ME",),
        "start": "2017-10-30",
        "end": "2017-11-04",
        "severity": "21% below expected",
        "affects_peak": False,
        "note": "Storm outages.",
    },
    {
        "weather_year": 2018,
        "event": "Hurricane Florence",
        "states": ("NC", "SC"),
        "start": "2018-09-13",
        "end": "2018-09-18",
        "severity": "15% below expected",
        "affects_peak": False,
        "note": "Storm outages.",
    },
    {
        "weather_year": 2020,
        "event": "COVID-19 lockdowns",
        "states": (ALL_STATES,),
        "start": "2020-03-15",
        "end": "2020-06-30",
        "severity": "1 to 10 percentage points below expected in April to June",
        "affects_peak": False,
        "note": "Largest in MI, WY, MN, ND, WI, IN and OH; the end date is approximate.",
    },
    {
        "weather_year": 2020,
        "event": "Tropical Storm Isaias",
        "states": ("NJ", "CT"),
        "start": "2020-08-04",
        "end": "2020-08-10",
        "severity": "13% below expected",
        "affects_peak": False,
        "note": "Storm outages.",
    },
    {
        "weather_year": 2020,
        "event": "Hurricane Laura",
        "states": ("LA",),
        "start": "2020-08-26",
        "end": "2020-09-14",
        "severity": "14% below expected",
        "affects_peak": False,
        "note": "Storm outages.",
    },
    {
        "weather_year": 2020,
        "event": "Hurricane Delta",
        "states": ("LA", "AR", "MS"),
        "start": "2020-10-08",
        "end": "2020-10-13",
        "severity": "19% below expected",
        "affects_peak": False,
        "note": "Storm outages.",
    },
    {
        "weather_year": 2021,
        "event": "Winter Storm Uri load shedding",
        "states": ("TX", "OK", "KS", "NE"),
        "start": "2021-02-15",
        "end": "2021-02-19",
        "severity": (
            "about 20% below expected; ERCOT load fell from about 66 to 44 GW in the "
            "coldest hours"
        ),
        "affects_peak": True,
        "note": (
            "Rolling blackouts in ERCOT (TX); smaller SPP load shedding in OK, KS and "
            "NE. Zone demand is a fixed share of state demand, so every TX zone carries "
            "the dip, TX_EP (WECC) included."
        ),
    },
    {
        "weather_year": 2021,
        "event": "Hurricane Ida",
        "states": ("LA", "MS", "AR"),
        "start": "2021-08-29",
        "end": "2021-09-12",
        "severity": "20% below expected",
        "affects_peak": False,
        "note": "Storm outages.",
    },
    {
        "weather_year": 2022,
        "event": "Hurricane Ian",
        "states": ("FL",),
        "start": "2022-09-29",
        "end": "2022-10-03",
        "severity": "12% below expected",
        "affects_peak": False,
        "note": "Storm outages.",
    },
    {
        "weather_year": 2022,
        "event": "Winter Storm Elliott rolling blackouts",
        "states": ("TN", "KY", "NC", "SC"),
        "start": "2022-12-23",
        "end": "2022-12-24",
        "severity": "a few hours; size not measured, likely a few percent at the peak",
        "affects_peak": True,
        "note": "Rolling blackouts in TVA (TN, KY) and Duke Energy (NC, SC).",
    },
    {
        "weather_year": 2023,
        "event": "December storm",
        "states": ("ME",),
        "start": "2023-12-18",
        "end": "2023-12-21",
        "severity": "28% below expected",
        "affects_peak": False,
        "note": "Storm outages.",
    },
]

UNDERCOUNT_COLUMNS = [
    "weather_year",
    "event",
    "start",
    "end",
    "states",
    "regions",
    "severity",
    "affects_peak",
    "note",
]

UNDERCOUNT_CAUSE = (
    "The ReEDS EER2025 demand profiles follow metered historical load, so they keep "
    "the drop when load was shed or lost to outages. ReEDS's 2024 calibration only "
    "shifts each state's total for a weather year, spread evenly over every hour, so "
    "the hourly shape still has the dip."
)


def undercount_table() -> pd.DataFrame:
    """Every known undercount window, one row per event, with states as text."""
    table = pd.DataFrame(DEMAND_UNDERCOUNTS)
    table["states"] = table["states"].apply(" ".join)
    return table[[c for c in UNDERCOUNT_COLUMNS if c != "regions"]]


def region_states(region_map: dict[str, list[str]], zone_state) -> dict[str, list[str]]:
    """Model region -> sorted states of its zones, from a zone -> state mapping."""
    lookup = dict(zone_state)
    return {
        region: sorted({str(lookup[z]) for z in zones if z in lookup})
        for region, zones in region_map.items()
    }


def demand_undercounts(states_by_region: dict[str, list[str]], years) -> pd.DataFrame:
    """Known undercount windows that touch the model regions in ``years``.

    ``states`` lists the event's states inside the model regions and ``regions`` the
    regions that contain them. Rows that affect peak demand come first.
    """
    years = {int(y) for y in (years or ())}
    rows = []
    for event in DEMAND_UNDERCOUNTS:
        if event["weather_year"] not in years:
            continue
        everywhere = ALL_STATES in event["states"]
        hit = {
            region: sorted(states if everywhere else set(states) & set(event["states"]))
            for region, states in states_by_region.items()
        }
        hit = {region: states for region, states in hit.items() if states}
        if not hit:
            continue
        states = sorted({s for ss in hit.values() for s in ss})
        rows.append(
            {
                **event,
                "states": (
                    [ALL_STATES]
                    if everywhere
                    else [s for s in event["states"] if s in states]
                ),
                "regions": list(hit),
            }
        )
    if not rows:
        return pd.DataFrame(columns=UNDERCOUNT_COLUMNS)
    found = pd.DataFrame(rows)[UNDERCOUNT_COLUMNS]
    return found.sort_values(
        ["affects_peak", "weather_year", "start"], ascending=[False, True, True]
    ).reset_index(drop=True)


def undercount_dates(start: str, end: str) -> str:
    a, b = pd.Timestamp(start), pd.Timestamp(end)
    if a.month == b.month:
        return f"{a:%b} {a.day}–{b.day}, {b.year}"
    return f"{a:%b} {a.day} – {b:%b} {b.day}, {b.year}"


def _undercount_where(row, n_regions: int | None = None) -> str:
    regions = list(row["regions"])
    if ALL_STATES in row["states"]:
        where = "every state"
    else:
        where = ", ".join(row["states"])
    if n_regions and len(regions) == n_regions and n_regions > 3:
        return f"{where}; all {n_regions} model regions"
    return (
        f"{where}; model region{'s' if len(regions) != 1 else ''} {', '.join(regions)}"
    )


def undercount_message(row, n_regions: int | None = None) -> str:
    """A warning for one known undercount, stronger when it cut peak demand."""
    head = (
        f"{row['weather_year']} weather: {row['event']}, "
        f"{undercount_dates(row['start'], row['end'])} ({_undercount_where(row, n_regions)})."
    )
    if row["affects_peak"]:
        return (
            f"{head} Demand is undercounted at peak: {row['severity']}. "
            f"{UNDERCOUNT_CAUSE} Peak demand, and the capacity needed for resource "
            f"adequacy, may be understated in runs that use {row['weather_year']}. The "
            f"ranking and extreme weeks here also see this stretch as milder than it was."
        )
    return (
        f"{head} Demand is undercounted: {row['severity']}. The profiles follow metered "
        "load and keep this dip; ReEDS's calibration doesn't correct the hourly shape. "
        "This mostly lowers energy outside peak periods."
    )


def undercount_short(row) -> str:
    """A few words for a card or table cell: the event, its states, and if peak."""
    where = "all states" if ALL_STATES in row["states"] else ", ".join(row["states"])
    return (
        f"{row['weather_year']} {row['event']} ({where}"
        + ("; peak understated" if row["affects_peak"] else "")
        + ")"
    )


def undercount_notes(found: pd.DataFrame, years) -> list[str]:
    """Short notes on the known undercounts in ``years``."""
    if found is None or found.empty:
        return []
    years = {int(y) for y in years}
    return [
        undercount_short(row)
        for row in found.sort_values(["weather_year", "start"]).to_dict("records")
        if int(row["weather_year"]) in years
    ]


def undercount_yaml_comment(found: pd.DataFrame) -> str:
    """Comment lines for ``data.yml`` naming the known undercounts, or ''."""
    if found is None or found.empty:
        return ""
    lines = ["#   Known demand undercounts in these years (metered load was cut):"]
    for row in found.sort_values(["weather_year", "start"]).to_dict("records"):
        lines.append(
            f"#   - {undercount_short(row)}, {undercount_dates(row['start'], row['end'])}"
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Typicality and subsets
# ---------------------------------------------------------------------------


def year_weights(years, recent_weight: float = 1.0) -> pd.Series:
    """Weights that make the latest year count ``recent_weight`` times the earliest."""
    years = np.asarray(sorted(years))
    span = max(years[-1] - years[0], 1)
    w = recent_weight ** ((years - years[0]) / span)
    return pd.Series(w / w.sum(), index=years)


def year_features(series: pd.Series) -> pd.DataFrame | None:
    """Monthly means and deciles of daily values, one row per year."""
    s = series.dropna()
    if s.empty or s.abs().sum() == 0:
        return None
    year = s.index.year
    monthly = s.groupby([year, s.index.month]).mean().unstack()
    monthly.columns = [f"m{m:02d}" for m in monthly.columns]
    deciles = s.groupby(year).quantile(QUANTILES).unstack()
    deciles.columns = [f"q{q:.2f}" for q in deciles.columns]
    return pd.concat([monthly, deciles], axis=1)


def standardize(features: pd.DataFrame, weights: pd.Series) -> pd.DataFrame:
    """Z-scores against the (weighted) mean and standard deviation across years.

    With equal weights this is the sample standard deviation (ddof=1).
    """
    w = weights.reindex(features.index)
    w = w / w.sum()
    mean = features.mul(w, axis=0).sum()
    var = features.sub(mean).pow(2).mul(w, axis=0).sum() / (1 - (w**2).sum())
    std = np.sqrt(var).replace(0, np.nan)
    z = features.sub(mean).div(std)
    return z.dropna(axis=1, how="any")


def anomaly_blocks(rd: RegionData, years, recent_weight=1.0, variables=None):
    """Standardized features per (region, variable), keyed by (region, variable)."""
    variables = list(variables or VARIABLES)
    weights = year_weights(years, recent_weight)
    blocks = {}
    for region in rd.all_regions:
        for var in variables:
            series = rd.daily[var][region]
            series = series[series.index.year.isin(years)]
            features = year_features(series)
            if features is None or len(features) < 3:
                continue
            z = standardize(features.reindex(years), weights)
            if z.shape[1]:
                blocks[region, var] = z
    return blocks


def typicality(rd: RegionData, years, recent_weight=1.0, blocks=None) -> pd.DataFrame:
    """Per region and year: score for each variable, ``all`` and ``no_temp``."""
    if blocks is None:
        blocks = anomaly_blocks(rd, years, recent_weight)
    rows = []
    for region in rd.all_regions:
        per_var = {
            var: np.sqrt((blocks[region, var] ** 2).mean(axis=1))
            for var in VARIABLES
            if (region, var) in blocks
        }
        frame = pd.DataFrame(per_var, index=pd.Index(years)).reindex(
            columns=list(VARIABLES)
        )
        frame["all"] = frame.mean(axis=1)
        frame["no_temp"] = frame.drop(columns=["temp_mean_c", "all"]).mean(axis=1)
        rows.append(frame.assign(region=region).rename_axis("year").reset_index())
    out = pd.concat(rows, ignore_index=True)
    return out[["region", "year", *VARIABLES, "all", "no_temp"]]


def rank_years(scores: pd.DataFrame, rd: RegionData) -> pd.DataFrame:
    """Demand-weighted mean score over model regions, with each year's worst region."""
    model = scores[scores["region"].isin(rd.regions)].copy()
    w = rd.weights / rd.weights.sum()
    model["w"] = model["region"].map(w)
    rows = []
    for year, g in model.groupby("year"):
        worst = g.loc[g["all"].idxmax()]
        rows.append(
            {
                "year": year,
                "score": np.average(g["all"], weights=g["w"]),
                "score_no_temp": np.average(g["no_temp"], weights=g["w"]),
                "worst_region": worst["region"],
                "worst_region_score": worst["all"],
            }
        )
    ranked = pd.DataFrame(rows)
    system = scores[scores["region"] == SYSTEM].set_index("year")["all"]
    if not system.empty:
        ranked["system_score"] = ranked["year"].map(system)
    ranked = ranked.sort_values(["score", "year"], kind="stable").reset_index(drop=True)
    ranked.insert(0, "rank", np.arange(1, len(ranked) + 1))
    return ranked


def anomaly_matrix(rd: RegionData, years, recent_weight=1.0, blocks=None):
    """Years x features matrix whose squared row sum is the weighted mean square.

    Each model region counts in proportion to its mean demand, each of its variables
    equally, and each variable's features equally.
    """
    if blocks is None:
        blocks = anomaly_blocks(rd, years, recent_weight)
    w = rd.weights / rd.weights.sum()
    parts = []
    for region in rd.regions:
        vars_here = [v for v in VARIABLES if (region, v) in blocks]
        for var in vars_here:
            z = blocks[region, var]
            scale = np.sqrt(w[region] / len(vars_here) / z.shape[1])
            parts.append(z.to_numpy() * scale)
    return np.concatenate(parts, axis=1)


def set_score(mean_error, spread_error, spread_weight):
    """Score of a set of two or more years from its mean and spread errors."""
    return np.sqrt(
        (1 - spread_weight) * np.asarray(mean_error) ** 2
        + spread_weight * np.asarray(spread_error) ** 2
    )


def score_sets(
    rd: RegionData,
    years,
    candidates=None,
    sizes=(1, 2, 3),
    spread_weight=0.5,
    recent_weight=1.0,
    blocks=None,
) -> pd.DataFrame:
    """Score every combination of candidate years, one row per set.

    A single year scores its typicality (the demand-weighted mean over model regions
    of each region's mean per-variable score), the same number as the single-year
    ranking; one year has no spread across years, so the spread weight does not
    apply. Sets of two or more years score
    ``sqrt((1 - w) * mean_error**2 + w * spread_error**2)``, where ``mean_error`` is
    the RMS difference between the set's mean features and the climatology and
    ``spread_error`` compares the set's spread across years with the full record's.
    """
    years = sorted(years)
    candidates = sorted(candidates or years)
    if blocks is None:
        blocks = anomaly_blocks(rd, years, recent_weight)
    pos = {y: i for i, y in enumerate(years)}
    cand_idx = np.array([pos[y] for y in candidates])
    frames = []
    if 1 in sizes:
        ranking = rank_years(typicality(rd, years, blocks=blocks), rd)
        ranking = ranking[ranking["year"].isin(candidates)].sort_values("year")
        frames.append(
            pd.DataFrame(
                {
                    "n_years": 1,
                    "weather_years": [(int(y),) for y in ranking["year"]],
                    "score": ranking["score"].to_numpy(),
                    "mean_error": np.nan,
                    "spread_error": np.nan,
                }
            )
        )
    multi = [n for n in sizes if 1 < n <= len(candidates)]
    if multi:
        A = anomaly_matrix(rd, years, blocks=blocks)
        yw = year_weights(years, recent_weight).to_numpy()
        center = yw @ A
        hist_spread = np.sqrt(yw @ (A - center) ** 2)
        for n in multi:
            combos = cand_idx[np.array(list(combinations(range(len(candidates)), n)))]
            mean_err = np.empty(len(combos))
            spread_err = np.empty(len(combos))
            for start in range(0, len(combos), 256):
                sel = A[combos[start : start + 256]]
                mean_err[start : start + 256] = np.sqrt(
                    ((sel.mean(axis=1) - center) ** 2).sum(axis=1)
                )
                spread_err[start : start + 256] = np.sqrt(
                    ((sel.std(axis=1) - hist_spread) ** 2).sum(axis=1)
                )
            frames.append(
                pd.DataFrame(
                    {
                        "n_years": n,
                        "weather_years": [
                            tuple(years[j] for j in combo) for combo in combos
                        ],
                        "score": set_score(mean_err, spread_err, spread_weight),
                        "mean_error": mean_err,
                        "spread_error": spread_err,
                    }
                )
            )
    if not frames:
        return pd.DataFrame(
            columns=["n_years", "weather_years", "score", "mean_error", "spread_error"]
        )
    return pd.concat(frames, ignore_index=True)


def _rank_within_size(frame: pd.DataFrame) -> pd.DataFrame:
    """Sort by size, then score, then years (for deterministic ties); add ``rank``."""
    out = frame.assign(_key=frame["weather_years"].apply(tuple))
    out = out.sort_values(["n_years", "score", "_key"], kind="stable").drop(
        columns="_key"
    )
    out["rank"] = out.groupby("n_years").cumcount() + 1
    return out.reset_index(drop=True)


def _with_required(frame: pd.DataFrame, required) -> pd.DataFrame:
    required = set(required or ())
    if not required:
        return frame
    return frame[frame["weather_years"].apply(lambda ys: required <= set(ys))]


def best_subsets(
    rd: RegionData,
    years,
    candidates=None,
    sizes=(1, 2, 3),
    top=5,
    spread_weight=0.5,
    recent_weight=1.0,
    required=None,
    blocks=None,
    scored=None,
) -> pd.DataFrame:
    """The ``top`` sets of each size, ranked by score (see :func:`score_sets`).

    With ``required`` years, only sets containing all of them are ranked, and
    ``vs_unconstrained`` gives each set's score relative to the best set of the same
    size without the requirement (0.042 = 4.2% worse).
    """
    if scored is None:
        scored = score_sets(
            rd, years, candidates, sizes, spread_weight, recent_weight, blocks
        )
    ranked = _rank_within_size(_with_required(scored, required))
    if required:
        best_free = scored.groupby("n_years")["score"].min()
        ranked["vs_unconstrained"] = (
            ranked["score"] / ranked["n_years"].map(best_free) - 1
        )
    out = ranked[ranked["rank"] <= top].reset_index(drop=True)
    out["weather_years"] = out["weather_years"].apply(list)
    return out


def near_ties(scored: pd.DataFrame, required=None, within=NEAR_TIE) -> dict[int, int]:
    """For each size, how many other sets score within ``within`` of the best."""
    frame = _with_required(scored, required)
    out = {}
    for n, g in frame.groupby("n_years"):
        best = g["score"].min()
        out[int(n)] = int((g["score"] <= best * (1 + within)).sum() - 1)
    return out


def robustness(
    rd: RegionData,
    years,
    candidates=None,
    sizes=(1, 2, 3),
    required=None,
    spread_weights=ROBUST_SPREAD_WEIGHTS,
    recent_weights=ROBUST_RECENT_WEIGHTS,
    default=(0.5, 1.0),
    blocks_cache=None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Score every eligible set under each combination of spread and recent weight.

    Returns ``(summary, scores)``. ``scores`` has one row per set and one column per
    setting. In each setting a set's regret is its score over the best score of the
    same size, minus 1. ``summary`` gives each set's mean and maximum regret, how
    many settings it wins (ties count), the share of settings where it is within 5%
    of the best, and its rank under ``default`` (spread weight, recent weight).
    Single years have no spread, so only the recent weights vary for them. Rows are
    sorted by maximum regret, then mean regret, then years.
    """
    blocks_cache = {} if blocks_cache is None else blocks_cache
    columns = {}
    base = None
    for rw in recent_weights:
        if rw not in blocks_cache:
            blocks_cache[rw] = anomaly_blocks(rd, years, rw)
        scored = score_sets(
            rd, years, candidates, sizes, 0.5, rw, blocks=blocks_cache[rw]
        )
        scored = _with_required(scored, required).reset_index(drop=True)
        if base is None:
            base = scored[["n_years", "weather_years"]]
        single = scored["n_years"] == 1
        for sw in spread_weights:
            score = set_score(scored["mean_error"], scored["spread_error"], sw)
            columns[f"spread {sw:g}, recent {rw:g}x"] = np.where(
                single, scored["score"], score
            )
    scores = pd.concat([base, pd.DataFrame(columns)], axis=1)
    setting_cols = list(columns)
    default_col = f"spread {default[0]:g}, recent {default[1]:g}x"
    if default_col not in columns:
        bl = blocks_cache.get(default[1])
        if bl is None:
            bl = blocks_cache[default[1]] = anomaly_blocks(rd, years, default[1])
        d = _with_required(
            score_sets(rd, years, candidates, sizes, default[0], default[1], bl),
            required,
        ).reset_index(drop=True)
        default_score = d["score"].to_numpy()
    else:
        default_score = scores[default_col].to_numpy()
    rows = []
    for n, g in scores.groupby("n_years"):
        values = g[setting_cols].to_numpy(dtype=float)
        if n == 1:  # spread weight does not change single-year scores
            keep = [
                i
                for i, c in enumerate(setting_cols)
                if c.startswith(f"spread {spread_weights[0]:g},")
            ]
            values = values[:, keep]
        best = values.min(axis=0)
        with np.errstate(divide="ignore", invalid="ignore"):
            regret = np.where(
                best > 0,
                values / best - 1,
                np.where(values <= best, 0.0, np.inf),
            )
        d = default_score[g.index]
        default_rank = pd.Series(d).rank(method="min").astype(int).to_numpy()
        rows.append(
            pd.DataFrame(
                {
                    "n_years": n,
                    "weather_years": g["weather_years"].to_numpy(),
                    "mean_regret": regret.mean(axis=1),
                    "max_regret": regret.max(axis=1),
                    "settings_won": (regret <= 1e-12).sum(axis=1),
                    "settings": regret.shape[1],
                    "share_within_5pct": (regret <= ROBUST_WITHIN).mean(axis=1),
                    "default_rank": default_rank,
                }
            )
        )
    summary = pd.concat(rows, ignore_index=True)
    summary = summary.assign(_key=summary["weather_years"].apply(tuple))
    summary = summary.sort_values(
        ["n_years", "max_regret", "mean_regret", "_key"], kind="stable"
    ).drop(columns="_key")
    summary["robust_rank"] = summary.groupby("n_years").cumcount() + 1
    summary["weather_years"] = summary["weather_years"].apply(list)
    scores["weather_years"] = scores["weather_years"].apply(list)
    return summary.reset_index(drop=True), scores


# ---------------------------------------------------------------------------
# Extreme events and weeks
# ---------------------------------------------------------------------------


def runs(flags) -> int:
    """Independent events: runs of True days, with gaps of one day merged."""
    f = np.asarray(flags, dtype=bool)
    events, last = 0, -10
    for i in np.flatnonzero(f):
        if i - last > 2:
            events += 1
        last = i
    return events


def segments(index: pd.DatetimeIndex) -> pd.Series:
    """Label contiguous stretches of days; gaps over a week (2014-2015) start a new one."""
    gaps = index.to_series().diff() > pd.Timedelta(days=MAX_BRIDGED_GAP_DAYS)
    return gaps.cumsum()


def rolling(series: pd.Series, window: int, how: str = "mean") -> pd.Series:
    """Rolling statistic over consecutive days that never spans a data gap."""
    seg = segments(series.index)
    return series.groupby(seg, group_keys=False).apply(
        lambda s: getattr(s.rolling(window, min_periods=window), how)()
    )


def hydro_ratio(hydro: pd.Series) -> pd.Series:
    """30-day mean generation divided by its day-of-year mean over all years."""
    h30 = rolling(hydro, 30)
    clim = h30.groupby(h30.index.dayofyear).transform("mean")
    return h30 / clim


def event_flags(rd: RegionData, region: str) -> dict[str, pd.Series]:
    d = {k: v[region] for k, v in rd.daily.items()}
    r3 = {
        k: rolling(d[k], 3)
        for k in ("wind_cf", "solar_cf", "vre_output_frac", "netload_mean_mw")
    }

    tests = {
        "Heat (daily mean temp >= p99)": (d["temp_mean_c"], "high"),
        "Cold (daily mean temp <= p1)": (d["temp_mean_c"], "low"),
        "High demand (daily peak >= p99)": (d["demand_peak_mw"], "high"),
        "Wind lull (3-day wind CF <= p1)": (r3["wind_cf"], "low"),
        "Solar lull (3-day solar CF <= p1)": (r3["solar_cf"], "low"),
        "VRE drought (3-day wind+solar output <= p1)": (r3["vre_output_frac"], "low"),
        "High net load, peak (daily peak >= p99)": (d["netload_peak_mw"], "high"),
        "High net load, 3-day energy (>= p99)": (r3["netload_mean_mw"], "high"),
    }
    flags = {}
    for event, (series, side) in tests.items():
        # A constant series (no wind, no solar, or both shares at zero) has no
        # extremes: an inclusive percentile test would flag every day.
        if series.dropna().nunique() <= 1:
            continue
        if side == "high":
            flags[event] = series >= series.quantile(PCT)
        else:
            flags[event] = series <= series.quantile(1 - PCT)
    if d["hydro_mw"].sum() > 0:
        flags[HYDRO_EVENT] = hydro_ratio(d["hydro_mw"]) <= HYDRO_LULL_RATIO
    return {k: v.fillna(False).astype(bool) for k, v in flags.items()}


def event_counts(rd: RegionData, years) -> pd.DataFrame:
    rows = []
    for region in rd.all_regions:
        for event, flags in event_flags(rd, region).items():
            for y in years:
                f = flags[flags.index.year == y]
                rows.append((event, region, y, int(f.sum()), runs(f)))
    return pd.DataFrame(
        rows, columns=["event", "region", "year", "event_days", "independent_events"]
    )


def season(start: pd.Timestamp) -> str:
    mid = (start + pd.Timedelta(days=3)).month
    return {
        12: "winter",
        1: "winter",
        2: "winter",
        6: "summer",
        7: "summer",
        8: "summer",
        9: "summer",
    }.get(mid, "shoulder")


def top_weeks(series: pd.Series, n=10, season_name=None):
    """Top non-overlapping 7-day windows (end-dated rolling values) within one year."""
    s = series.dropna()
    starts = pd.Series(s.index, index=s.index)
    seg = segments(series.index).reindex(s.index)
    start_dates = starts.groupby(seg).shift(6)
    keep = start_dates.notna() & (start_dates.dt.year == s.index.year)
    if season_name is not None:
        keep &= start_dates.apply(lambda d: pd.notna(d) and season(d) == season_name)
    s, start_dates = s[keep], start_dates[keep]
    picks = []
    while len(picks) < n and len(s):
        end = s.idxmax()
        start = start_dates[end]
        picks.append((start, end, s[end]))
        keep = (s.index < start - pd.Timedelta(days=6)) | (
            s.index > end + pd.Timedelta(days=6)
        )
        s, start_dates = s[keep], start_dates[keep]
    return picks


def extreme_weeks(rd: RegionData, n=10) -> pd.DataFrame:
    rows = []
    for region in rd.all_regions:
        d = {k: v[region] for k, v in rd.daily.items()}
        ratio = hydro_ratio(d["hydro_mw"]) if d["hydro_mw"].sum() > 0 else None
        mean_demand = d["demand_mean_mw"].mean()
        for metric, (var, how) in WEEK_METRICS.items():
            if var == "netload_after_hydro_mw" and ratio is None:
                continue
            values = rolling(d[var], 7, how)
            for rank, (start, end, v) in enumerate(top_weeks(values, n), 1):
                w = slice(start, end)
                rows.append(
                    {
                        "region": region,
                        "metric": metric,
                        "rank": rank,
                        "start": start.date(),
                        "end": end.date(),
                        "year": start.year,
                        "season": season(start),
                        "value_mw": v,
                        "value_pct_of_mean_demand": 100 * v / mean_demand,
                        "demand_mean_mw": d["demand_mean_mw"][w].mean(),
                        "wind_cf": d["wind_cf"][w].mean(),
                        "solar_cf": d["solar_cf"][w].mean(),
                        "temp_mean_c": d["temp_mean_c"][w].mean(),
                        "hydro_pct_of_normal": (
                            100 * ratio.get(end, np.nan)
                            if ratio is not None
                            else np.nan
                        ),
                    }
                )
    return pd.DataFrame(rows)


def hydro_years(rd: RegionData, years) -> pd.DataFrame:
    rows = []
    for region in rd.all_regions:
        h = rd.daily["hydro_mw"][region]
        if h.sum() == 0:
            continue
        ratio = hydro_ratio(h)
        for y in years:
            sel = h.index.year == y
            r = ratio[sel]
            rows.append(
                {
                    "region": region,
                    "year": y,
                    "annual_twh": h[sel].sum() * 24 / 1e6,
                    "min_30day_pct_of_normal": 100 * r.min(),
                    "min_30day_end": r.idxmin().date() if r.notna().any() else None,
                }
            )
    out = pd.DataFrame(rows)
    if not out.empty:
        mean = out.groupby("region")["annual_twh"].transform("mean")
        out.insert(3, "annual_pct_of_mean", 100 * out["annual_twh"] / mean)
    return out


def temperature_context(data: WeatherData, rd: RegionData, region_map, power_years):
    """Heat and cold days per year, 1998-2024, on thresholds pooled over that record."""
    if data.state_temperature is None:
        return pd.DataFrame()
    st = data.state_temperature.copy()
    st["date"] = pd.to_datetime(st["date"])
    wide = st.pivot_table(
        index="date", columns=["state", "utc_offset"], values="temp_mean_c"
    )
    zones = data.zones
    members = dict(region_map)
    if len(region_map) > 1:
        members[SYSTEM] = [z for zs in region_map.values() for z in zs]
    rows = []
    for region, zs in members.items():
        zone_temp = pd.DataFrame(
            {z: wide[(zones.loc[z, "st"], int(zones.loc[z, "utc_offset"]))] for z in zs}
        )
        t = _weighted_mean(zone_temp, zones.loc[zs, "mean_demand_mw"]).dropna()
        hot, cold = t.quantile(PCT), t.quantile(1 - PCT)
        for y, s in t.groupby(t.index.year):
            rows.append(
                {
                    "region": region,
                    "year": y,
                    "in_profiles": y in power_years,
                    "heat_days": int((s >= hot).sum()),
                    "cold_days": int((s <= cold).sum()),
                    "heat_events": runs(s >= hot),
                    "cold_events": runs(s <= cold),
                    "max_3day_temp_c": s.rolling(3).mean().max(),
                    "min_3day_temp_c": s.rolling(3).mean().min(),
                }
            )
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Putting it together
# ---------------------------------------------------------------------------


@dataclass
class Selection:
    region_map: dict[str, list[str]]
    region_data: RegionData
    years: list[int]
    candidates: list[int]
    typicality: pd.DataFrame
    ranking: pd.DataFrame
    subsets: pd.DataFrame
    events: pd.DataFrame
    weeks: pd.DataFrame
    hydro: pd.DataFrame
    temperature: pd.DataFrame
    settings: dict
    required: list[int] = field(default_factory=list)
    near_ties: dict[int, int] = field(default_factory=dict)
    robustness: pd.DataFrame = field(default_factory=pd.DataFrame)
    robustness_scores: pd.DataFrame = field(default_factory=pd.DataFrame)
    messages: list[str] = field(default_factory=list)
    undercounts: pd.DataFrame = field(
        default_factory=lambda: pd.DataFrame(columns=UNDERCOUNT_COLUMNS)
    )


def event_coverage(events: pd.DataFrame, rd: RegionData, sets) -> pd.DataFrame:
    """Share of each event type's historical days that falls in each set's years.

    For each model region and event type, the share is the set's event days over all
    event days. Regions are weighted by mean demand among those with that event type;
    ``event_coverage`` is the equal-weight mean over event types, so frequent types
    such as month-long hydro lulls don't dominate. Columns ``coverage_<type>`` give
    each type's share.
    """
    model = events[events["region"].isin(rd.regions) & (events["event_days"] > 0)]
    keys = [k for k in EVENT_KEYS if k in set(model["event"])]
    if not keys:
        return pd.DataFrame({"event_coverage": np.nan}, index=pd.RangeIndex(len(sets)))
    cube = model.pivot_table(
        index=["event", "region"], columns="year", values="event_days", aggfunc="sum"
    ).fillna(0.0)
    totals = cube.sum(axis=1)
    weights = rd.weights.reindex(cube.index.get_level_values("region")).to_numpy()
    shares = cube.div(totals, axis=0)
    out = {}
    for event in keys:
        mask = (cube.index.get_level_values("event") == event) & (totals > 0).to_numpy()
        sub = shares[mask]
        w = weights[mask] / weights[mask].sum()
        out[f"coverage_{EVENT_KEYS[event]}"] = [
            float(w @ sub.reindex(columns=list(ys), fill_value=0.0).sum(axis=1))
            for ys in sets
        ]
    frame = pd.DataFrame(out)
    frame.insert(0, "event_coverage", frame.mean(axis=1))
    return frame


def flag_subset_extremes(subsets, weeks, events, rd: RegionData):
    """Which of the worst weeks each set contains, and its event coverage."""
    focus = SYSTEM if SYSTEM in rd.all_regions else rd.regions[0]
    worst = weeks[weeks["rank"] == 1]
    sys_worst = worst[worst["region"] == focus].set_index("metric")["year"]
    region_worst = worst[
        (worst["region"].isin(rd.regions)) & (worst["metric"] == "7-day mean net load")
    ]
    out = subsets.reset_index(drop=True).copy()
    for metric in WEEK_METRICS:
        col = "has_worst_" + metric.replace("7-day ", "").replace(" ", "_")
        if metric in sys_worst:
            out[col] = out["weather_years"].apply(
                lambda ys, y=sys_worst[metric]: y in ys
            )
    out["regions_with_worst_week"] = out["weather_years"].apply(
        lambda ys: f"{region_worst['year'].isin(ys).sum()}/{len(region_worst)}"
    )
    coverage = event_coverage(events, rd, list(out["weather_years"]))
    return pd.concat([out, coverage], axis=1)


def select_weather_years(
    data: WeatherData,
    region_map: dict[str, list[str]],
    years=None,
    sizes=(1, 2, 3),
    wind_share=DEFAULT_WIND_SHARE,
    solar_share=DEFAULT_SOLAR_SHARE,
    recent_weight=1.0,
    spread_weight=0.5,
    top=5,
    required=None,
    check_robustness=False,
) -> Selection:
    """Rank years and sets of years for the model regions.

    ``years`` limits the candidates; every year still counts in the climatology.
    ``required`` years must be in every set; sizes smaller than the number of
    required years are skipped. ``check_robustness`` also scores every eligible set
    under each combination of :data:`ROBUST_SPREAD_WEIGHTS` and
    :data:`ROBUST_RECENT_WEIGHTS` (see :func:`robustness`).
    """
    rd = aggregate_regions(data, region_map, wind_share, solar_share)
    all_years = sorted(set(rd.daily["demand_mean_mw"].index.year))
    candidates = sorted(years) if years else all_years
    bad = sorted(set(candidates) - set(all_years))
    if bad:
        raise ValueError(f"Years {bad} are not in the data ({all_years})")
    if max(sizes) > 4:
        raise ValueError("Subset sizes above 4 are not supported")
    required = sorted(set(int(y) for y in (required or ())))
    outside = sorted(set(required) - set(candidates))
    if outside:
        raise ValueError(
            f"Must-include years {_fmt_years(outside)} are not among the candidate years"
        )
    messages = []
    feasible = tuple(n for n in sizes if n >= len(required))
    if len(feasible) < len(sizes):
        skipped = [n for n in sizes if n < len(required)]
        messages.append(
            f"Sets of {_fmt_years(skipped)} year(s) are skipped: they can't hold all "
            f"{len(required)} must-include years."
        )
    if not feasible:
        raise ValueError(
            f"{len(required)} must-include years don't fit in sets of at most "
            f"{max(sizes)} years"
        )
    blocks_cache = {recent_weight: anomaly_blocks(rd, all_years, recent_weight)}
    scores = typicality(rd, all_years, blocks=blocks_cache[recent_weight])
    ranking = rank_years(scores, rd)
    ranking = ranking[ranking["year"].isin(candidates)].reset_index(drop=True)
    ranking["rank"] = np.arange(1, len(ranking) + 1)
    events = event_counts(rd, all_years)
    weeks = extreme_weeks(rd)
    scored = score_sets(
        rd,
        all_years,
        candidates,
        feasible,
        spread_weight,
        recent_weight,
        blocks=blocks_cache[recent_weight],
    )
    subsets = best_subsets(
        rd, all_years, candidates, feasible, top, required=required, scored=scored
    )
    subsets = flag_subset_extremes(subsets, weeks, events, rd)
    robust = robust_scores = pd.DataFrame()
    if check_robustness:
        robust, robust_scores = robustness(
            rd,
            all_years,
            candidates,
            feasible,
            required,
            default=(spread_weight, recent_weight),
            blocks_cache=blocks_cache,
        )
        keep = (robust["robust_rank"] <= top) | (robust["default_rank"] == 1)
        robust = flag_subset_extremes(
            robust[keep].reset_index(drop=True), weeks, events, rd
        )
    undercounts = demand_undercounts(
        region_states(region_map, data.zones["st"]), candidates
    )
    return Selection(
        region_map=region_map,
        region_data=rd,
        years=all_years,
        candidates=candidates,
        typicality=scores,
        ranking=ranking,
        subsets=subsets,
        events=events,
        weeks=weeks,
        hydro=hydro_years(rd, all_years),
        temperature=temperature_context(data, rd, region_map, all_years),
        settings={
            "zone_set": data.zone_set,
            "wind_share": wind_share,
            "solar_share": solar_share,
            "recent_weight": recent_weight,
            "spread_weight": spread_weight,
            "sizes": list(feasible),
        },
        required=required,
        near_ties=near_ties(scored, required),
        robustness=robust,
        robustness_scores=robust_scores,
        messages=messages,
        undercounts=undercounts,
    )


def parse_weather_years(text: str, available) -> list[int]:
    """Parse "2018" or "2011, 2021" (or a pasted ``weather_year:`` line) into years."""
    text = str(text or "").strip()
    if text.startswith("weather_year"):
        text = text.split(":", 1)[-1]
    tokens = [
        t for t in text.replace("[", " ").replace("]", " ").replace(",", " ").split()
    ]
    years = []
    for token in tokens:
        if not token.isdigit():
            raise ValueError(f"'{token}' is not a year")
        years.append(int(token))
    bad = sorted(set(years) - set(int(y) for y in available))
    if bad:
        raise ValueError(
            f"{', '.join(map(str, bad))} not available; choose from "
            f"{', '.join(map(str, sorted(available)))}"
        )
    return sorted(set(years))


def selection_csvs(sel: Selection) -> dict[str, str]:
    """The CSV outputs, by file name."""
    fmt = dict(index=False, float_format="%.4f")
    subsets = sel.subsets.assign(
        weather_years=sel.subsets["weather_years"].apply(
            lambda ys: " ".join(map(str, ys))
        )
    )
    files = {
        "year_typicality.csv": sel.typicality.to_csv(**fmt),
        "year_ranking.csv": sel.ranking.to_csv(**fmt),
        "year_subsets.csv": subsets.to_csv(**fmt),
        "demand_by_year.csv": demand_by_year(sel.region_data).to_csv(**fmt),
        "event_counts.csv": sel.events.to_csv(index=False),
        "extreme_weeks.csv": sel.weeks.to_csv(**fmt),
        "hydro_years.csv": sel.hydro.to_csv(**fmt),
    }
    if not sel.temperature.empty:
        files["temperature_context.csv"] = sel.temperature.to_csv(**fmt)
    if not sel.robustness.empty:
        files["robustness.csv"] = _years_as_text(sel.robustness).to_csv(**fmt)
        files["robustness_scores.csv"] = _years_as_text(sel.robustness_scores).to_csv(
            **fmt
        )
    if not sel.undercounts.empty:
        files["demand_undercounts.csv"] = sel.undercounts.assign(
            states=sel.undercounts["states"].apply(" ".join),
            regions=sel.undercounts["regions"].apply(" ".join),
        ).to_csv(index=False)
    return files


def demand_by_year(rd: RegionData) -> pd.DataFrame:
    """Total and peak demand per region and weather year, against the full record.

    Values come from hourly demand by UTC weather year, or from the daily data when
    hourly demand is not available. ``demand_twh`` is mean demand over 8,760 hours. ``demand_vs_mean`` is relative to the equal-weight mean of all
    years, and ``peak_vs_max`` to the highest peak in any year (so never above 0).
    """
    if rd.yearly_demand is not None:
        mean, peak = rd.yearly_demand
    else:
        mean, peak = rd.daily["demand_mean_mw"], rd.daily["demand_peak_mw"]
        mean = mean.groupby(mean.index.year).mean()
        peak = peak.groupby(peak.index.year).max()
    energy, peak = mean * 8760 / 1e6, peak / 1e3
    frames = {
        "demand_twh": energy,
        "peak_gw": peak,
        "demand_vs_mean": energy / energy.mean() - 1,
        "peak_vs_max": peak / peak.max() - 1,
    }
    out = pd.DataFrame(
        {
            k: f.rename_axis(index="year", columns="region").T.stack()
            for k, f in frames.items()
        }
    )
    return out.reset_index()


def demand_for_years(demand: pd.DataFrame, years) -> pd.DataFrame:
    """Each region's average total demand and highest peak over ``years``.

    Takes :func:`demand_by_year` output and returns the same columns, by region.
    """
    chosen = demand[demand["year"].isin(list(years))]
    return chosen.groupby("region", sort=False).agg(
        demand_twh=("demand_twh", "mean"),
        peak_gw=("peak_gw", "max"),
        demand_vs_mean=("demand_vs_mean", "mean"),
        peak_vs_max=("peak_vs_max", "max"),
    )


def _years_as_text(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.assign(
        weather_years=frame["weather_years"].apply(lambda ys: " ".join(map(str, ys)))
    )


def set_label(n: int, required=()) -> str:
    """Card and report label for the best set of ``n`` years."""
    label = "Most typical year" if n == 1 and not required else f"Best {n}-year set"
    if n == 1 and required:
        label = "Must-include year"
    elif required:
        label += f" with {_fmt_years(required)}"
    return label


def set_details(row, n_all_years: int, near: int | None = None) -> list[str]:
    """Short phrases on a recommended set's coverage, cost and near-ties."""
    n = int(row["n_years"])
    out = []
    if pd.notna(row.get("event_coverage")):
        out.append(
            f"covers {row['event_coverage']:.0%} of each event type's days on average "
            f"(chance: {n / n_all_years:.0%})"
        )
    if pd.notna(row.get("vs_unconstrained")):
        out.append(
            f"{row['vs_unconstrained']:+.1%} score vs. the best without must-include years"
        )
    if near:
        out.append(
            f"{near} other set{'s' if near != 1 else ''} score within "
            f"{NEAR_TIE:.0%}"
        )
    return out


def robust_picks(sel: Selection) -> pd.DataFrame:
    """For each size, the set with the smallest worst-case regret, if it differs from
    the best set under the chosen settings."""
    if sel.robustness.empty:
        return pd.DataFrame(
            columns=["n_years", "weather_years", "max_regret", "mean_regret"]
        )
    top = sel.robustness[sel.robustness["robust_rank"] == 1]
    best = sel.subsets[sel.subsets["rank"] == 1].set_index("n_years")["weather_years"]
    keep = [
        i
        for i, r in top.iterrows()
        if r["n_years"] in best.index
        and list(r["weather_years"]) != list(best[r["n_years"]])
    ]
    return top.loc[keep]


def robustness_note() -> str:
    return (
        f"Each set was also scored under {len(ROBUST_SPREAD_WEIGHTS) * len(ROBUST_RECENT_WEIGHTS)} "
        f"settings: spread weight {', '.join(f'{w:g}' for w in ROBUST_SPREAD_WEIGHTS)} times "
        f"recent-year weight {', '.join(f'{w:g}x' for w in ROBUST_RECENT_WEIGHTS)} "
        "(single years: the recent-year weights only). Regret is how much worse a set "
        "scores than the best set of its size under a setting. The most robust set has "
        "the smallest worst-case regret."
    )


def weather_year_setting(years) -> str:
    years = sorted(int(y) for y in years)
    return f"weather_year: {years[0]}" if len(years) == 1 else f"weather_year: {years}"


def _week_row(rd: RegionData, region, metric, start, end, value, reason):
    d = {k: v[region] for k, v in rd.daily.items()}
    w = slice(start, end)
    return {
        "region": region,
        "metric": metric,
        "start": start.date(),
        "end": end.date(),
        "year": start.year,
        "season": season(start),
        "value_mw": value,
        "value_pct_of_mean_demand": 100 * value / d["demand_mean_mw"].mean(),
        "wind_cf": d["wind_cf"][w].mean(),
        "solar_cf": d["solar_cf"][w].mean(),
        "temp_mean_c": d["temp_mean_c"][w].mean(),
        "reason": reason,
    }


def suggested_weeks(sel: Selection) -> pd.DataFrame:
    """Extreme weeks to consider adding.

    The system's worst week by maximum hourly net load, its worst summer and winter
    weeks by mean net load and its worst week after hydro (each skipped if it
    overlaps one already listed), then each region's worst week
    by mean net load where it does not overlap one already listed.
    """
    rd = sel.region_data
    focus = SYSTEM if SYSTEM in rd.all_regions else rd.regions[0]
    picks = []

    def overlaps(start, end):
        return any(
            pd.Timestamp(p["start"]) <= end and start <= pd.Timestamp(p["end"])
            for p in picks
        )

    def add(region, metric, season_name, reason):
        var, how = WEEK_METRICS[metric]
        weeks = top_weeks(rolling(rd.daily[var][region], 7, how), 1, season_name)
        if weeks and not overlaps(weeks[0][0], weeks[0][1]):
            picks.append(_week_row(rd, region, metric, *weeks[0], reason))

    add(
        focus,
        "7-day max hourly net load",
        None,
        "system worst week (max hourly net load)",
    )
    add(
        focus,
        "7-day mean net load",
        "summer",
        "system worst summer week (mean net load)",
    )
    add(
        focus,
        "7-day mean net load",
        "winter",
        "system worst winter week (mean net load)",
    )
    if rd.daily["hydro_mw"][focus].sum() > 0:
        add(
            focus,
            "7-day mean net load after hydro",
            None,
            "system worst week after hydro",
        )
    if focus == SYSTEM:
        for region in rd.regions:
            add(region, "7-day mean net load", None, f"worst week in {region}")
    return pd.DataFrame(picks)


def _fmt_years(ys):
    return ", ".join(str(y) for y in ys)


CAVEATS = [
    "Demand is one scenario: ReEDS EER2025 IRA-Low for 2050, on 2007–2013 and 2016–2023 weather.",
    "Wind and solar profiles come only from existing plants (PowerGenome-data existing "
    "resource groups), weighted by existing capacity. A region with no existing wind or "
    "solar has no profile for it. New-build sites may behave differently.",
    "Net load uses a stylized mix sized per ReEDS transmission group; transmission and "
    "storage are not modeled.",
    "Temperature is state-level, so zones in the same state share one series; scores "
    "without temperature are reported too.",
    "Hydro is monthly generation shaped to hourly: good for seasonal and drought analysis, "
    "not for weekly swings.",
    "2014, 2015 and 2024 are not in the demand, wind and solar profiles.",
    "Days are in each zone's local standard time.",
    "Demand follows metered load, so load shedding, storm outages and COVID-19 "
    "lockdowns leave dips that weather alone would not cause (see Known demand "
    "undercounts).",
]


def context_notes(sel: Selection) -> tuple[str | None, str | None]:
    """Sentences on the system's hydro years and the 1998-2024 temperature record."""
    rd = sel.region_data
    focus = SYSTEM if SYSTEM in rd.all_regions else rd.regions[0]
    hydro_note = temp_note = None
    h = sel.hydro[sel.hydro["region"] == focus] if not sel.hydro.empty else sel.hydro
    if not h.empty:
        hydro_note = (
            f"Hydro energy as % of average ({focus}): "
            + ", ".join(f"{r.year} {r.annual_pct_of_mean:.0f}%" for r in h.itertuples())
            + "."
        )
    t = sel.temperature
    if not t.empty:
        t = t[t["region"] == focus]
        early = t[(t["year"] >= 2007) & (t["year"] <= 2015)]["heat_days"].mean()
        late = t[(t["year"] >= 2016) & (t["year"] <= 2024)]["heat_days"].mean()
        prof = t[t["in_profiles"]]["heat_days"].mean()
        allyrs = t["heat_days"].mean()
        temp_note = (
            f"On 1998–2024 state temperatures ({focus}), the profile years average "
            f"{prof:.1f} heat days a year (≥ p99 of 1998–2024) against {allyrs:.1f} over the "
            f"whole record; 2016–2024 averages {late:.1f} and 2007–2015 {early:.1f}. "
            + (
                "Recent years are hotter, so an equal weighting of years under-represents "
                "recent heat; consider a recent-year weight above 1."
                if late > 1.5 * max(early, 0.1)
                else "Heat frequency is similar in the two halves of the record."
            )
        )
    return hydro_note, temp_note


def summary_markdown(sel: Selection) -> str:
    rd = sel.region_data
    s = sel.settings
    lines = [
        "# Weather-year selection",
        "",
        f"Zone set **{s['zone_set']}**, {len(sel.region_map)} model region(s), "
        f"{sum(len(z) for z in sel.region_map.values())} zones. Weather years in the data: "
        f"{_fmt_years(sel.years)}. Stylized mix for net load: {s['wind_share']:.0%} wind, "
        f"{s['solar_share']:.0%} solar (energy share of demand)."
        + (
            f" Recent years weighted up to {s['recent_weight']}x."
            if s["recent_weight"] != 1
            else ""
        )
        + (
            f" Only {_fmt_years(sel.candidates)} were ranked and combined into sets;"
            " every year counts in the climatology, event counts and extreme weeks."
            if list(sel.candidates) != list(sel.years)
            else ""
        )
        + (
            f" Sets of years scored with spread weight {s['spread_weight']:g}."
            if s.get("spread_weight", 0.5) != 0.5
            else ""
        )
        + (f" Every set includes {_fmt_years(sel.required)}." if sel.required else ""),
        "",
    ]
    vre_note = vre_coverage_note(rd)
    if vre_note:
        lines += [f"> **Note:** {vre_note}", ""]
    lines += [f"> {m}" for m in sel.messages]
    if sel.messages:
        lines.append("")
    n_regions = len(sel.region_map)
    for row in sel.undercounts.to_dict("records"):
        if row["affects_peak"]:
            lines += [f"> **Warning:** {undercount_message(row, n_regions)}", ""]
    lines += ["## Recommendation", ""]
    best = {}
    for n, g in sel.subsets.groupby("n_years"):
        best[n] = g.sort_values("rank").iloc[0]
    for n, row in best.items():
        label = set_label(n, sel.required)
        flags = []
        for col, text in (
            ("has_worst_mean_net_load", "worst energy week"),
            ("has_worst_max_hourly_net_load", "worst peak week"),
            ("has_worst_mean_net_load_after_hydro", "worst week after hydro"),
        ):
            if col in row and row[col]:
                flags.append(text)
        details = [
            f"score {row['score']:.3f}",
            f"contains {', '.join(flags) or 'none of the system worst weeks'}",
        ] + set_details(row, len(sel.years), sel.near_ties.get(n))
        undercounts = undercount_notes(sel.undercounts, row["weather_years"])
        if undercounts:
            details.append("known demand undercounts: " + "; ".join(undercounts))
        lines.append(
            f"* **{label}: {_fmt_years(row['weather_years'])}** ({'; '.join(details)})"
        )
    robust = robust_picks(sel)
    for r in robust.itertuples():
        undercounts = undercount_notes(sel.undercounts, r.weather_years)
        lines.append(
            f"* **Most robust {r.n_years}-year set: {_fmt_years(r.weather_years)}** "
            f"(at most {r.max_regret:.1%} worse than the best across settings, "
            f"{r.mean_regret:.1%} on average; rank {r.default_rank} under the chosen settings"
            + (
                "; known demand undercounts: " + "; ".join(undercounts)
                if undercounts
                else ""
            )
            + ")"
        )
    lines += ["", "Paste one of these into `data.yml`:", "", "```yaml"]
    for n, row in best.items():
        lines.append(f"# {'single year' if n == 1 else f'{n} years'}")
        lines.append(weather_year_setting(row["weather_years"]))
    for r in robust.itertuples():
        lines.append(f"# most robust {r.n_years} years")
        lines.append(weather_year_setting(r.weather_years))
    lines += ["```", "", "## Single-year ranking", ""]
    rank = sel.ranking.head(len(sel.ranking))
    lines.append(
        "| Rank | Year | Score | Score without temperature | Worst region (score) |"
    )
    lines.append("|---:|---:|---:|---:|---|")
    for r in rank.itertuples():
        lines.append(
            f"| {r.rank} | {r.year} | {r.score:.2f} | {r.score_no_temp:.2f} | "
            f"{r.worst_region} ({r.worst_region_score:.2f}) |"
        )
    lines += [
        "",
        "Scores are demand-weighted means over model regions of each region's mean "
        "standardized deviation from the all-year climatology (monthly means and deciles "
        "of daily demand, wind and solar CF, hydro, net load and temperature). Lower is "
        "more typical.",
        "",
        "## Best sets of years",
        "",
    ]
    has_cost = "vs_unconstrained" in sel.subsets
    lines.append(
        "| Years | Set rank | Score | Mean error | Spread error | Regions whose worst "
        "week is included | Event coverage |"
        + (" vs. best without |" if has_cost else "")
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|" + ("---:|" if has_cost else ""))

    def num(v, spec):
        return "–" if pd.isna(v) else format(v, spec)

    for r in sel.subsets.to_dict("records"):
        lines.append(
            f"| {_fmt_years(r['weather_years'])} | {r['rank']} | {r['score']:.3f} | "
            f"{num(r['mean_error'], '.3f')} | {num(r['spread_error'], '.3f')} | "
            f"{r['regions_with_worst_week']} | {num(r.get('event_coverage'), '.0%')} |"
            + (f" {num(r['vs_unconstrained'], '+.1%')} |" if has_cost else "")
        )
    lines += [
        "",
        "A single year's score is its single-year ranking score. Event coverage is the "
        "share of each event type's historical days that falls in the set's years, "
        "weighted by demand across model regions and averaged over event types.",
    ]
    if not sel.robustness.empty:
        lines += ["", "## Robustness across settings", "", robustness_note(), ""]
        lines.append(
            "| Years | Robust rank | Worst-case regret | Mean regret | Settings won | "
            "Within 5% | Rank under chosen settings |"
        )
        lines.append("|---|---:|---:|---:|---:|---:|---:|")
        for r in sel.robustness.itertuples():
            lines.append(
                f"| {_fmt_years(r.weather_years)} | {r.robust_rank} | {r.max_regret:.1%} | "
                f"{r.mean_regret:.1%} | {r.settings_won}/{r.settings} | "
                f"{r.share_within_5pct:.0%} | {r.default_rank} |"
            )
        lines += [
            "",
            "`robustness_scores.csv` has every eligible set's score under each setting.",
        ]
    weeks = suggested_weeks(sel)
    lines += ["", "## Extreme weeks to consider adding", ""]
    if weeks.empty:
        lines.append("No extreme weeks found.")
    else:
        lines.append(
            "| Week | Region | Why | Value (% of mean demand) | Wind CF | Solar CF | Temp (°C) |"
        )
        lines.append("|---|---|---|---:|---:|---:|---:|")
        for r in weeks.itertuples():
            lines.append(
                f"| {r.start} to {r.end} | {r.region} | {r.reason} | "
                f"{r.value_pct_of_mean_demand:.0f}% | {r.wind_cf:.3f} | {r.solar_cf:.3f} | "
                f"{r.temp_mean_c:.1f} |"
            )
        lines += [
            "",
            "Each listed week lies in a weather year that can be added with `weather_year`, "
            "or used as an extreme period in time clustering. See `extreme_weeks.csv` for "
            "the top 10 weeks per region and measure.",
        ]
    focus = SYSTEM if SYSTEM in rd.all_regions else rd.regions[0]
    ev = sel.events[sel.events["region"] == focus]
    if not ev.empty:
        table = ev.pivot_table(
            index="event", columns="year", values="event_days", aggfunc="sum"
        )
        lines += ["", f"## Event days per year ({focus})", ""]
        lines.append("| Event | " + " | ".join(str(c) for c in table.columns) + " |")
        lines.append("|---|" + "---:|" * len(table.columns))
        for event, row in table.iterrows():
            lines.append(f"| {event} | " + " | ".join(str(int(v)) for v in row) + " |")
    if not sel.undercounts.empty:
        lines += [
            "",
            "## Known demand undercounts",
            "",
            UNDERCOUNT_CAUSE
            + " These windows touch your model regions in the candidate years. Load "
            "shedding at peak (marked Yes) can understate peak demand and resource "
            "adequacy needs; the others mostly lower energy.",
            "",
            "| Year | Event | Dates | States | Model regions | Severity | Peak |",
            "|---:|---|---|---|---|---|---|",
        ]
        for row in sel.undercounts.sort_values(["weather_year", "start"]).to_dict(
            "records"
        ):
            states = "all" if ALL_STATES in row["states"] else ", ".join(row["states"])
            regions = (
                f"all {n_regions}"
                if len(row["regions"]) == n_regions and n_regions > 3
                else ", ".join(row["regions"])
            )
            lines.append(
                f"| {row['weather_year']} | {row['event']} | "
                f"{undercount_dates(row['start'], row['end'])} | {states} | {regions} | "
                f"{row['severity']} | {'Yes' if row['affects_peak'] else 'No'} |"
            )
    hydro_note, temp_note = context_notes(sel)
    if hydro_note:
        lines += ["", hydro_note]
    if temp_note:
        lines += ["", "## Long-term temperature context", "", temp_note]
    lines += ["", "## Caveats", ""]
    caveats = CAVEATS
    lines += [f"* {c}" for c in caveats + rd.notes]
    return "\n".join(lines) + "\n"
