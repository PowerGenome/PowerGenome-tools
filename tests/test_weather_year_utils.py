"""Tests for web/weather_year_utils.py and scripts/select_weather_years.py."""

import importlib.util
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "weather_year_utils", ROOT / "web" / "weather_year_utils.py"
)
wy = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
sys.modules["weather_year_utils"] = wy  # dataclasses look up their module
_spec.loader.exec_module(wy)

DATA_DIR = ROOT / "data" / "weather_years"
WECC_SETTINGS = ROOT / "settings_examples" / "wecc_z90_settings"


# ---------------------------------------------------------------------------
# Region mapping
# ---------------------------------------------------------------------------


def test_region_zone_map_with_aggregations():
    mapping = wy.region_zone_map(
        ["CA", "OR_W"], {"CA": ["CA_N", "CA_S"]}, ["CA_N", "CA_S", "OR_W", "WA_W"]
    )
    assert mapping == {"CA": ["CA_N", "CA_S"], "OR_W": ["OR_W"]}


def test_region_zone_map_without_aggregations():
    mapping = wy.region_zone_map(["CA_N", "OR_W"], None, ["CA_N", "OR_W"])
    assert mapping == {"CA_N": ["CA_N"], "OR_W": ["OR_W"]}


def test_region_zone_map_rejects_unknown_zones():
    with pytest.raises(ValueError, match="p1: unknown zones p1"):
        wy.region_zone_map(["p1"], None, ["CA_N"])
    with pytest.raises(ValueError, match="CA: unknown zones CA_X"):
        wy.region_zone_map(["CA"], {"CA": ["CA_N", "CA_X"]}, ["CA_N"])


def test_region_zone_map_rejects_zone_in_two_regions():
    with pytest.raises(ValueError, match="in both A and B"):
        wy.region_zone_map(["A", "B"], {"A": ["z1"], "B": ["z1", "z2"]}, ["z1", "z2"])


def test_detect_zone_set():
    sets = {"z90": {"CA_N", "OR_W"}, "z134": {"p1", "p2"}}
    assert wy.detect_zone_set(["CA_N"], sets) == "z90"
    with pytest.raises(ValueError, match="pass --zone-set"):
        wy.detect_zone_set(["CA_N", "p1"], sets)


def test_read_model_definition_from_folder(tmp_path):
    (tmp_path / "data.yml").write_text("weather_year: 2012\n")
    (tmp_path / "model_definition.yml").write_text(
        "model_regions: [CA]\nregion_aggregations:\n  CA: [CA_N, CA_S]\n"
    )
    settings = wy.read_model_definition(tmp_path)
    assert settings["region_aggregations"] == {"CA": ["CA_N", "CA_S"]}
    with pytest.raises(ValueError):
        wy.read_model_definition(tmp_path / "data.yml")


# ---------------------------------------------------------------------------
# Synthetic region data
# ---------------------------------------------------------------------------

YEARS = [2009, 2010, 2011, 2013]


def _base_days(year, rng):
    days = pd.date_range(f"{year}-01-01", f"{year}-12-31", freq="D")
    seasonal = 10 + 5 * np.sin(2 * np.pi * np.arange(len(days)) / 365)
    return days, seasonal + rng.normal(0, 1, len(days))


def synthetic_region_data(offsets):
    """One region; every variable equals a shared base series plus a per-year offset."""
    rng = np.random.default_rng(0)
    _, base = _base_days(2009, rng)
    index = pd.DatetimeIndex(
        np.concatenate(
            [pd.date_range(f"{y}-01-01", periods=365, freq="D") for y in offsets]
        )
    )
    values = np.concatenate([base + offsets[y] for y in offsets])
    series = pd.DataFrame({"R": values}, index=index)
    daily = {v: series.copy() for v in wy.VARIABLES}
    return wy.RegionData(
        daily=daily, weights=pd.Series({"R": 1.0}), regions=["R"], exact_peaks={}
    )


def test_year_equal_to_climatology_scores_zero():
    rd = synthetic_region_data({2009: 0.0, 2010: 2.0, 2011: -2.0})
    scores = wy.typicality(rd, [2009, 2010, 2011]).set_index("year")
    assert scores.loc[2009, "all"] == pytest.approx(0.0, abs=1e-9)
    assert scores.loc[2009, "no_temp"] == pytest.approx(0.0, abs=1e-9)
    assert scores.loc[2010, "all"] > 0.5
    assert scores.loc[2010, "all"] == pytest.approx(scores.loc[2011, "all"])


