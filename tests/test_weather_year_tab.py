"""Tests for the Weather Years step (Step 9) of the web app in cluster_app.py."""

import importlib.util
import re
import sys
import zipfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pandas as pd
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
DATA_DIR = ROOT / "data" / "weather_years"


@pytest.fixture(scope="module")
def app():
    """Load cluster_app with mocked PyScript dependencies."""
    names = [
        "js",
        "pyodide",
        "pyodide.ffi",
        "renewables_utils",
        "fast_interconnection",
        "fast_interconnection.fast_assign",
        "fast_interconnection.resource_groups",
        "cluster_app",
    ]
    original = {name: sys.modules.get(name) for name in names}
    try:
        mock_js = MagicMock()
        mock_ffi = MagicMock()
        mock_ffi.create_proxy = lambda x: x
        mock_ffi.to_js = lambda x: x
        sys.modules["js"] = mock_js
        sys.modules["pyodide"] = MagicMock()
        sys.modules["pyodide.ffi"] = mock_ffi
        for name in names[3:7]:
            sys.modules[name] = MagicMock()
        sys.path.insert(0, str(WEB))
        spec = importlib.util.spec_from_file_location(
            "cluster_app", WEB / "cluster_app.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules["cluster_app"] = module
        spec.loader.exec_module(module)
        yield module
    finally:
        if str(WEB) in sys.path:
            sys.path.remove(str(WEB))
        for name, value in original.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


class FakeDocument:
    """getElementById over a dict of simple element objects."""

    def __init__(self, **values):
        self.elements = {
            key: SimpleNamespace(
                value=value,
                textContent="",
                className="",
                style=SimpleNamespace(display=""),
            )
            for key, value in values.items()
        }

    def getElementById(self, element_id):
        return self.elements.get(element_id)


@pytest.fixture()
def dom(app, monkeypatch):
    def make(**values):
        values.setdefault("weatherYearPreview", "")
        values.setdefault("weatherYearStatus", "")
        doc = FakeDocument(**values)
        monkeypatch.setattr(app, "document", doc)
        return doc

    return make


@pytest.fixture()
def clean_state(app):
    saved = (
        app.state.region_aggregations,
        app.state.selected_bas,
        app.state.weather_selection,
        app.state.weather_selection_key,
        app.state.zone_set,
    )
    yield app.state
    (
        app.state.region_aggregations,
        app.state.selected_bas,
        app.state.weather_selection,
        app.state.weather_selection_key,
        app.state.zone_set,
    ) = saved


# ---------------------------------------------------------------------------
# Year input, preview and data.yml
# ---------------------------------------------------------------------------


def test_selected_weather_years(app, dom):
    dom(weatherYearSelection="")
    assert app.selected_weather_years() is None
    dom(weatherYearSelection="2021, 2011 2021")
    assert app.selected_weather_years() == [2011, 2021]
    dom(weatherYearSelection="weather_year: [2018]")
    assert app.selected_weather_years() == [2018]
    dom(weatherYearSelection="2015")
    with pytest.raises(ValueError, match="2015 not available"):
        app.selected_weather_years()
    dom(weatherYearSelection="twenty")
    with pytest.raises(ValueError, match="not a year"):
        app.selected_weather_years()


def test_selected_weather_years_ignores_non_text(app, monkeypatch):
    monkeypatch.setattr(app, "document", MagicMock())
    assert app.selected_weather_years() is None


def test_preview_shows_setting_or_error(app, dom):
    doc = dom(weatherYearSelection="2011, 2021")
    app.update_weather_year_preview()
    preview = doc.elements["weatherYearPreview"]
    assert preview.textContent == "weather_year: [2011, 2021]"
    assert preview.className == "wy-preview"
    doc.elements["weatherYearSelection"].value = "2014"
    app.update_weather_year_preview()
    assert "not available" in preview.textContent and "error" in preview.className
    doc.elements["weatherYearSelection"].value = ""
    app.update_weather_year_preview()
    assert "all 15 years" in preview.textContent


def test_use_weather_years_fills_input(app, dom):
    doc = dom(weatherYearSelection="")
    app.use_weather_years("2008, 2018")
    assert doc.elements["weatherYearSelection"].value == "2008, 2018"
    assert (
        doc.elements["weatherYearPreview"].textContent == "weather_year: [2008, 2018]"
    )


def test_data_yml_writes_chosen_years(app, dom):
    dom(weatherYearSelection="2021, 2011")
    text = app.generate_data_settings()
    assert "\nweather_year: [2011, 2021]\n" in text
    assert yaml.safe_load(text)["weather_year"] == [2011, 2021]
    dom(weatherYearSelection="2018")
    assert yaml.safe_load(app.generate_data_settings())["weather_year"] == 2018


def test_data_yml_keeps_comment_when_unset(app, dom):
    dom(weatherYearSelection="")
    text = app.generate_data_settings()
    assert "# weather_year: 2012" in text
    assert "weather_year" not in yaml.safe_load(text)


def test_data_yml_rejects_invalid_years(app, dom):
    dom(weatherYearSelection="2014")
    with pytest.raises(ValueError, match="Step 9"):
        app.generate_data_settings()


# ---------------------------------------------------------------------------
# Region map and stale results
# ---------------------------------------------------------------------------


def test_region_map_from_step1(app, clean_state):
    clean_state.region_aggregations = {"West": ["WA_W", "OR_W"]}
    assert app._weather_region_map() == {"West": ["WA_W", "OR_W"]}
    clean_state.region_aggregations = None
    clean_state.selected_bas = {"CA_N", "CA_S"}
    assert app._weather_region_map() == {"CA_N": ["CA_N"], "CA_S": ["CA_S"]}
    clean_state.selected_bas = set()
    assert app._weather_region_map() is None


def test_refresh_flags_stale_results(app, dom, clean_state):
    doc = dom(weatherYearSelection="")
    status = doc.elements["weatherYearStatus"]
    clean_state.region_aggregations = None
    clean_state.selected_bas = set()
    clean_state.weather_selection = None
    app.refresh_weather_year_step()
    assert "Define model regions" in status.textContent

    clean_state.region_aggregations = {"West": ["WA_W", "OR_W"]}
    app.refresh_weather_year_step()
    assert "1 model region" in status.textContent

    clean_state.weather_selection = object()
    clean_state.weather_selection_key = app._weather_region_key(
        {"West": ["OR_W", "WA_W"]}
    )
    status.textContent = ""
    app.refresh_weather_year_step()
    assert status.textContent == ""  # same regions, in any order

    clean_state.region_aggregations = {"West": ["WA_W"]}
    app.refresh_weather_year_step()
    assert "changed since this ranking" in status.textContent
    assert status.className == "status warning"


def test_run_without_regions_reports_error(app, dom, clean_state):
    import asyncio

    doc = dom(weatherYearSelection="")
    clean_state.region_aggregations = None
    clean_state.selected_bas = set()
    loop = asyncio.new_event_loop()  # asyncio.run would clear the current loop
    try:
        loop.run_until_complete(app._run_weather_years())
    finally:
        loop.close()
    assert "Define model regions" in doc.elements["weatherYearStatus"].textContent
    assert doc.elements["weatherYearStatus"].className == "status error"


# ---------------------------------------------------------------------------
# Results HTML and report
# ---------------------------------------------------------------------------

needs_data = pytest.mark.skipif(
    not (DATA_DIR / "z90" / "zone_daily.parquet").exists(),
    reason="weather-year data not built",
)


@pytest.fixture(scope="module")
def selection(app):
    wy = app.wy
    data = wy.load_weather_data(DATA_DIR, "z90")
    region_map = {"CA & <South>": ["CA_S", "CA_LA"], "NW": ["WA_W", "OR_W", "OR_E"]}
    return wy.select_weather_years(data, region_map, sizes=(1, 2))


@needs_data
def test_results_html(app, selection):
    page = app.weather_year_results_html(selection)
    assert "Most typical year" in page and "Best 2-year set" in page
    assert "Best 3-year set" not in page
    best = selection.subsets.query("n_years == 1 and rank == 1")["weather_years"].iloc[
        0
    ][0]
    assert f"useWeatherYears('{best}')" in page
    assert page.count("useWeatherYears(") == 2 + len(selection.ranking) + len(
        selection.subsets
    )
    assert "Single-year ranking" in page and "Extreme weeks to consider" in page
    assert "CA &amp; &lt;South&gt;" in page and "<South>" not in page
    assert "downloadWeatherYearReport()" in page
    # Balanced tags for the table markup.
    for tag in ("table", "details", "tr"):
        assert page.count(f"<{tag}") == page.count(f"</{tag}>")


@needs_data
def test_results_html_warns_about_regions_without_existing_capacity(app, selection):
    wy = app.wy
    assert 'class="status warning wy-vre-note"' not in app.weather_year_results_html(
        selection
    )
    data = wy.load_weather_data(DATA_DIR, "z90")
    sel = wy.select_weather_years(
        data, {"NYC": ["NY_NYC", "NY_LI"], "NY_up": ["NY_W", "NY_E"]}, sizes=(1,)
    )
    page = app.weather_year_results_html(sel)
    warning = page.index('class="status warning wy-vre-note"')
    assert warning < page.index("Recommended")
    assert "No existing wind capacity in NYC" in page


@needs_data
def test_report_zip(app, selection):
    archive = zipfile.ZipFile(BytesIO(app.weather_year_report_zip(selection)))
    names = set(archive.namelist())
    assert {
        "summary.md",
        "year_typicality.csv",
        "year_subsets.csv",
        "extreme_weeks.csv",
    } <= names
    assert "weather_year:" in archive.read("summary.md").decode()


# ---------------------------------------------------------------------------
# Page structure
# ---------------------------------------------------------------------------


def test_index_has_weather_year_step_before_export():
    page = (WEB / "index.html").read_text()
    nav = re.findall(
        r'onclick="goToStep\((\d+)\)"><span class="step-num">\d+</span> ([^<]+)<', page
    )
    assert [int(n) for n, _ in nav] == list(range(1, 11))
    assert (
        dict(nav)["9"].strip() == "Weather Years"
        and dict(nav)["10"].strip() == "Export"
    )
    step9, step10 = page.index('<div id="step-9"'), page.index('<div id="step-10"')
    assert step9 < page.index('id="runWeatherYearsBtn"') < step10
    assert 'id="generateSettingsBtn"' in page[step10:]
    assert "window.refreshWeatherYearStep" in page
    pane = page[step9:step10]
    assert pane.index("Wind and solar profiles come only from existing plants.") < (
        pane.index('id="runWeatherYearsBtn"')
    )
    assert "Weights rise steadily across all years" in pane


def test_advanced_section_holds_tuning_inputs():
    page = (WEB / "index.html").read_text()
    start = page.index('<details id="weatherYearAdvanced"')
    advanced = page[start : page.index("</details>", start)]
    for element_id in (
        "weatherYearWindShare",
        "weatherYearSolarShare",
        "weatherYearRecentWeight",
        "weatherYearSpreadWeight",
        "weatherYearCandidates",
        "weatherYearRequired",
        "weatherYearRobustness",
    ):
        assert f'id="{element_id}"' in advanced
    assert 'type="checkbox" id="weatherYearRobustness" checked' in advanced
    assert 'id="weatherYearMaxSize"' not in advanced
    assert 'id="weatherYearSpreadWeight" min="0" max="1"' in advanced


@needs_data
def test_summary_reports_non_default_spread_weight(app):
    wy = app.wy
    data = wy.load_weather_data(DATA_DIR, "z90")
    region_map = {"NW": ["WA_W", "OR_W", "OR_E"]}
    default = wy.select_weather_years(data, region_map, sizes=(1, 2))
    tuned = wy.select_weather_years(data, region_map, sizes=(1, 2), spread_weight=0.9)
    assert "spread weight" not in wy.summary_markdown(default)
    assert "spread weight 0.9" in wy.summary_markdown(tuned)


def test_candidate_weather_years(app, dom):
    dom(weatherYearCandidates="")
    assert app.candidate_weather_years() is None
    dom(weatherYearCandidates="2023, 2016 2018")
    assert app.candidate_weather_years() == [2016, 2018, 2023]
    dom(weatherYearCandidates="2015")
    with pytest.raises(ValueError, match="Candidate years: 2015 not available"):
        app.candidate_weather_years()


def test_required_weather_years_and_robustness_checkbox(app, dom):
    dom(weatherYearRequired="")
    assert app.required_weather_years() is None
    dom(weatherYearRequired="2022")
    assert app.required_weather_years() == [2022]
    dom(weatherYearRequired="2014")
    with pytest.raises(ValueError, match="Must-include years: 2014 not available"):
        app.required_weather_years()
    doc = dom()
    assert app._weather_checkbox("weatherYearRobustness") is True
    doc.elements["weatherYearRobustness"] = SimpleNamespace(checked=False)
    assert app._weather_checkbox("weatherYearRobustness") is False


@needs_data
def test_results_html_shows_robustness_and_required_years(app):
    wy = app.wy
    data = wy.load_weather_data(DATA_DIR, "z90")
    west = data.zones.index[data.zones["interconnect"] == "western"]
    sel = wy.select_weather_years(
        data,
        {z: [z] for z in west},
        required=[2022],
        check_robustness=True,
    )
    page = app.weather_year_results_html(sel)
    assert "Best 3-year set with 2022" in page and "Must-include year" in page
    assert "vs. best without" in page
    assert "Robustness across settings" in page
    robust = wy.robust_picks(sel)
    assert not robust.empty
    for years in robust["weather_years"]:
        assert f"useWeatherYears('{app._wy_years_text(years)}')" in page
    assert page.count("Most robust") == len(robust)
    for tag in ("table", "details", "tr", "div"):
        assert page.count(f"<{tag}") == page.count(f"</{tag}>")
    zipped = zipfile.ZipFile(BytesIO(app.weather_year_report_zip(sel)))
    assert "robustness_scores.csv" in zipped.namelist()
    assert "## Robustness across settings" in zipped.read("summary.md").decode()


@needs_data
def test_candidate_years_limit_ranking_and_sets(app):
    wy = app.wy
    data = wy.load_weather_data(DATA_DIR, "z90")
    region_map = {"NW": ["WA_W", "OR_W", "OR_E"]}
    full = wy.select_weather_years(data, region_map, sizes=(1, 2))
    recent = [2019, 2020, 2021, 2022, 2023]
    sel = wy.select_weather_years(data, region_map, years=recent, sizes=(1, 2))
    assert sorted(sel.ranking["year"]) == recent
    assert list(sel.ranking["rank"]) == [1, 2, 3, 4, 5]
    assert all(set(y) <= set(recent) for y in sel.subsets["weather_years"])
    # Scores are against the full climatology, so they match the unrestricted run.
    pd.testing.assert_frame_equal(
        sel.ranking.drop(columns="rank").reset_index(drop=True),
        full.ranking[full.ranking["year"].isin(recent)]
        .drop(columns="rank")
        .reset_index(drop=True),
    )
    assert "Only 2019, 2020, 2021, 2022, 2023 were ranked" in wy.summary_markdown(sel)
    assert "were ranked" not in wy.summary_markdown(full)


def test_workflow_saves_weather_year_controls(app):
    page = (WEB / "index.html").read_text()
    ids = [i for i in app._WORKFLOW_FORM_IDS if i.startswith("weatherYear")]
    assert "weatherYearSelection" in ids and len(ids) == 9
    for element_id in ids:
        assert f'id="{element_id}"' in page


def test_pyscript_loads_weather_year_module():
    assert '"./weather_year_utils.py"' in (WEB / "pyscript.toml").read_text()


# ---------------------------------------------------------------------------
# Known demand undercounts
# ---------------------------------------------------------------------------


@pytest.fixture()
def texas_regions(app, clean_state, monkeypatch):
    clean_state.region_aggregations = {"ERCOT": ["TX_N", "TX_HOU"], "West": ["CA_N"]}
    monkeypatch.setattr(
        app.state,
        "hierarchy_df",
        pd.DataFrame({"ba": ["TX_N", "TX_HOU", "CA_N"], "st": ["TX", "TX", "CA"]}),
    )
    return clean_state


def test_preview_warns_about_undercounts_in_typed_years(app, dom, texas_regions):
    doc = dom(weatherYearSelection="2021", weatherYearUndercounts="")
    app.update_weather_year_preview()
    warnings = doc.elements["weatherYearUndercounts"].innerHTML
    assert warnings.count("wy-undercount-warning") == 1
    assert "<strong>Peak demand may be understated. </strong>" in warnings
    assert "Winter Storm Uri" in warnings and "model region ERCOT" in warnings
    doc.elements["weatherYearSelection"].value = "2019"
    app.update_weather_year_preview()
    assert doc.elements["weatherYearUndercounts"].innerHTML == ""
    doc.elements["weatherYearSelection"].value = "2020"
    app.update_weather_year_preview()
    warnings = doc.elements["weatherYearUndercounts"].innerHTML
    assert "COVID-19" in warnings and "Peak demand may be understated" not in warnings
    doc.elements["weatherYearSelection"].value = ""
    app.update_weather_year_preview()
    warnings = doc.elements["weatherYearUndercounts"].innerHTML
    assert warnings.count("wy-undercount-warning") == 1
    assert (
        "All 15 years will be used" in warnings and "2021 Winter Storm Uri" in warnings
    )
    doc.elements["weatherYearSelection"].value = "2014"
    app.update_weather_year_preview()
    assert doc.elements["weatherYearUndercounts"].innerHTML == ""


def test_preview_has_no_undercount_warning_without_regions(app, dom, clean_state):
    clean_state.region_aggregations = None
    clean_state.selected_bas = set()
    doc = dom(weatherYearSelection="2021", weatherYearUndercounts="")
    app.update_weather_year_preview()
    assert doc.elements["weatherYearUndercounts"].innerHTML == ""


def test_data_yml_notes_undercounts_in_chosen_years(app, dom, texas_regions):
    dom(weatherYearSelection="2019, 2021")
    text = app.generate_data_settings()
    assert "#   Known demand undercounts in these years" in text
    assert "2021 Winter Storm Uri load shedding (TX; peak understated)" in text
    assert yaml.safe_load(text)["weather_year"] == [2019, 2021]
    dom(weatherYearSelection="2019")
    assert "Known demand undercounts" not in app.generate_data_settings()


@needs_data
def test_results_html_warns_about_undercounts(app):
    wy = app.wy
    data = wy.load_weather_data(DATA_DIR, "z90")
    sel = wy.select_weather_years(
        data,
        {"ERCOT": ["TX_N", "TX_HOU"], "FL": ["FL_N", "FL_S"]},
        years=[2017, 2019, 2021],
        sizes=(1, 2),
    )
    page = app.weather_year_results_html(sel)
    peak = page.index("Peak demand may be understated")
    assert peak < page.index("Recommended")
    assert page.count("Peak demand may be understated") == 1
    assert "Known demand undercounts (2 in your regions)" in page
    assert "Known demand undercount: 20" in page
    assert '<th class="left">Known demand undercounts</th>' in page
    assert "Winter Storm Uri load shedding (peak)" in page
    for tag in ("table", "details", "tr", "div"):
        assert page.count(f"<{tag}") == page.count(f"</{tag}>")


def test_index_explains_metered_demand_and_has_warning_slot():
    page = (ROOT / "web" / "index.html").read_text()
    assert 'id="weatherYearUndercounts"' in page
    assert page.index('id="weatherYearPreview"') < page.index(
        'id="weatherYearUndercounts"'
    )
    assert "Demand follows metered load." in page


# ---------------------------------------------------------------------------
# Demand chart
# ---------------------------------------------------------------------------


@needs_data
def test_demand_by_year_references(app, selection):
    wy = app.wy
    demand = wy.demand_by_year(selection.region_data)
    assert set(demand["region"]) == {"CA & <South>", "NW", wy.SYSTEM}
    assert len(demand) == 3 * 15
    by_region = demand.groupby("region")
    assert by_region["demand_vs_mean"].mean().abs().max() < 1e-9
    assert (by_region["peak_vs_max"].max() == 0).all()
    # Regions' energy adds to the system's; coincident peaks don't exceed the sum.
    energy = demand.pivot(index="year", columns="region", values="demand_twh")
    peak = demand.pivot(index="year", columns="region", values="peak_gw")
    parts = ["CA & <South>", "NW"]
    assert (energy[parts].sum(axis=1) - energy[wy.SYSTEM]).abs().max() < 1e-6
    assert (peak[wy.SYSTEM] <= peak[parts].sum(axis=1) + 1e-6).all()

    chosen = wy.demand_for_years(demand, [2011, 2021]).loc["NW"]
    assert chosen["demand_twh"] == pytest.approx(energy.loc[[2011, 2021], "NW"].mean())
    assert chosen["peak_gw"] == pytest.approx(peak.loc[[2011, 2021], "NW"].max())
    everything = wy.demand_for_years(demand, selection.years)
    assert everything[["demand_vs_mean", "peak_vs_max"]].abs().max().max() < 1e-9


@needs_data
def test_demand_by_year_uses_utc_weather_years(app):
    """Colorado's 2017 local New Year's Eve peak is in weather year 2018."""
    wy = app.wy
    raw = pd.read_parquet(DATA_DIR / "state_hourly_demand.parquet")
    year = pd.to_datetime(raw["utc_hour"].astype("int64"), unit="h").dt.year
    data = wy.load_weather_data(DATA_DIR, "z90")
    rd = wy.aggregate_regions(data, {"E": ["CO_E"], "W": ["CO_W"]})
    demand = wy.demand_by_year(rd).pivot(index="year", columns="region")
    share = data.zones.loc[["CO_E", "CO_W"], "state_demand_share"]
    state = raw["CO"].groupby(year)
    for region, s in {
        "E": share.iloc[0],
        "W": share.iloc[1],
        "System": share.sum(),
    }.items():
        peak = state.max() * s / 1e3
        assert demand["peak_gw"][region].to_numpy() == pytest.approx(peak.to_numpy())
        energy = state.sum() * s / 1e6
        assert demand["demand_twh"][region].to_numpy() == pytest.approx(
            energy.to_numpy()
        )
    assert demand["peak_vs_max"]["E"][2018] == pytest.approx(-0.0868, abs=1e-4)

    # Without the hourly file, the daily data still give every year.
    data.state_demand = None
    fallback = wy.demand_by_year(wy.aggregate_regions(data, {"E": ["CO_E"]}))
    assert len(fallback) == 15


@needs_data
def test_demand_chart_html(app, selection):
    demand = app.wy.demand_by_year(selection.region_data)
    page = app.weather_demand_html(
        selection, demand, [2011, 2021], entered=[2011, 2021]
    )
    assert "By model region: 2011, 2021" in page
    assert page.count('aria-pressed="true"') == 1
    assert "CA &amp; &lt;South&gt;" in page and "<South>" not in page
    for tag in ("table", "tr", "th", "td", "svg", "div"):
        assert len(re.findall(rf"<{tag}\b", page)) == page.count(f"</{tag}>")
    # Two highlighted years in each of two measures, for the option and each region.
    regions = page[page.index("By model region") :]
    assert regions.count('class="wy-dot"') == 2 * 2 * 2
    singles = app.weather_demand_html(selection, demand, [2018], singles=True)
    for year in selection.years:
        assert singles.count(f"viewWeatherDemand('{year}')") == 1


@needs_data
def test_demand_chart_sorting(app, selection):
    demand = app.wy.demand_by_year(selection.region_data)
    values = app.wy.demand_for_years(demand, [2018]).drop(index="System")

    def first(sort):
        page = app.weather_demand_html(selection, demand, [2018], sort=sort)
        rows = page[page.index("By model region") :]
        return "NW" if rows.index('title="NW"') < rows.index('title="CA ') else "CA"

    assert values["peak_vs_max"].idxmin().startswith(first("peak"))
    assert values["demand_vs_mean"].abs().idxmax().startswith(first("demand"))
    assert first("name") == "CA"


@needs_data
def test_demand_chart_single_region_has_no_region_panel(app):
    wy = app.wy
    data = wy.load_weather_data(DATA_DIR, "z90")
    sel = wy.select_weather_years(data, {"NW": ["WA_W", "OR_W"]}, sizes=(1,))
    page = app.weather_demand_html(sel, wy.demand_by_year(sel.region_data), [2018])
    assert "NW: compare options" in page and "By model region" not in page


@needs_data
def test_demand_chart_follows_entered_years(app, dom, clean_state, monkeypatch):
    for name in ("weather_demand", "weather_demand_years", "weather_demand_input"):
        monkeypatch.setattr(clean_state, name, None)
    wy = app.wy
    data = wy.load_weather_data(DATA_DIR, "z90")
    sel = wy.select_weather_years(data, {"NW": ["WA_W"], "CA": ["CA_N"]}, sizes=(1, 2))
    clean_state.weather_selection = sel
    clean_state.weather_demand = wy.demand_by_year(sel.region_data)
    clean_state.weather_demand_years = default = app._default_demand_years(sel)
    assert len(default) == 2
    doc = dom(weatherYearSelection="", weatherYearDemand="")
    app.use_weather_years("2008, 2018")
    chart = doc.elements["weatherYearDemand"]
    assert "By model region: 2008, 2018" in chart.innerHTML
    assert clean_state.weather_demand_input == [2008, 2018]
    app.use_weather_years("20")  # invalid while typing: the chart stays as it was
    assert clean_state.weather_demand_years == [2008, 2018]
    app.use_weather_years("")
    assert clean_state.weather_demand_years == default


def test_signed_pct(app):
    assert app._signed_pct(0.0123) == "+1.2%"
    assert app._signed_pct(-0.1) == "\N{MINUS SIGN}10.0%"
    assert app._signed_pct(-0.0001) == "0.0%"
