#!/usr/bin/env python3
"""Build daily zone-level weather-year inputs for scripts/select_weather_years.py.

For each ReEDS zone set (z90, z134) this writes, in ``data/weather_years/<zone_set>/``:

* ``zone_daily.parquet``: one row per zone and local-standard-time day, for the 15
  weather years 2007-2013 and 2016-2023, with demand (daily mean and peak), existing
  wind and solar capacity factors, daily peak net load, hydro generation and
  temperature. Stylized wind and solar output is capacity factor times the stylized
  capacity in ``zones.csv``, so it is not stored.
* ``group_daily_peaks.parquet``: coincident daily demand and net-load peaks for every
  group in the zone hierarchy (transmission group, NERC region, interconnect, ...).
  Daily peaks do not add across zones, so the selection tool uses these when a model
  region matches a group exactly.
* ``zones.csv``: zone time zone, hierarchy, existing capacity, stylized VRE sizing and
  the zone's share of its state's demand.

Values are stored as integers to keep the files small: MW to the nearest MW, and a
column named ``<name>_x<N>`` holds ``round(value * N)`` (``wind_cf_x10000``,
``temp_mean_c_x100``). ``weather_year_utils.decode_zone_daily`` turns them back into
floats. Integer columns use delta encoding.

and, shared by both zone sets, ``data/weather_years/state_temperature_daily.parquet``
with 1998-2024 daily state temperatures in each UTC offset a zone uses, and
``data/weather_years/state_hourly_demand.parquet`` with hourly (UTC) demand for each
state. Zone demand is a fixed share of its state's demand, so these give the exact
coincident demand peak of any combination of zones.

Every input is pinned by MD5 (see SOURCES) and checked before use.
"""

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import geopandas as gpd
import h5py
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

ZONE_SETS = ("z90", "z134")
POWER_YEARS = [y for y in range(2007, 2024) if y not in (2014, 2015)]
TEMP_YEARS = list(range(1998, 2025))
DEMAND_YEAR = 2050
DEMAND_SCENARIO = "EER2025_IRAlow"
WIND_SHARE, SOLAR_SHARE = 0.25, 0.30
GROUP_LEVELS = ("st", "transreg", "transgrp", "nercr", "interconnect")
SOURCES_TZ = "inputs/shapefiles/timezones.gpkg"

# path relative to its source root -> (md5, source description)
SOURCES = {
    "pg_data": {
        "data/reeds_load_transformed.parquet": (
            "1a83cec2d72b36e3ae7f1e6e9f12f3b2",
            "PowerGenome-data 2026.12.15.v1, Zenodo record 25256662. Zone-level hourly "
            "load (UTC) built from ReEDS demand_EER2025_IRAlow.h5 (Zenodo 18435264, "
            "md5 385b0f7ef9117390a10ea2ada1c0961b), allocated to zones with ReEDS county "
            "population weights.",
        ),
        "data/reeds_zone_geography.csv": (
            "2ea5d4e05cb5887680c9c36e40e187d3",
            "PowerGenome-data 2026.12.15.v1, Zenodo record 25256662. Zone county-footprint "
            "hashes, used as profile site IDs.",
        ),
        "existing_resource_groups/onshore_wind.parquet": (
            "7c9d6194ca9b5267086cf20056278305",
            "PowerGenome-data 2026.12.15.v1, Zenodo record 25256713. Existing onshore wind "
            "hourly capacity factors (UTC), one site per zone county footprint.",
        ),
        "existing_resource_groups/solar_photovoltaic.parquet": (
            "ba222f5a4fff86c57d66e6e081964bfc",
            "PowerGenome-data 2026.12.15.v1, Zenodo record 25256713. Existing utility "
            "solar hourly AC capacity factors (UTC), one site per zone county footprint.",
        ),
        "existing_resource_groups/hydro_conventional.parquet": (
            "20a6bd815ec1a735f122139527b1c770",
            "PowerGenome-data 2026.12.15.v1, Zenodo record 25256713. Conventional hydro "
            "capacity factors: monthly EIA generation shaped to hourly.",
        ),
        "existing_resource_groups/hydro_run_of_river.parquet": (
            "8fb2a186418d5c3b64f434ef1d0201c0",
            "PowerGenome-data 2026.12.15.v1, Zenodo record 25256713. Run-of-river hydro "
            "capacity factors: monthly EIA generation shaped to hourly.",
        ),
        "existing_resource_groups/existing_onshorewind_reeds_ba_metadata.csv": (
            "a9aec549630cad6a63f93202d87ea632",
            "PowerGenome-data 2026.12.15.v1, Zenodo record 25256713. Existing onshore wind "
            "capacity by zone_set and region.",
        ),
        "existing_resource_groups/existing_solar_reeds_ba_metadata.csv": (
            "461209292ae3125fae228c8eef8e4f2b",
            "PowerGenome-data 2026.12.15.v1, Zenodo record 25256713. Existing solar "
            "capacity by zone_set and region.",
        ),
        "existing_resource_groups/existing_hydro_conventional_reeds_ba_metadata.csv": (
            "546c660e6327a7be4087f9d11f492af3",
            "PowerGenome-data 2026.12.15.v1, Zenodo record 25256713. Existing conventional "
            "hydro capacity by zone_set and region.",
        ),
        "existing_resource_groups/existing_hydro_run_of_river_reeds_ba_metadata.csv": (
            "ddadd8efa086ea2e86d68c5a72a5a2e7",
            "PowerGenome-data 2026.12.15.v1, Zenodo record 25256713. Existing run-of-river "
            "hydro capacity by zone_set and region.",
        ),
    },
    "temperature": {
        "temperature_state.h5": (
            "43f69d6216f209082417b558e74bd349",
            "ReEDS temperature_state.h5, Zenodo record 19390491: hourly state mean "
            "temperature (UTC), 1998-2024.",
        ),
    },
    "reeds": {
        "inputs/shapefiles/timezones.gpkg": (
            "7fa6f26848a04d801ad0ac7577ea7a16",
            "ReEDS inputs/shapefiles/timezones.gpkg (commit 2cfcb12): US time zone "
            "polygons, used to give each zone its standard UTC offset.",
        ),
    },
}