def test_standardize_matches_sample_std_with_equal_weights():
    features = pd.DataFrame(
        {"a": [1.0, 2.0, 4.0], "b": [3.0, 3.0, 3.0]}, index=[1, 2, 3]
    )
    z = wy.standardize(features, wy.year_weights([1, 2, 3]))
    expected = (features["a"] - features["a"].mean()) / features["a"].std()
    assert list(z.columns) == ["a"]  # zero-variance feature dropped
    np.testing.assert_allclose(z["a"], expected)


def test_recent_weight_favours_recent_years():
    w = wy.year_weights([2007, 2015, 2023], recent_weight=4.0)
    assert w[2023] / w[2007] == pytest.approx(4.0)
    assert wy.year_weights([2007, 2023]).nunique() == 1


def test_best_subsets_finds_climatology_and_balanced_pair():
    # Climatology is offset 0: 2009 and 2013 match it, 2010 and 2011 straddle it.
    rd = synthetic_region_data({2009: 0.0, 2010: 2.0, 2011: -2.0, 2013: 0.0})
    subsets = wy.best_subsets(rd, YEARS, sizes=(1, 2), spread_weight=0.5, top=3)
    best = subsets[subsets["rank"] == 1].set_index("n_years")
    assert best.loc[1, "weather_years"] in ([2009], [2013])
    assert best.loc[1, "score"] == pytest.approx(0.0, abs=1e-9)
    # (2009, 2013) also has the right mean, but no spread across years.
    assert best.loc[2, "weather_years"] == [2010, 2011]
    assert best.loc[2, "mean_error"] == pytest.approx(0.0, abs=1e-9)
    assert (subsets.groupby("n_years").size() == 3).all()
    limited = wy.best_subsets(rd, YEARS, candidates=[2010, 2013], sizes=(1,))
    assert set(map(tuple, limited["weather_years"])) <= {(2010,), (2013,)}


def test_single_year_scores_match_ranking_at_any_spread_weight():
    rd = synthetic_region_data({2009: 0.5, 2010: 2.0, 2011: -2.0, 2013: 5.0})
    ranking = wy.rank_years(wy.typicality(rd, YEARS), rd)
    for w in (0.0, 0.5, 1.0):
        s = wy.best_subsets(rd, YEARS, sizes=(1,), spread_weight=w, top=4)
        assert [ys[0] for ys in s["weather_years"]] == ranking["year"].tolist()
        np.testing.assert_allclose(s["score"], ranking["score"])
        # One year has no spread across years, so spread doesn't apply.
        assert s["spread_error"].isna().all()


def test_required_years_and_cost_vs_unconstrained():
    rd = synthetic_region_data({2009: 0.0, 2010: 2.0, 2011: -2.0, 2013: 5.0})
    free = wy.best_subsets(rd, YEARS, sizes=(2,), top=10)
    s = wy.best_subsets(rd, YEARS, sizes=(1, 2), required=[2013], top=10)
    assert s.query("n_years == 1")["weather_years"].tolist() == [[2013]]
    pairs = s.query("n_years == 2")
    assert len(pairs) == 3 and all(2013 in ys for ys in pairs["weather_years"])
    best_free = free["score"].min()
    np.testing.assert_allclose(
        pairs["vs_unconstrained"], pairs["score"] / best_free - 1
    )
    assert (pairs["vs_unconstrained"] >= 0).all()


def test_robustness_regret_and_ranks():
    rd = synthetic_region_data({2009: 0.0, 2010: 2.0, 2011: -2.0, 2013: 5.0})
    summary, scores = wy.robustness(rd, YEARS, sizes=(1, 2))
    settings = len(wy.ROBUST_SPREAD_WEIGHTS) * len(wy.ROBUST_RECENT_WEIGHTS)
    assert scores.shape == (4 + 6, 2 + settings)
    pairs = summary.query("n_years == 2")
    assert (pairs["settings"] == settings).all()
    assert (summary.query("n_years == 1")["settings"] == 3).all()
    assert (summary["max_regret"] >= summary["mean_regret"] - 1e-12).all()
    assert pairs["robust_rank"].tolist() == list(range(1, 7))
    assert pairs["max_regret"].is_monotonic_increasing
    # Regret is zero only for a set that wins the setting.
    assert ((pairs["max_regret"] == 0) <= (pairs["settings_won"] == settings)).all()
    default = wy.best_subsets(rd, YEARS, sizes=(2,), top=6)
    top_default = default.loc[default["rank"] == 1, "weather_years"].iloc[0]
    is_top = pairs["weather_years"].apply(lambda ys: ys == top_default)
    assert pairs.loc[is_top, "default_rank"].tolist() == [1]


