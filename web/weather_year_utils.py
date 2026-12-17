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
* Subsets: a set of years is scored on how well its pooled features match the
  all-year climatology, both the mean and the spread across years.
* Events: event-day thresholds are pooled across all years for each region; event
  days separated by at most one day count as one independent event.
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


def typicality(rd: RegionData, years, recent_weight=1.0) -> pd.DataFrame:
    """Per region and year: score for each variable, ``all`` and ``no_temp``."""
    blocks = anomaly_blocks(rd, years, recent_weight)
    rows = []
    for region in rd.all_regions:
        per_var = {
            var: np.sqrt((blocks[region, var] ** 2).mean(axis=1))
            for var in VARIABLES
            if (region, var) in blocks
        }
        frame = pd.DataFrame(per_var).reindex(columns=list(VARIABLES))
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
    ranked = ranked.sort_values("score").reset_index(drop=True)
    ranked.insert(0, "rank", np.arange(1, len(ranked) + 1))
    return ranked


def anomaly_matrix(rd: RegionData, years, recent_weight=1.0):
    """Years x features matrix whose squared row sum is the weighted mean square.

    Each model region counts in proportion to its mean demand, each of its variables
    equally, and each variable's features equally.
    """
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


def best_subsets(
    rd: RegionData,
    years,
    candidates=None,
    sizes=(1, 2, 3),
    top=5,
    spread_weight=0.5,
    recent_weight=1.0,
) -> pd.DataFrame:
    """Score every combination of candidate years against the all-year climatology.

    ``mean_error`` is the RMS difference between the subset's mean features and the
    climatology; ``spread_error`` compares the subset's spread across years with the
    full record's. ``score`` = sqrt((1 - w) * mean_error**2 + w * spread_error**2).
    """
    years = sorted(years)
    candidates = sorted(candidates or years)
    A = anomaly_matrix(rd, years, recent_weight)
    yw = year_weights(years, recent_weight).to_numpy()
    center = yw @ A
    hist_spread = np.sqrt(yw @ (A - center) ** 2)
    pos = {y: i for i, y in enumerate(years)}
    cand_idx = np.array([pos[y] for y in candidates])
    rows = []
    for n in sizes:
        if n > len(candidates):
            continue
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
        score = np.sqrt(
            (1 - spread_weight) * mean_err**2 + spread_weight * spread_err**2
        )
        order = np.argsort(score, kind="stable")[:top]
        for rank, i in enumerate(order, 1):
            rows.append(
                {
                    "n_years": n,
                    "rank": rank,
                    "weather_years": [years[j] for j in combos[i]],
                    "score": score[i],
                    "mean_error": mean_err[i],
                    "spread_error": spread_err[i],
                }
            )
    return pd.DataFrame(rows)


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

    def high(s):
        return s >= s.quantile(PCT)

    def low(s):
        return s <= s.quantile(1 - PCT)

    flags = {
        "Heat (daily mean temp >= p99)": high(d["temp_mean_c"]),
        "Cold (daily mean temp <= p1)": low(d["temp_mean_c"]),
        "High demand (daily peak >= p99)": high(d["demand_peak_mw"]),
        "Wind lull (3-day wind CF <= p1)": low(r3["wind_cf"]),
        "Solar lull (3-day solar CF <= p1)": low(r3["solar_cf"]),
        "VRE drought (3-day wind+solar output <= p1)": low(r3["vre_output_frac"]),
        "High net load, peak (daily peak >= p99)": high(d["netload_peak_mw"]),
        "High net load, 3-day energy (>= p99)": high(r3["netload_mean_mw"]),
    }
    if d["wind_cf"].isna().all():
        flags.pop("Wind lull (3-day wind CF <= p1)")
    if d["solar_cf"].isna().all():
        flags.pop("Solar lull (3-day solar CF <= p1)")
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