def md5sum(path):
    digest = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(2**24), b""):
            digest.update(block)
    return digest.hexdigest()


def check_sources(roots, reeds_dir):
    """Verify pinned checksums; return manifest entries for every input."""
    remote = pd.read_csv(reeds_dir / "inputs/remote_files.csv").set_index("filename")
    entries = []
    for root_name, files in SOURCES.items():
        for rel, (expected, description) in files.items():
            path = roots[root_name] / rel
            if not path.exists():
                raise FileNotFoundError(f"Missing input {path}")
            actual = md5sum(path)
            if expected is not None and actual != expected:
                raise ValueError(
                    f"{path}: md5 {actual} does not match pinned {expected}"
                )
            name = Path(rel).name
            if name in remote.index and remote.loc[name, "md5"] != actual:
                raise ValueError(
                    f"{path}: md5 differs from ReEDS inputs/remote_files.csv"
                )
            entries.append({"file": rel, "md5": actual, "source": description})
    return entries


def zone_offsets(zones_geojson, timezones_path):
    """Standard UTC offset (hours) of the time zone covering most of each zone."""
    zones = gpd.read_file(zones_geojson).to_crs(5070)
    tz = gpd.read_file(timezones_path).to_crs(5070)
    tz["offset"] = tz["utc"].str.slice(0, 3).astype(int)
    pieces = gpd.overlay(zones[["rb", "geometry"]], tz[["offset", "geometry"]])
    pieces["area"] = pieces.area
    best = pieces.sort_values("area").groupby("rb").tail(1).set_index("rb")["offset"]
    missing = set(zones["rb"]) - set(best.index)
    if missing:
        raise ValueError(f"No time zone found for {sorted(missing)}")
    return best


def hour_index(years):
    """UTC hours for profiles stored as 8,760 hours per year from Jan 1 00:00 UTC.

    Leap years keep Feb 29 and omit Dec 31, as in the PowerGenome-data profiles.
    """
    return pd.DatetimeIndex(
        np.concatenate(
            [
                pd.date_range(f"{y}-01-01", periods=8760, freq="h", tz="UTC").values
                for y in years
            ]
        ),
        tz="UTC",
    )