def test_near_ties_counts_sets_within_two_percent():
    scored = pd.DataFrame(
        {
            "n_years": [2, 2, 2, 3],
            "weather_years": [(1, 2), (1, 3), (2, 3), (1, 2, 3)],
            "score": [1.0, 1.019, 1.05, 0.5],
        }
    )
    assert wy.near_ties(scored) == {2: 1, 3: 0}
    assert wy.near_ties(scored, required=[3]) == {2: 0, 3: 0}


# ---------------------------------------------------------------------------
# Events and gaps
# ---------------------------------------------------------------------------


def test_runs_merge_one_day_gaps():
    assert wy.runs([True, True, False, True, False, False, True]) == 2
    assert wy.runs([False, False]) == 0
    assert wy.runs([True, False, False, True]) == 2


def test_rolling_never_spans_2013_to_2016_gap():
    days = pd.DatetimeIndex(
        list(pd.date_range("2013-12-27", "2013-12-30"))
        + list(pd.date_range("2016-01-01", "2016-01-04"))
    )
    s = pd.Series(np.arange(len(days), dtype=float), index=days)
    r = wy.rolling(s, 3)
    assert np.isnan(r[pd.Timestamp("2016-01-01")])
    assert np.isnan(r[pd.Timestamp("2016-01-02")])
    assert r[pd.Timestamp("2016-01-03")] == pytest.approx(5.0)
    # Short gaps (a missing Dec 31) are bridged.
    short = pd.Series(
        1.0, index=pd.DatetimeIndex(["2012-12-29", "2012-12-30", "2013-01-01"])
    )
    assert wy.rolling(short, 3).iloc[-1] == 1.0


def test_hydro_ratio_restarts_after_gap():
    days = pd.DatetimeIndex(
        list(pd.date_range("2013-01-01", "2013-12-31"))
        + list(pd.date_range("2016-01-01", "2016-12-31"))
    )
    ratio = wy.hydro_ratio(pd.Series(100.0, index=days))
    assert ratio["2016-01-01":"2016-01-29"].isna().all()
    assert ratio["2016-01-30"] == pytest.approx(1.0)


def test_event_thresholds_are_pooled_across_years():
    rd = synthetic_region_data({2009: 0.0, 2010: 2.0, 2011: -2.0, 2013: 0.0})
    for k in (
        "demand_peak_mw",
        "netload_peak_mw",
        "vre_output_frac",
        "netload_after_hydro_mw",
    ):
        rd.daily[k] = rd.daily["demand_mean_mw"]
    rd.daily["hydro_mw"] = rd.daily["demand_mean_mw"] * 0
    counts = wy.event_counts(rd, YEARS)
    heat = counts[counts["event"].str.startswith("Heat")].set_index("year")[
        "event_days"
    ]
    # The hot year holds every pooled p99 heat day; the cold year none.
    assert heat[2010] > 0 and heat[2011] == 0
    assert heat.sum() == pytest.approx(0.01 * 365 * 4, abs=2)
    assert not counts["event"].eq(wy.HYDRO_EVENT).any()  # no hydro in this region


def test_top_weeks_do_not_overlap_and_stay_in_year():
    days = pd.date_range("2010-01-01", "2011-12-31")
    s = pd.Series(np.sin(np.arange(len(days)) / 9.0), index=days)
    weeks = wy.top_weeks(wy.rolling(s, 7), n=10)
    for i, (start, end, _) in enumerate(weeks):
        assert (end - start).days == 6 and start.year == end.year
        for start2, end2, _ in weeks[i + 1 :]:
            assert end2 < start or start2 > end
    summer = wy.top_weeks(wy.rolling(s, 7), n=3, season_name="summer")
    assert all(wy.season(w[0]) == "summer" for w in summer)