def flag_subset_extremes(subsets, weeks, events, rd: RegionData):
    """Which of the worst weeks and how many event days each subset contains."""
    focus = SYSTEM if SYSTEM in rd.all_regions else rd.regions[0]
    worst = weeks[weeks["rank"] == 1]
    sys_worst = worst[worst["region"] == focus].set_index("metric")["year"]
    region_worst = worst[
        (worst["region"].isin(rd.regions)) & (worst["metric"] == "7-day mean net load")
    ]
    model_events = events[events["region"].isin(rd.regions)]
    total_days = model_events["event_days"].sum()
    out = subsets.copy()
    for metric in WEEK_METRICS:
        col = "has_worst_" + metric.replace("7-day ", "").replace(" ", "_")
        if metric in sys_worst:
            out[col] = out["weather_years"].apply(
                lambda ys, y=sys_worst[metric]: y in ys
            )
    out["regions_with_worst_week"] = out["weather_years"].apply(
        lambda ys: f"{region_worst['year'].isin(ys).sum()}/{len(region_worst)}"
    )
    out["event_day_share"] = out["weather_years"].apply(
        lambda ys: (
            model_events.loc[model_events["year"].isin(ys), "event_days"].sum()
            / total_days
            if total_days
            else np.nan
        )
    )
    return out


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
) -> Selection:
    rd = aggregate_regions(data, region_map, wind_share, solar_share)
    all_years = sorted(set(rd.daily["demand_mean_mw"].index.year))
    candidates = sorted(years) if years else all_years
    bad = sorted(set(candidates) - set(all_years))
    if bad:
        raise ValueError(f"Years {bad} are not in the data ({all_years})")
    if max(sizes) > 4:
        raise ValueError("Subset sizes above 4 are not supported")
    scores = typicality(rd, all_years, recent_weight)
    ranking = rank_years(scores, rd)
    ranking = ranking[ranking["year"].isin(candidates)].reset_index(drop=True)
    ranking["rank"] = np.arange(1, len(ranking) + 1)
    events = event_counts(rd, all_years)
    weeks = extreme_weeks(rd)
    subsets = best_subsets(
        rd, all_years, candidates, sizes, top, spread_weight, recent_weight
    )
    subsets = flag_subset_extremes(subsets, weeks, events, rd)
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
            "sizes": list(sizes),
        },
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
        "event_counts.csv": sel.events.to_csv(index=False),
        "extreme_weeks.csv": sel.weeks.to_csv(**fmt),
        "hydro_years.csv": sel.hydro.to_csv(**fmt),
    }
    if not sel.temperature.empty:
        files["temperature_context.csv"] = sel.temperature.to_csv(**fmt)
    return files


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
        ),
        "",
    ]
    vre_note = vre_coverage_note(rd)
    if vre_note:
        lines += [f"> **Note:** {vre_note}", ""]
    lines += ["## Recommendation", ""]
    best = {}
    for n, g in sel.subsets.groupby("n_years"):
        best[n] = g.sort_values("rank").iloc[0]
    for n, row in best.items():
        label = "Most typical single year" if n == 1 else f"Best {n}-year set"
        flags = []
        for col, text in (
            ("has_worst_mean_net_load", "worst energy week"),
            ("has_worst_max_hourly_net_load", "worst peak week"),
            ("has_worst_mean_net_load_after_hydro", "worst week after hydro"),
        ):
            if col in row and row[col]:
                flags.append(text)
        lines.append(
            f"* **{label}: {_fmt_years(row['weather_years'])}** "
            f"(score {row['score']:.3f}; contains {', '.join(flags) or 'none of the system worst weeks'}; "
            f"{row['event_day_share']:.0%} of event days vs {n / len(sel.years):.0%} by chance)"
        )
    lines += ["", "Paste one of these into `data.yml`:", "", "```yaml"]
    for n, row in best.items():
        lines.append(f"# {'single year' if n == 1 else f'{n} years'}")
        lines.append(weather_year_setting(row["weather_years"]))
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
        "| Years | Set rank | Score | Mean error | Spread error | Regions whose worst week is included | Event-day share |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in sel.subsets.itertuples():
        lines.append(
            f"| {_fmt_years(r.weather_years)} | {r.rank} | {r.score:.3f} | {r.mean_error:.3f} | "
            f"{r.spread_error:.3f} | {r.regions_with_worst_week} | {r.event_day_share:.0%} |"
        )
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
    hydro_note, temp_note = context_notes(sel)
    if hydro_note:
        lines += ["", hydro_note]
    if temp_note:
        lines += ["", "## Long-term temperature context", "", temp_note]
    lines += ["", "## Caveats", ""]
    caveats = CAVEATS
    lines += [f"* {c}" for c in caveats + rd.notes]
    return "\n".join(lines) + "\n"