def read_profiles(path, site_ids, years):
    """Hourly profiles (UTC hours x zone) for the given site_id per zone."""
    sites = sorted(set(site_ids))
    table = pq.read_table(
        path,
        filters=[("site_id", "in", sites), ("weather_year", "in", years)],
    ).to_pandas()
    counts = table.groupby(["site_id", "weather_year"]).size()
    if not counts.eq(8760).all():
        raise ValueError(f"{path.name}: profiles without 8,760 hours per year")
    wide = table.pivot_table(
        index=["weather_year", "time_index"], columns="site_id", values="value"
    ).sort_index()
    found = sorted(wide.index.get_level_values("weather_year").unique())
    wide.index = hour_index(found)
    missing = sorted(set(site_ids) - set(wide.columns))
    if missing:
        raise ValueError(f"{path.name}: no profile for sites {missing[:5]}")
    return pd.DataFrame(
        {zone: wide[s].to_numpy() for zone, s in site_ids.items()}, index=wide.index
    )


def zone_capacity(meta_path, zone_set, zones):
    meta = pd.read_csv(meta_path)
    meta = meta[meta["zone_set"] == zone_set]
    if meta["region"].duplicated().any():
        raise ValueError(f"{meta_path.name}: duplicate regions in {zone_set}")
    if not set(meta["region"]) <= set(zones):
        raise ValueError(f"{meta_path.name}: unknown {zone_set} regions")
    return meta.set_index("region")["capacity_mw"].reindex(zones).fillna(0.0)


def read_load(path, zone_set, zones):
    table = pq.read_table(
        path,
        columns=["region", "weather_year", "datetime_utc", "load_mw"],
        filters=[
            ("zone_set", "=", zone_set),
            ("scenario", "=", DEMAND_SCENARIO),
            ("year", "=", DEMAND_YEAR),
        ],
    ).to_pandas()
    if set(table["region"]) != set(zones):
        raise ValueError(f"{zone_set}: load regions do not match the hierarchy")
    if sorted(table["weather_year"].unique()) != POWER_YEARS:
        raise ValueError(f"{zone_set}: load weather years are not {POWER_YEARS}")
    load = table.pivot(index="datetime_utc", columns="region", values="load_mw")
    load.index = pd.DatetimeIndex(load.index).tz_convert("UTC")
    return load[zones].astype(float)


def read_state_temperature(path, years):
    with h5py.File(path) as f:
        cols = list(f["columns"].asstr()[:])
        frames = [
            pd.DataFrame(
                f[str(y)][:].astype(float),
                columns=cols,
                index=pd.DatetimeIndex(f[f"index_{y}"].asstr()[:]).tz_localize("UTC"),
            )
            for y in years
        ]
    return pd.concat(frames)


# Scale for each value column before rounding to an integer; MW columns are whole MW.
INTEGER_SCALES = {"_cf": 10000, "_c": 100}


def encode_integers(frame, columns):
    """Round value columns to integers, renaming scaled ones to ``<name>_x<N>``."""
    out = frame.copy()
    for col in columns:
        scale = next(
            (n for suffix, n in INTEGER_SCALES.items() if col.endswith(suffix)), 1
        )
        values = np.rint(out.pop(col).astype("float64") * scale)
        if values.abs().max() >= 2**31:
            raise ValueError(f"{col} does not fit in int32")
        small = values.abs().max() < 2**15
        dtype = (
            ("Int16" if small else "Int32")
            if values.isna().any()
            else ("int16" if small else "int32")
        )
        out[col if scale == 1 else f"{col}_x{scale}"] = values.astype(dtype)
    return out


def write_parquet(frame, path):
    """zstd level 19, delta encoding for integer columns, dictionaries for the rest.

    Dates stay dictionary-encoded: fastparquet, the web app's reader in Pyodide,
    misreads delta-encoded timestamps.
    """
    table = pa.Table.from_pandas(frame, preserve_index=False)
    ints = [f.name for f in table.schema if pa.types.is_integer(f.type)]
    pq.write_table(
        table,
        path,
        compression="zstd",
        compression_level=19,
        use_dictionary=[c for c in table.column_names if c not in ints],
        column_encoding={c: "DELTA_BINARY_PACKED" for c in ints},
    )


def local_days(index_utc, offset):
    """Local-standard-time date for each UTC hour."""
    return (index_utc + pd.Timedelta(hours=int(offset))).tz_localize(None).floor("D")