def test_weather_year_setting():
    assert wy.weather_year_setting([2018]) == "weather_year: 2018"
    assert wy.weather_year_setting([2021, 2011]) == "weather_year: [2011, 2021]"


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def synthetic_weather_data():
    days = pd.date_range("2009-01-01", "2011-12-31")
    rows = []
    for zone, scale in (("A", 1.0), ("B", 3.0)):
        rows.append(
            pd.DataFrame(
                {
                    "date": days,
                    "zone": zone,
                    "demand_mean_mw": 100.0 * scale,
                    "demand_peak_mw": 120.0 * scale,
                    "wind_cf": 0.2 if zone == "A" else 0.4,
                    "solar_cf": 0.25,
                    "wind_gen_mw": 25.0 * scale,
                    "solar_gen_mw": 30.0 * scale,
                    "netload_peak_mw": 90.0 * scale,
                    "hydro_mw": 10.0,
                    "temp_mean_c": 10.0 if zone == "A" else 20.0,
                }
            )
        )
    zones = pd.DataFrame(
        {
            "st": ["S1", "S2"],
            "transgrp": ["G", "G"],
            "interconnect": ["I", "I"],
            "mean_demand_mw": [100.0, 300.0],
            "wind_existing_mw": [300.0, 100.0],
            "solar_existing_mw": [0.0, 50.0],
            "utc_offset": [-6, -6],
        },
        index=pd.Index(["A", "B"], name="zone"),
    )
    peaks = pd.DataFrame(
        {
            "level": "transgrp",
            "group": "G",
            "date": days,
            "demand_peak_mw": 400.0,
            "netload_peak_mw": 300.0,
        }
    )
    return wy.WeatherData("zs", pd.concat(rows), zones, peaks)


def test_aggregate_regions_sums_and_weights():
    data = synthetic_weather_data()
    rd = wy.aggregate_regions(data, {"AB": ["A", "B"]}, wind_share=0.5, solar_share=0.3)
    d = {k: v["AB"].iloc[0] for k, v in rd.daily.items()}
    assert d["demand_mean_mw"] == 400
    assert d["hydro_mw"] == 20
    assert d["wind_cf"] == pytest.approx(0.75 * 0.2 + 0.25 * 0.4)  # capacity-weighted
    assert d["solar_cf"] == pytest.approx(0.25)  # only B has solar
    assert d["temp_mean_c"] == pytest.approx(0.25 * 10 + 0.75 * 20)  # demand-weighted
    assert d["wind_gen_mw"] == pytest.approx(200.0)  # doubled share doubles output
    assert d["netload_mean_mw"] == pytest.approx(400 - 200 - 120)
    assert d["demand_peak_mw"] == 400  # coincident group peak, not 120 + 360
    assert rd.exact_peaks["AB"] == "transgrp G"
    assert wy.SYSTEM not in rd.all_regions  # one region: it is the system
    assert any("default 25% wind" in n for n in rd.notes)


def test_aggregate_regions_falls_back_to_summed_peaks():
    data = synthetic_weather_data()
    data.group_peaks = data.group_peaks.iloc[0:0]
    data.zones["transgrp"] = ["G1", "G2"]
    rd = wy.aggregate_regions(data, {"A": ["A"], "B": ["B"]})
    assert wy.SYSTEM in rd.all_regions
    assert (
        rd.daily["demand_peak_mw"][wy.SYSTEM].iloc[0] == 480
    )  # interconnect lookup absent
    assert rd.exact_peaks["A"] == "zone A"


# ---------------------------------------------------------------------------
# Regression on the committed z90 data (WECC)
# ---------------------------------------------------------------------------

needs_data = pytest.mark.skipif(
    not (DATA_DIR / "z90" / "zone_daily.parquet").exists(),
    reason="weather-year data not built",
)


@needs_data
@pytest.mark.parametrize("zone_set", ["z90", "z134"])
def test_state_demand_gives_group_coincident_peaks(zone_set):
    """Hourly state demand times zone shares reproduces every precomputed group peak."""
    data = wy.load_weather_data(DATA_DIR, zone_set)
    assert data.state_demand is not None
    peaks = data.group_peaks
    zones = data.zones
    for (level, group), stored in peaks.groupby(["level", "group"]):
        members = (
            list(zones.index)
            if level == "all"
            else list(zones.index[zones[level].astype(str) == str(group)])
        )
        computed = wy.coincident_demand_peak(data, members)
        stored = stored.set_index("date")["demand_peak_mw"]
        diff = (computed.reindex(stored.index) - stored).abs()
        # State series and stored peaks are each rounded to whole MW.
        assert diff.max() <= 0.5 + 0.5 * len(members), (level, group, diff.max())