def daily_by_offset(frame, offsets, how):
    """Aggregate hourly zone columns to full local days, each zone in its own offset."""
    parts = []
    for offset, cols in offsets[frame.columns].groupby(offsets[frame.columns]):
        sub = frame[cols.index]
        day = local_days(sub.index, offset)
        grouped = sub.groupby(day)
        full = grouped.size() == 24
        parts.append(getattr(grouped, how)()[full])
    return pd.concat(parts, axis=1)[frame.columns]


def stylized_vre(load, wind, solar, wind_mw, solar_mw, groups):
    """Size wind and solar per transmission group to supply fixed energy shares.

    Capacity is placed in the group's zones in proportion to existing capacity, as the
    reference analysis placed it by supply-curve capacity.
    """
    gen = {"wind": pd.DataFrame(0.0, index=load.index, columns=load.columns)}
    gen["solar"] = gen["wind"].copy()
    caps = pd.DataFrame(0.0, index=load.columns, columns=["wind", "solar"])
    for g in sorted(groups.unique()):
        zs = list(groups.index[groups == g])
        group_load = load[zs].sum(axis=1).mean()
        for tech, cf, mw, share in (
            ("wind", wind, wind_mw, WIND_SHARE),
            ("solar", solar, solar_mw, SOLAR_SHARE),
        ):
            m = mw[zs]
            if m.sum() == 0:
                continue
            frac = m / m.sum()
            zcf = cf.reindex(columns=zs).fillna(0.0)
            cap = share * group_load / (zcf @ frac).mean()
            caps.loc[zs, tech] = cap * frac
            gen[tech][zs] = zcf.mul(cap * frac, axis=1)
    return gen["wind"], gen["solar"], caps


def build_zone_set(
    zone_set, roots, output_dir, state_temp, offsets_cache, state_hourly
):
    pg = roots["pg_data"]
    erg = pg / "existing_resource_groups"
    region_dir = Path("data/region_sets") / zone_set
    hier = pd.read_csv(region_dir / "hierarchy.csv").set_index("ba")
    zones = list(hier.index)
    geo = pd.read_csv(pg / "data/reeds_zone_geography.csv")
    site = geo[geo["zone_set"] == zone_set].set_index("region")["county_fips_md5"]
    if set(site.index) != set(zones):
        raise ValueError(f"{zone_set}: zone geography does not match the hierarchy")
    offsets = zone_offsets(region_dir / "zones.geojson", roots["reeds"] / SOURCES_TZ)
    offsets = offsets.reindex(zones)
    offsets_cache[zone_set] = offsets

    load = read_load(pg / "data/reeds_load_transformed.parquet", zone_set, zones)
    wind_mw = zone_capacity(
        erg / "existing_onshorewind_reeds_ba_metadata.csv", zone_set, zones
    )
    solar_mw = zone_capacity(
        erg / "existing_solar_reeds_ba_metadata.csv", zone_set, zones
    )
    hyd_mw = {
        kind: zone_capacity(
            erg / f"existing_hydro_{kind}_reeds_ba_metadata.csv", zone_set, zones
        )
        for kind in ("conventional", "run_of_river")
    }
    wind = read_profiles(
        erg / "onshore_wind.parquet", site[wind_mw.index[wind_mw > 0]], POWER_YEARS
    )
    solar = read_profiles(
        erg / "solar_photovoltaic.parquet",
        site[solar_mw.index[solar_mw > 0]],
        POWER_YEARS,
    )
    hydro = pd.DataFrame(0.0, index=load.index, columns=zones)
    for kind, mw in hyd_mw.items():
        cf = read_profiles(
            erg / f"hydro_{kind}.parquet", site[mw.index[mw > 0]], POWER_YEARS
        )
        hydro = hydro.add(
            cf.reindex(index=load.index).mul(mw[cf.columns], axis=1), fill_value=0
        )

    common = load.index.intersection(wind.index).intersection(solar.index)
    dropped = {
        name: len(frame.index.difference(common))
        for name, frame in (("demand", load), ("wind", wind), ("solar", solar))
    }
    print(f"{zone_set}: hours dropped to align series: {dropped}", flush=True)
    load, wind, solar = load.loc[common], wind.loc[common], solar.loc[common]
    hydro = hydro.reindex(common)
    if hydro.isna().any().any():
        raise ValueError(f"{zone_set}: hydro is missing hours that demand has")
    temp = pd.DataFrame({z: state_temp[hier.loc[z, "st"]] for z in zones}).reindex(
        common
    )
    if temp.isna().any().any():
        raise ValueError(f"{zone_set}: temperature is missing hours that demand has")

    wind_gen, solar_gen, caps = stylized_vre(
        load, wind, solar, wind_mw, solar_mw, hier["transgrp"]
    )
    netload = load - wind_gen - solar_gen

    daily = {
        "demand_mean_mw": daily_by_offset(load, offsets, "mean"),
        "demand_peak_mw": daily_by_offset(load, offsets, "max"),
        "wind_cf": daily_by_offset(wind, offsets, "mean"),
        "solar_cf": daily_by_offset(solar, offsets, "mean"),
        "netload_peak_mw": daily_by_offset(netload, offsets, "max"),
        "hydro_mw": daily_by_offset(hydro, offsets, "mean"),
        "temp_mean_c": daily_by_offset(temp, offsets, "mean"),
    }
    long = pd.concat(
        {k: v.stack(future_stack=True) for k, v in daily.items()}, axis=1
    ).rename_axis(["date", "zone"])
    long = long.dropna(subset=["demand_mean_mw"]).reset_index()
    long["date"] = long["date"].dt.date.astype("datetime64[s]")
    long = encode_integers(long.sort_values(["zone", "date"]), list(daily))

    # Coincident daily peaks for hierarchy groups, in each group's dominant offset.
    mean_load = load.mean()
    peaks = []
    for level in GROUP_LEVELS + ("all",):
        members = (
            {"all": zones}
            if level == "all"
            else {g: list(idx) for g, idx in hier.groupby(level).groups.items()}
        )
        for g, zs in members.items():
            if len(zs) < 2:
                continue
            offset = mean_load[zs].groupby(offsets[zs]).sum().idxmax()
            day = local_days(common, offset)
            frame = pd.DataFrame(
                {
                    "demand_peak_mw": load[zs].sum(axis=1).to_numpy(),
                    "netload_peak_mw": netload[zs].sum(axis=1).to_numpy(),
                },
                index=common,
            )
            grouped = frame.groupby(day)
            full = grouped.size() == 24
            p = np.rint(grouped.max()[full]).astype("int32")
            p.index = p.index.astype("datetime64[s]")
            peaks.append(
                p.rename_axis("date").reset_index().assign(level=level, group=g)
            )
    peaks = pd.concat(peaks)[
        ["level", "group", "date", "demand_peak_mw", "netload_peak_mw"]
    ]

    # Zone demand is the zone's counties' fixed share of a state series, so hourly state
    # demand and one share per zone give any combination's exact coincident peak.
    state_load = load.T.groupby(hier["st"]).sum().T
    state_share = load.sum() / state_load[hier["st"]].sum().set_axis(zones)
    rebuilt = state_load[hier["st"]].to_numpy() * state_share.to_numpy()
    worst = float(np.abs(rebuilt - load.to_numpy()).max())
    if worst > 1:
        raise ValueError(
            f"{zone_set}: zone demand is not a fixed share of state demand"
        )
    state_hourly[zone_set] = state_load

    meta = hier.assign(
        utc_offset=offsets,
        mean_demand_mw=mean_load.round(1),
        wind_existing_mw=wind_mw,
        solar_existing_mw=solar_mw,
        hydro_existing_mw=hyd_mw["conventional"] + hyd_mw["run_of_river"],
        wind_stylized_mw=caps["wind"].round(1),
        solar_stylized_mw=caps["solar"].round(1),
        state_demand_share=state_share.round(9),
    ).rename_axis("zone")

    target = output_dir / zone_set
    target.mkdir(parents=True, exist_ok=True)
    write_parquet(long, target / "zone_daily.parquet")
    write_parquet(peaks, target / "group_daily_peaks.parquet")
    meta.to_csv(target / "zones.csv")
    print(
        f"{zone_set}: {long['zone'].nunique()} zones, {long['date'].nunique()} days; "
        f"{(wind_mw > 0).sum()} zones with existing wind, {(solar_mw > 0).sum()} with solar",
        flush=True,
    )
    return {
        "zones": len(zones),
        "days": int(long["date"].nunique()),
        "zones_with_wind": int((wind_mw > 0).sum()),
        "zones_with_solar": int((solar_mw > 0).sum()),
        "zones_with_hydro": int((meta["hydro_existing_mw"] > 0).sum()),
        "hours_dropped_to_align": dropped,
    }