@needs_data
def test_unmatched_region_gets_exact_demand_peak():
    data = wy.load_weather_data(DATA_DIR, "z90")
    western = data.zones[data.zones["interconnect"] == "western"].index
    region = list(western[:5])  # not a hierarchy group
    rd = wy.aggregate_regions(data, {"R": region, "S": list(western[5:])})
    exact = wy.coincident_demand_peak(data, region).reindex(
        rd.daily["demand_peak_mw"].index
    )
    pd.testing.assert_series_equal(
        rd.daily["demand_peak_mw"]["R"], exact, check_names=False
    )
    zone_sum = (
        data.zone_daily[data.zone_daily["zone"].isin(region)]
        .groupby("date")["demand_peak_mw"]
        .sum()
    )
    assert (exact <= zone_sum.reindex(exact.index) + len(region)).all()
    assert any("demand peaks are exact" in n for n in rd.notes)


@pytest.fixture(scope="module")
def wecc():
    data = wy.load_weather_data(DATA_DIR, "z90")
    model = wy.read_model_definition(WECC_SETTINGS)
    zone_map = wy.region_zone_map(model["model_regions"], None, data.zones.index)
    western = data.zones[data.zones["interconnect"] == "western"]
    assert sorted(zone_map) == sorted(western.index) and len(zone_map) == 23
    groups = {g: list(idx) for g, idx in western.groupby("transgrp").groups.items()}
    return (
        data,
        wy.select_weather_years(data, zone_map),
        wy.select_weather_years(data, groups),
    )


def _starts(weeks, metric, n=3):
    w = weeks[(weeks["region"] == wy.SYSTEM) & (weeks["metric"] == metric)]
    return [pd.Timestamp(s) for s in w.sort_values("rank")["start"].head(n)]


def _near(starts, date, days=1):
    return any(abs((s - pd.Timestamp(date)).days) <= days for s in starts)


@needs_data
def test_wecc_most_typical_year_is_2018(wecc):
    _, zone_sel, group_sel = wecc
    assert zone_sel.ranking["year"].iloc[0] == 2018
    assert group_sel.ranking["year"].iloc[0] == 2018
    assert set(zone_sel.ranking["year"].head(5)) >= {2007, 2008}
    assert zone_sel.subsets.query("n_years == 1 and rank == 1")["weather_years"].iloc[
        0
    ] == [2018]


@needs_data
def test_wecc_hydro_years(wecc):
    _, sel, _ = wecc
    h = sel.hydro[sel.hydro["region"] == wy.SYSTEM].set_index("year")[
        "annual_pct_of_mean"
    ]
    for year, pct in {2021: 82, 2022: 90, 2023: 86, 2011: 129}.items():
        assert h[year] == pytest.approx(pct, abs=1)


@needs_data
def test_wecc_extreme_weeks(wecc):
    _, sel, _ = wecc
    after_hydro = _starts(sel.weeks, "7-day mean net load after hydro", 1)
    assert _near(after_hydro, "2022-12-17")
    assert _near(_starts(sel.weeks, "7-day mean net load"), "2022-12-17")
    peak = _starts(sel.weeks, "7-day max hourly net load")
    assert _near(peak, "2020-08-08") and _near(peak, "2022-08-30")


@needs_data
def test_wecc_peaks_are_coincident(wecc):
    _, sel, _ = wecc
    assert sel.region_data.exact_peaks[wy.SYSTEM] == "interconnect western"


@needs_data
def test_cli_writes_outputs(tmp_path):
    from typer.testing import CliRunner

    spec = importlib.util.spec_from_file_location(
        "select_weather_years", ROOT / "scripts" / "select_weather_years.py"
    )
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    result = CliRunner().invoke(
        cli.app,
        [
            str(WECC_SETTINGS),
            "--output",
            str(tmp_path),
            "--n-years",
            "1",
            "--n-years",
            "2",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "weather_year: 2018" in result.output
    for name in (
        "year_typicality.csv",
        "year_subsets.csv",
        "event_counts.csv",
        "extreme_weeks.csv",
        "summary.md",
    ):
        assert (tmp_path / name).exists()
    summary = (tmp_path / "summary.md").read_text()
    assert "weather_year: 2018" in summary and "winter" in summary


# ---------------------------------------------------------------------------
# Optional: exact match to the reference analysis on its own inputs
# ---------------------------------------------------------------------------

REFERENCE = os.environ.get("WEATHER_YEAR_REFERENCE_DIR")


@pytest.mark.skipif(
    not REFERENCE, reason="set WEATHER_YEAR_REFERENCE_DIR to the wecc_z90 folder"
)
def test_matches_reference_analysis():
    ref_dir = Path(REFERENCE)
    ref = pd.read_csv(ref_dir / "z90_daily.csv", parse_dates=["date"])
    meta = pd.read_csv(ref_dir / "z90_zones.csv").set_index("region")
    zones = list(meta.index)
    z = ref[ref["region"].isin(zones)]
    zone_daily = pd.DataFrame(
        {
            "date": z["date"],
            "zone": z["region"],
            "demand_mean_mw": z["demand_mean_MW"],
            "demand_peak_mw": z["demand_peak_MW"],
            "wind_cf": z["wind_cf"],
            "solar_cf": z["solar_cf"],
            "wind_gen_mw": z["demand_mean_MW"] - z["netload_mean_MW"],
            "solar_gen_mw": 0.0,
            "netload_peak_mw": z["netload_peak_MW"],
            "hydro_mw": z["hydro_MW"],
            "temp_mean_c": z["temp_mean_C"],
        }
    )
    zone_meta = pd.DataFrame(
        {
            "transgrp": meta["transgrp"],
            "interconnect": "western",
            "st": zones,
            "mean_demand_mw": meta["mean_demand_MW"],
            "wind_existing_mw": meta["wind_MW"],
            "solar_existing_mw": meta["solar_MW"],
            "utc_offset": -8,
        },
        index=pd.Index(zones, name="zone"),
    )
    w = ref[ref["region"] == "WECC"]
    peaks = pd.DataFrame(
        {
            "level": "all",
            "group": "all",
            "date": w["date"],
            "demand_peak_mw": w["demand_peak_MW"],
            "netload_peak_mw": w["netload_peak_MW"],
        }
    )
    data = wy.WeatherData("reference", zone_daily, zone_meta, peaks)
    sel = wy.select_weather_years(data, {zz: [zz] for zz in zones})
    assert sel.ranking["year"].head(3).tolist() == [2018, 2008, 2007]
    assert _starts(sel.weeks, "7-day mean net load", 1) == [pd.Timestamp("2022-12-17")]
    assert _starts(sel.weeks, "7-day mean net load after hydro", 1) == [
        pd.Timestamp("2022-12-17")
    ]
    assert _starts(sel.weeks, "7-day max hourly net load", 2) == [
        pd.Timestamp("2020-08-08"),
        pd.Timestamp("2022-08-30"),
    ]


def test_region_without_existing_wind_is_flagged():
    data = wy.load_weather_data(DATA_DIR, "z90")
    zones = data.zones
    assert zones.loc[["NY_NYC", "NY_LI"], "wind_existing_mw"].eq(0).all()
    sel = wy.select_weather_years(
        data, {"NYC": ["NY_NYC", "NY_LI"], "NY_up": ["NY_W", "NY_E"]}, sizes=(1,)
    )
    rd = sel.region_data
    assert rd.no_existing == {"wind": ["NYC"]}
    assert rd.daily["wind_gen_mw"]["NYC"].eq(0).all()
    typ = sel.typicality.set_index("region")
    assert typ.loc["NYC", "wind_cf"].isna().all()
    assert typ.loc["NY_up", "wind_cf"].notna().all()
    assert not sel.events.query("region == 'NYC'")["event"].str.startswith("Wind").any()
    note = wy.vre_coverage_note(rd)
    assert (
        note.startswith(wy.VRE_SOURCE_NOTE)
        and "No existing wind capacity in NYC" in note
    )
    summary = wy.summary_markdown(sel)
    assert summary.index("> **Note:** " + note) < summary.index("## Recommendation")


def test_no_note_when_every_region_has_wind_and_solar(wecc):
    _, by_zone, by_group = wecc
    assert wy.vre_coverage_note(by_group.region_data) is None
    assert "> **Note:**" not in wy.summary_markdown(by_group)


def test_constant_series_have_no_events():
    data = wy.load_weather_data(DATA_DIR, "z90")
    assert data.zones.loc["ID_N", ["wind_existing_mw", "solar_existing_mw"]].eq(0).all()
    sel = wy.select_weather_years(data, {"ID_N": ["ID_N"], "UT": ["UT"]}, sizes=(1,))
    idn = set(sel.events.query("region == 'ID_N'")["event"])
    assert not any(
        e.startswith(("VRE drought", "Wind lull", "Solar lull")) for e in idn
    )
    assert "VRE drought (3-day wind+solar output <= p1)" in set(
        sel.events.query("region == 'UT'")["event"]
    )
    no_vre = wy.select_weather_years(
        data, {"UT": ["UT"]}, sizes=(1,), wind_share=0.0, solar_share=0.0
    )
    assert not no_vre.events["event"].str.startswith("VRE drought").any()


def test_event_coverage_weights_event_types_equally():
    rd = wy.RegionData(
        daily={},
        weights=pd.Series({"A": 3.0, "B": 1.0}),
        regions=["A", "B"],
        exact_peaks={},
    )
    heat, hydro = list(wy.EVENT_KEYS)[0], wy.HYDRO_EVENT
    events = pd.DataFrame(
        [
            (heat, "A", 2010, 1),
            (heat, "A", 2011, 1),
            (heat, "B", 2010, 0),
            (heat, "B", 2011, 4),
            (hydro, "A", 2010, 100),
            (hydro, "A", 2011, 0),
            (hydro, wy.SYSTEM, 2011, 1000),
        ],
        columns=["event", "region", "year", "event_days"],
    )
    cov = wy.event_coverage(events, rd, [[2010], [2011]])
    # Heat: A covers 1/2, B 0 or 1; demand weights 0.75/0.25. Hydro: only A.
    np.testing.assert_allclose(cov["coverage_heat"], [0.375, 0.625])
    np.testing.assert_allclose(cov["coverage_hydro_lull"], [1.0, 0.0])
    np.testing.assert_allclose(cov["event_coverage"], [0.6875, 0.3125])


def test_wecc_robustness_and_required_year(wecc):
    data = wecc[0]
    zone_map = {z: [z] for z in wecc[1].region_map}
    sel = wy.select_weather_years(
        data, zone_map, required=[2022], check_robustness=True
    )
    triples = sel.subsets.query("n_years == 3")
    assert triples["weather_years"].iloc[0] == [2011, 2016, 2022]
    assert triples["vs_unconstrained"].iloc[0] == pytest.approx(0.042, abs=0.001)
    assert all(2022 in ys for ys in sel.robustness["weather_years"])
    assert {"robustness.csv", "robustness_scores.csv"} <= set(wy.selection_csvs(sel))
    with pytest.raises(ValueError, match="not among the candidate years"):
        wy.select_weather_years(data, zone_map, years=[2016, 2018], required=[2022])
    skipped = wy.select_weather_years(data, zone_map, required=[2021, 2022])
    assert sorted(skipped.subsets["n_years"].unique()) == [2, 3]
    assert "skipped" in skipped.messages[0]


def test_parse_weather_years():
    years = [2007, 2011, 2018, 2021]
    assert wy.parse_weather_years("2021, 2011", years) == [2011, 2021]
    assert wy.parse_weather_years("weather_year: [2018, 2018]", years) == [2018]
    assert wy.parse_weather_years("  ", years) == []
    with pytest.raises(ValueError, match="2014 not available"):
        wy.parse_weather_years("2014", years)
    with pytest.raises(ValueError, match="not a year"):
        wy.parse_weather_years("2011; 2018", years)


@needs_data
def test_selection_csvs(wecc):
    _, sel, _ = wecc
    files = wy.selection_csvs(sel)
    assert set(files) >= {
        "year_typicality.csv",
        "year_subsets.csv",
        "event_counts.csv",
        "extreme_weeks.csv",
    }
    assert "2018" in files["year_subsets.csv"].splitlines()[1]


# ---------------------------------------------------------------------------
# Known demand undercounts
# ---------------------------------------------------------------------------


def test_undercount_table_is_well_formed():
    table = wy.undercount_table()
    assert list(table.columns) == [c for c in wy.UNDERCOUNT_COLUMNS if c != "regions"]
    years = set(range(2007, 2014)) | set(range(2016, 2024))
    assert table["weather_year"].isin(years).all()
    for row in wy.DEMAND_UNDERCOUNTS:
        start, end = pd.Timestamp(row["start"]), pd.Timestamp(row["end"])
        assert start <= end and start.year == end.year == row["weather_year"]
        assert all(
            s == wy.ALL_STATES or (len(s) == 2 and s.isupper()) for s in row["states"]
        )
    peak = table[table["affects_peak"]]["event"].tolist()
    assert peak == [
        "Winter Storm Uri load shedding",
        "Winter Storm Elliott rolling blackouts",
    ]


def test_texas_in_2021_warns_about_uri_at_peak():
    found = wy.demand_undercounts({"ERCOT": ["TX"]}, [2021])
    assert found["event"].tolist() == ["Winter Storm Uri load shedding"]
    row = found.iloc[0]
    assert row["affects_peak"]
    assert row["states"] == ["TX"] and row["regions"] == ["ERCOT"]
    message = wy.undercount_message(row)
    assert "2021 weather" in message and "Feb 15–19, 2021" in message
    assert "metered" in message and "calibration" in message
    assert "Peak demand" in message and "resource adequacy" in message


def test_texas_in_2019_has_no_warning():
    assert wy.demand_undercounts({"ERCOT": ["TX"]}, [2019]).empty
    assert wy.demand_undercounts({"ERCOT": ["TX"]}, [2017, 2019]).empty


def test_multi_state_region_with_florida_warns_about_irma():
    found = wy.demand_undercounts(
        {"Southeast": ["AL", "FL", "GA"], "ERCOT": ["TX"]}, [2017, 2019]
    )
    assert found["event"].tolist() == ["Hurricane Irma"]
    row = found.iloc[0]
    assert row["states"] == ["FL"] and row["regions"] == ["Southeast"]
    assert not row["affects_peak"]
    message = wy.undercount_message(row)
    assert "44% below expected" in message and "mostly lowers energy" in message


def test_covid_warns_every_region_without_peak_wording():
    regions = {"A": ["WY"], "B": ["CA"], "C": ["NM", "TX"]}
    found = wy.demand_undercounts(regions, [2020])
    assert found["event"].tolist() == ["COVID-19 lockdowns"]
    row = found.iloc[0]
    assert row["regions"] == ["A", "B", "C"] and row["states"] == [wy.ALL_STATES]
    assert not row["affects_peak"]
    message = wy.undercount_message(row)
    assert "every state; model regions A, B, C" in message
    assert "Peak demand" not in message
    many = {f"R{i}": ["CA"] for i in range(5)}
    row = wy.demand_undercounts(many, [2020]).iloc[0]
    assert "all 5 model regions" in wy.undercount_message(row, n_regions=5)


def test_region_states_and_peak_events_first():
    states = wy.region_states(
        {"TVA": ["z1", "z2"], "FL": ["z3"]}, {"z1": "TN", "z2": "KY", "z3": "FL"}
    )
    assert states == {"TVA": ["KY", "TN"], "FL": ["FL"]}
    found = wy.demand_undercounts(states, [2022])
    assert found["event"].tolist() == [
        "Winter Storm Elliott rolling blackouts",
        "Hurricane Ian",
    ]
    assert found.iloc[0]["states"] == ["TN", "KY"]
    assert wy.undercount_notes(found, [2022]) == [
        "2022 Hurricane Ian (FL)",
        "2022 Winter Storm Elliott rolling blackouts (TN, KY; peak understated)",
    ]
    assert wy.undercount_notes(found, [2021]) == []
    comment = wy.undercount_yaml_comment(found)
    assert comment.startswith("#   Known demand undercounts")
    assert all(line.startswith("#") for line in comment.splitlines())
    assert wy.undercount_yaml_comment(found.iloc[:0]) == ""


def test_selection_reports_undercounts_for_candidate_years():
    data = synthetic_weather_data()
    data.zones["st"] = ["TX", "OK"]
    sel = wy.select_weather_years(data, {"A": ["A"], "B": ["B"]}, sizes=(1,))
    assert sel.undercounts.empty
    data.zones["st"] = ["FL", "OK"]
    sel = wy.select_weather_years(data, {"A": ["A"], "B": ["B"]}, sizes=(1,))
    assert sel.undercounts.empty  # 2009-2011 have no known undercounts


@needs_data
def test_texas_selection_warns_in_report_and_csv():
    data = wy.load_weather_data(DATA_DIR, "z90")
    region_map = {"ERCOT": ["TX_N", "TX_W", "TX_S", "TX_HOU"], "FL": ["FL_N", "FL_S"]}
    sel = wy.select_weather_years(
        data, region_map, years=[2017, 2019, 2021], sizes=(1, 2)
    )
    assert sel.undercounts["event"].tolist() == [
        "Winter Storm Uri load shedding",
        "Hurricane Irma",
    ]
    assert sel.undercounts["regions"].tolist() == [["ERCOT"], ["FL"]]
    summary = wy.summary_markdown(sel)
    assert "> **Warning:** 2021 weather: Winter Storm Uri" in summary
    assert summary.index("**Warning:**") < summary.index("## Recommendation")
    assert "## Known demand undercounts" in summary
    assert "| 2017 | Hurricane Irma |" in summary
    csv = wy.selection_csvs(sel)["demand_undercounts.csv"]
    assert "Winter Storm Uri load shedding" in csv and "ERCOT" in csv
    recommendation = summary.split("## Single-year ranking")[0]
    assert "known demand undercounts: 20" in recommendation