def write_state_demand(state_hourly, output_dir):
    """Write hourly state demand, after checking every zone set has the same series."""
    first, *rest = state_hourly.values()
    for zone_set, other in state_hourly.items():
        if not other.columns.equals(first.columns) or not other.index.equals(
            first.index
        ):
            raise ValueError(f"{zone_set}: state demand covers other states or hours")
        if float((other - first).abs().max().max()) > 1:
            raise ValueError(f"{zone_set}: state demand differs between zone sets")
    frame = first.round().astype("int32")
    frame.columns = frame.columns.astype(str)
    # Hours since 1970-01-01 00:00 UTC, as an integer so it can be delta-encoded.
    hours = (first.index - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta("1h")
    frame.insert(0, "utc_hour", np.asarray(hours, dtype="int32"))
    frame = frame.reset_index(drop=True)
    write_parquet(frame, output_dir / "state_hourly_demand.parquet")


def build_state_temperature(state_temp, offsets_cache, zone_sets):
    """Daily 1998-2024 state temperature for every (state, offset) a zone uses."""
    pairs = set()
    for zs in zone_sets:
        hier = pd.read_csv(Path("data/region_sets") / zs / "hierarchy.csv").set_index(
            "ba"
        )
        pairs |= set(zip(hier["st"], offsets_cache[zs][hier.index]))
    parts = []
    for st, offset in sorted(pairs):
        s = state_temp[st]
        day = local_days(s.index, offset)
        g = s.groupby(day)
        d = g.mean()[g.size() == 24]
        d = d[(d.index.year >= TEMP_YEARS[0]) & (d.index.year <= TEMP_YEARS[-1])]
        parts.append(
            pd.DataFrame(
                {
                    "date": d.index.astype("datetime64[s]"),
                    "state": st,
                    "utc_offset": int(offset),
                    "temp_mean_c": d.to_numpy(),
                }
            )
        )
    return encode_integers(pd.concat(parts, ignore_index=True), ["temp_mean_c"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pg-data-dir",
        type=Path,
        required=True,
        help="PowerGenome-data release folder with data/ and existing_resource_groups/",
    )
    parser.add_argument(
        "--temperature", type=Path, required=True, help="ReEDS temperature_state.h5"
    )
    parser.add_argument(
        "--reeds-dir",
        type=Path,
        required=True,
        help="ReEDS checkout (time zone shapes and remote_files.csv checksums)",
    )
    parser.add_argument("--output-dir", type=Path, default=Path("data/weather_years"))
    parser.add_argument(
        "--zone-set", nargs="+", choices=ZONE_SETS, default=list(ZONE_SETS)
    )
    args = parser.parse_args()

    roots = {
        "pg_data": args.pg_data_dir,
        "temperature": args.temperature.parent,
        "reeds": args.reeds_dir,
    }
    if args.temperature.name != "temperature_state.h5":
        raise ValueError("--temperature must point to temperature_state.h5")
    inputs = check_sources(roots, args.reeds_dir)
    state_temp = read_state_temperature(args.temperature, TEMP_YEARS)

    offsets_cache, summaries, state_hourly = {}, {}, {}
    for zs in args.zone_set:
        summaries[zs] = build_zone_set(
            zs, roots, args.output_dir, state_temp, offsets_cache, state_hourly
        )
    write_state_demand(state_hourly, args.output_dir)
    if set(args.zone_set) == set(ZONE_SETS):
        temps = build_state_temperature(state_temp, offsets_cache, args.zone_set)
        write_parquet(temps, args.output_dir / "state_temperature_daily.parquet")

    outputs = sorted(
        str(p.relative_to(args.output_dir))
        for p in args.output_dir.rglob("*")
        if p.suffix in {".parquet", ".csv"}
    )
    manifest = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "script": "scripts/build_weather_year_inputs.py",
        "demand": {"scenario": DEMAND_SCENARIO, "model_year": DEMAND_YEAR},
        "weather_years": POWER_YEARS,
        "temperature_years": [TEMP_YEARS[0], TEMP_YEARS[-1]],
        "stylized_mix": {"wind_share": WIND_SHARE, "solar_share": SOLAR_SHARE},
        "inputs": inputs,
        "zone_sets": summaries,
        "outputs": {f: md5sum(args.output_dir / f) for f in outputs},
    }
    (args.output_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n"
    )
    print("wrote", args.output_dir)


if __name__ == "__main__":
    main()
