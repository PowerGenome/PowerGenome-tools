"""
Integration tests for cluster_app.py covering core workflows:
1. Data loading (load_data)
2. Clustering (run_clustering)
3. YAML generation (generate_*)

This file uses the same mocking strategy as test_cluster_app_algorithms.py
to load the PyScript-dependent module in a standard pytest environment.
"""

import asyncio
import importlib.util
import io
import json
import sys
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import networkx as nx
import pandas as pd
import pyarrow.parquet as pq
import pytest
import yaml

# ---------------------------------------------------------------------------
# Fixture: load cluster_app with mocked dependencies
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def cluster_app_module():
    """Load cluster_app module with mocked js/PyScript dependencies.
    Returns the loaded module and mock objects dictionary.
    """
    module_names = [
        "js",
        "pyodide",
        "pyodide.ffi",
        "renewables_utils",
        "fast_interconnection",
        "fast_interconnection.fast_assign",
        "fast_interconnection.resource_groups",
        "cluster_app",
    ]
    original_modules = {name: sys.modules.get(name) for name in module_names}
    web_dir = None

    try:
        # Create mock objects that will be imported by cluster_app
        mock_L = MagicMock()
        mock_document = MagicMock()
        mock_window = MagicMock()
        mock_fetch = AsyncMock()
        mock_Uint8Array = MagicMock()
        mock_globalThis = MagicMock()

        # Create js module mock with these objects
        mock_js = MagicMock()
        mock_js.L = mock_L
        mock_js.document = mock_document
        mock_js.window = mock_window
        mock_js.fetch = mock_fetch
        mock_js.Uint8Array = mock_Uint8Array
        mock_js.globalThis = mock_globalThis

        mock_ffi = MagicMock()
        mock_ffi.create_proxy = lambda x: x
        mock_ffi.to_js = lambda x: x
        mock_ffi.JsProxy = object

        sys.modules["js"] = mock_js
        sys.modules["pyodide"] = MagicMock()
        sys.modules["pyodide.ffi"] = mock_ffi

        # Mock renewables_utils
        mock_ru = MagicMock()
        mock_ru.optimize_cluster_allocation = lambda region_lcoe_data, bins, target: {
            r: 1 for r in bins
        }
        sys.modules["renewables_utils"] = mock_ru

        # Mock fast_interconnection submodules
        sys.modules["fast_interconnection"] = MagicMock()
        sys.modules["fast_interconnection.fast_assign"] = MagicMock()
        mock_rg = MagicMock()
        mock_rg.DEFAULT_PROFILE_PATHS = {}
        mock_rg.build_assigned_df = MagicMock(return_value=None)
        mock_rg.build_resource_group_json = MagicMock(return_value={})
        sys.modules["fast_interconnection.resource_groups"] = mock_rg

        # Load the module
        web_dir = Path(__file__).parent.parent / "web"
        sys.path.insert(0, str(web_dir))
        module_path = web_dir / "cluster_app.py"
        spec = importlib.util.spec_from_file_location("cluster_app", module_path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["cluster_app"] = module
        assert spec.loader is not None
        spec.loader.exec_module(module)

        # Store mock references for test access
        module._test_mocks = {
            "fetch": mock_fetch,
            "document": mock_document,
            "window": mock_window,
            "L": mock_L,
            "Uint8Array": mock_Uint8Array,
            "globalThis": mock_globalThis,
        }

        yield module
    finally:
        if web_dir is not None and str(web_dir) in sys.path:
            sys.path.remove(str(web_dir))
        for name, original in original_modules.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original


@pytest.fixture
def app(cluster_app_module):
    """Return the module but reset critical state between tests."""
    # Reset state
    cluster_app_module.state = cluster_app_module.AppState()
    # These tests use z134 region IDs; the app now starts on z90.
    cluster_app_module.state.zone_set = "z134"
    # Reset mocks using the stored references
    cluster_app_module._test_mocks["fetch"].reset_mock()
    cluster_app_module._test_mocks["document"].reset_mock()
    return cluster_app_module


# ---------------------------------------------------------------------------
# 1. Data Loading Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_load_data_success(app):
    """Test successful data loading with mocked fetch."""
    contents = {
        "./data/reeds_generators_transformed.csv": (
            "plant_id,capacity_mw,technology,region\n1,100,Nuclear,p1"
        ),
        "./data/state_policies/rectable.csv": ",wa\nwa,1",
    }

    async def fetch_asset(url):
        return MagicMock(ok=True, text=AsyncMock(return_value=contents[url]))

    app._test_mocks["fetch"].side_effect = fetch_asset
    await app.load_data()

    assert app.state.plants_df["plant_id"].tolist() == [1]
    assert app.state.rectable_df.loc["wa", "wa"] == 1


@pytest.mark.asyncio
async def test_load_data_failure(app):
    """Test data loading failure handling."""
    mock_resp = MagicMock()
    mock_resp.ok = False
    mock_resp.status = 404
    mock_resp.statusText = "Not Found"

    # Create an async function that returns the mock response
    async def mock_fetch_failure(*args, **kwargs):
        return mock_resp

    app._test_mocks["fetch"].side_effect = mock_fetch_failure

    # Should raise exception
    with pytest.raises(
        Exception, match="Failed to load CSV: ./data/reeds_generators_transformed.csv"
    ):
        await app.load_data()


# ---------------------------------------------------------------------------
# 2. Clustering Logic Tests
# ---------------------------------------------------------------------------


def test_run_clustering_workflow(app):
    """Test the run_clustering function orchestrating the workflow."""
    # Setup state
    app.state.hierarchy_df = pd.DataFrame(
        {
            "ba": ["A", "B", "C", "D"],
            "st": ["State1", "State1", "State2", "State2"],
            "nercr": ["Region1", "Region1", "Region2", "Region2"],
        }
    )
    app.state.transmission_df = pd.DataFrame(
        {
            "region_from": ["A", "B", "C"],
            "region_to": ["B", "C", "D"],
            "firm_ttc_mw": [100.0, 50.0, 100.0],
        }
    )

    selected_bas = {"A", "B", "C", "D"}
    # Cluster into 2 regions based on 'st' (State)
    # Expected: "State1" (A, B) and "State2" (C, D)
    # Note: Hierarchical clustering respecting "st" grouping should produce this

    model_regions, region_aggs, error, info = app.run_clustering(
        selected_bas=selected_bas,
        grouping_column="st",
        target_regions=2,
        no_cluster_groups=[],
        method="hierarchical-sum",
    )

    assert error is None
    assert len(model_regions) == 2
    # Check aggregation content
    # Values might be renamed (e.g. State1_1), but grouping should be preserved.
    # Logic: grouping by 'st', and target=2 = # of groups. So it should be exact groups.
    # Name generation adds numbers, so look for "State1..." and "State2..."

    # We verify that A and B are together, C and D are together
    a_region = [r for r, bas in region_aggs.items() if "A" in bas][0]
    b_region = [r for r, bas in region_aggs.items() if "B" in bas][0]
    c_region = [r for r, bas in region_aggs.items() if "C" in bas][0]
    d_region = [r for r, bas in region_aggs.items() if "D" in bas][0]

    assert a_region == b_region
    assert c_region == d_region
    assert a_region != c_region


def test_run_clustering_no_selection(app):
    """Test run_clustering with empty selection."""
    app.state.hierarchy_df = pd.DataFrame({"ba": ["A"]})
    model_regions, _, error, _ = app.run_clustering(
        selected_bas=set(),
        grouping_column="st",
        target_regions=1,
        no_cluster_groups=[],
    )
    assert error == "No valid BAs selected"
    assert model_regions is None


def test_run_clustering_no_cluster_groups(app):
    """Test 'no_cluster' logic excludes BAs from clustering algorithms."""
    # A, B in Group1; C in Group2
    app.state.hierarchy_df = pd.DataFrame(
        {
            "ba": ["A", "B", "C"],
            "grp": ["G1", "G1", "G2"],
            "st": ["S1", "S1", "S2"],
        }
    )
    # Transmission needed for graph building
    app.state.transmission_df = pd.DataFrame(
        {
            "region_from": ["A"],
            "region_to": ["B"],
            "firm_ttc_mw": [100.0],
        }
    )

    # Exclude G1 from clustering -> A and B stay as single BAs
    # C is clustered (but alone since it's the only one left)

    selected_bas = {"A", "B", "C"}
    model_regions, region_aggs, error, info = app.run_clustering(
        selected_bas=selected_bas,
        grouping_column="grp",
        target_regions=1,  # Only applies to clustered set (C)
        no_cluster_groups=["G1"],
        method="hierarchical-sum",
    )

    assert error is None
    # Expect 3 regions: A, B (unclustered) and C (clustered result)
    assert len(model_regions) == 3

    # Verify A and B are their own regions (named by state likely)
    for ba in ["A", "B"]:
        # Find which region contains this BA
        regions_with_ba = [r for r, bas in region_aggs.items() if ba in bas]
        assert len(regions_with_ba) == 1
        region_name = regions_with_ba[0]
        # Should contain ONLY this BA
        assert region_aggs[region_name] == [ba]


# ---------------------------------------------------------------------------
# 3. YAML Generation Tests
# ---------------------------------------------------------------------------


def test_generate_model_definition_settings(app):
    """Test generating model_definition.yml content."""
    # Setup necessary state
    app.state.region_aggregations = {"Region1": ["A", "B"], "Region2": ["C"]}

    # Mock document.getElementById for year inputs
    def mock_get_element_by_id(id_):
        mock_el = MagicMock()
        if id_ == "targetUsdYear":
            mock_el.value = "2020"
        elif id_ == "utcOffset":
            mock_el.value = "-5"
        elif id_ == "modelYears":
            mock_el.value = "2030, 2040"
        elif id_ == "planningYears":
            mock_el.value = "2025, 2035"
        return mock_el

    app._test_mocks["document"].getElementById.side_effect = mock_get_element_by_id

    # Call simple wrapper function from your app (if available) or the generate function
    # Note: _get_region_aggregations_or_raise calls state.region_aggregations

    yaml_str = app.generate_model_definition_settings()
    data = yaml.safe_load(yaml_str)

    assert data["target_usd_year"] == 2020
    assert data["utc_offset"] == -5
    assert data["model_periods"] == [[2025, 2030], [2035, 2040]]
    assert "model_year" not in data
    assert "model_first_planning_year" not in data
    assert "Region1" in data["model_regions"]
    assert "Region2" in data["model_regions"]
    assert data["region_aggregations"]["Region1"] == ["A", "B"]


def test_build_settings_yamls(app):
    """Test the full settings generation dictionary."""
    # Mock all generate_* functions to return dummy strings
    # This ensures we are testing the composition, not re-testing every detail

    # Setup state to avoid immediate errors
    app.state.region_aggregations = {"R1": ["A"]}
    app._test_mocks["document"].getElementById.return_value.value = (
        "2030"  # Default for years
    )

    with (
        patch.object(
            app, "generate_model_definition_settings", return_value="model_def: 1"
        ),
        patch.object(app, "generate_resources_settings", return_value="resources: 1"),
        patch.object(app, "generate_fuels_settings", return_value="fuels: 1"),
        patch.object(app, "generate_transmission_settings", return_value="trans: 1"),
        patch.object(app, "generate_distributed_gen_settings", return_value="dg: 1"),
        patch.object(app, "generate_resource_tags_settings", return_value="tags: 1"),
        patch.object(app, "generate_startup_costs_settings", return_value="startup: 1"),
    ):

        yamls = app.build_settings_yamls()

        assert "model_definition.yml" in yamls
        assert "resources.yml" in yamls
        assert yamls["model_definition.yml"] == "model_def: 1"


# ---------------------------------------------------------------------------
# 4. Resource Group Generation Tests
# ---------------------------------------------------------------------------


def _load_real_resource_groups_module():
    """Load the real fast_interconnection resource_groups module.

    The session fixture stubs ``fast_interconnection.resource_groups`` in
    ``sys.modules`` with a MagicMock, so the real helpers must be loaded from
    disk by path for behavior-level assertions.
    """
    module_path = (
        Path(__file__).resolve().parents[1]
        / "web"
        / "fast_interconnection"
        / "resource_groups.py"
    )
    spec = importlib.util.spec_from_file_location(
        "_real_fast_interconnection_resource_groups", module_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("zone_set", ["z134", "z90"])
async def test_generate_resource_groups_writes_dollar_year(app, monkeypatch, zone_set):
    """Generated LCOE parquet files record the network cost dollar year."""
    resource_groups = _load_real_resource_groups_module()
    app.state.zone_set = zone_set

    assignments = pd.DataFrame(
        {
            "tech": ["solar", "onshorewind"],
            "CPA_ID": [1, 2],
            "metro_id": [101, 202],
            "cpa_mw": [50.0, 75.0],
            "cf": [0.25, 0.4],
            "path": [[101, 102], [203]],
            "lcoe": [40.0, 55.0],
            "interconnect_capex_mw": [1000.0, 1500.0],
            "total_interconnect_km": [12.5, 30.0],
            "model_region": ["Region1", "Region2"],
        }
    )

    app.state.region_aggregations = {"Region1": ["A"], "Region2": ["B"]}
    app.state.fast_interconnection_data = {
        "candidates": pd.DataFrame({"cpa_id": [1, 2]}),
        "saturation": pd.DataFrame({"metro_id": [101, 202]}),
        "metro_region_map": pd.DataFrame(
            {"metro_id": [101, 202], "base_region": ["REG1", "REG2"]}
        ),
        "substation_metro_region": pd.DataFrame(
            {"metro_id": [101, 202], "substation_metro_id": [1001, 1002]}
        ),
        "cpa_solar_attrs": pd.DataFrame({"CPA_ID": [1], "anyQual": [True]}),
        "cpa_onshorewind_attrs": pd.DataFrame({"CPA_ID": [2], "anyQual": [False]}),
        "msa_name_map": pd.DataFrame(
            {"CBSAFP": ["101", "202"], "NAME": ["Metro One", "Metro Two"]}
        ),
        "cross_region": None,
    }

    statuses = []

    def record_status(message, status_type="info"):
        statuses.append((message, status_type))

    refreshed = []

    async def fake_refresh(event=None):
        refreshed.append(event)

    def fake_get_element_by_id(element_id):
        element = MagicMock()
        if element_id == "resourceGroupName":
            element.value = "test_region"
        elif element_id == "resourceGroupPenalty":
            element.value = "10"
        else:
            element.value = "0"
        return element

    monkeypatch.setattr(app, "set_resource_group_status", record_status)
    load_data = AsyncMock(return_value=None)
    monkeypatch.setattr(app, "load_fast_interconnection_data", load_data)
    monkeypatch.setattr(app, "fast_assign_cpas", AsyncMock(return_value=assignments))
    monkeypatch.setattr(app, "build_assigned_df", resource_groups.build_assigned_df)
    monkeypatch.setattr(
        app,
        "build_resource_group_json",
        lambda resource, lcoe_filename, profile_paths=None: {
            "technology": resource,
            "metadata": lcoe_filename,
        },
    )
    monkeypatch.setattr(app, "_refresh_renewables_budget_defaults", fake_refresh)
    monkeypatch.setattr(
        app._test_mocks["document"], "getElementById", fake_get_element_by_id
    )

    try:
        await app._generate_resource_groups()
        # Let the fire-and-forget budget refresh task run to completion.
        await asyncio.sleep(0)

        error_statuses = [entry for entry in statuses if entry[1] == "error"]
        assert not error_statuses, error_statuses
        assert refreshed, "renewables budget refresh should be scheduled"
        load_data.assert_awaited_once_with(zone_set)

        # Guard against the import itself being dropped (the value is asserted
        # behaviorally below); this is not the dollar-basis behavior assertion.
        assert app.NETWORK_COST_DOLLAR_YEAR == 2018
        expected_filenames = (
            "solar_lcoe_test_region.parquet",
            "onshorewind_lcoe_test_region.parquet",
        )
        for filename in expected_filenames:
            assert filename in app.state.resource_group_files
            payload = app.state.resource_group_files[filename]
            # Deliberately bypass pd.read_parquet: another test module leaves
            # pandas.read_parquet (the same global object cluster_app.pd refers
            # to) monkey-patched, so reading through it makes this test depend
            # on collection order. Do not "simplify" this back.
            df = pq.read_table(io.BytesIO(payload)).to_pandas()

            assert not df.empty
            assert "dollar_year" in df.columns
            assert df["dollar_year"].eq(2018).all()
            assert pd.api.types.is_integer_dtype(df["dollar_year"])
    finally:
        app.state.resource_group_files = {}
        app.state.resource_group_assignments = None
        app.state.fast_interconnection_data = None


async def test_fast_interconnection_data_loads_selected_zone_set(app, monkeypatch):
    """Tables come from the zone set's folder; switching zone sets reloads them."""
    urls = []

    async def fake_fetch(url, **kwargs):
        urls.append(url)
        return url

    monkeypatch.setattr(app, "_fetch_parquet_df", fake_fetch)
    monkeypatch.setattr(app, "_fetch_csv_df", fake_fetch)
    monkeypatch.setattr(app, "set_resource_group_status", MagicMock())

    await app.load_fast_interconnection_data("z90")
    assert app.state.fast_interconnection_zone_set == "z90"
    assert app.state.fast_interconnection_data["candidates"] == (
        "./fast_interconnection/data/z90/cpa_metro_candidates.parquet"
    )
    first_load = len(urls)
    assert all(url.startswith("./fast_interconnection/data/z90/") for url in urls)

    await app.load_fast_interconnection_data("z90")
    assert len(urls) == first_load

    await app.load_fast_interconnection_data("z134")
    assert app.state.fast_interconnection_zone_set == "z134"
    assert all(
        url.startswith("./fast_interconnection/data/z134/") for url in urls[first_load:]
    )


@pytest.mark.parametrize("zone_set", ["z134", "z90"])
def test_fast_interconnection_regions_match_region_set(zone_set):
    """Interconnection tables use the same base zone IDs as the region inputs."""
    root = Path(__file__).resolve().parents[1]
    zones = set(
        pd.read_csv(root / "data" / "region_sets" / zone_set / "hierarchy.csv")["ba"]
    )
    tables = root / "web" / "fast_interconnection" / "data" / zone_set
    metro_map = pd.read_parquet(tables / "metro_region_map.parquet")
    sub_map = pd.read_parquet(tables / "substation_metro_region.parquet")

    assert set(metro_map["base_region"]) == zones
    assert set(sub_map["base_region"]) <= zones


@pytest.mark.parametrize("zone_set, zone_count", [("z134", 134), ("z90", 90)])
async def test_reeds_zone_inputs_support_demand_weighted_clustering(
    app, zone_set, zone_count
):
    data_dir = Path(__file__).resolve().parents[1] / "data"
    requested = []

    async def fetch_asset(url):
        requested.append(url)
        path = data_dir / url.removeprefix("./data/")
        return MagicMock(ok=True, text=AsyncMock(return_value=path.read_text()))

    app._test_mocks["fetch"].side_effect = fetch_asset
    geojson, hierarchy, transmission, demand, plants, population = (
        await app.load_reeds_region_inputs(zone_set)
    )
    zone_requests = [url for url in requested if "/region_sets/" in url]
    assert len(zone_requests) == 6
    assert all(f"/{zone_set}/" in url for url in zone_requests)
    expected_columns = pd.read_csv(
        data_dir / "region_sets" / zone_set / "hierarchy.csv", nrows=0
    ).columns
    assert set(hierarchy.columns) == set(expected_columns)
    # With the dummy links, every grouping region is one connected network.
    # z134's links join p80 and p104 to PJM_East, so PJM_West stays split.
    known_splits = {("z134", "transgrp", "PJM_West")}
    edges = list(zip(transmission["region_from"], transmission["region_to"]))
    for column in ("nercr", "transreg", "transgrp"):
        for group, members in hierarchy.groupby(column)["ba"]:
            if (zone_set, column, group) in known_splits:
                continue
            graph = nx.Graph()
            graph.add_nodes_from(members)
            graph.add_edges_from((a, b) for a, b in edges if a in graph and b in graph)
            assert nx.is_connected(graph), f"{zone_set} {column}={group} is split"
    assert len(geojson["features"]) == zone_count
    assert set(plants["region"]) == set(hierarchy["ba"])
    assert len(plants) == plants["plant_id"].nunique()
    fleet = pd.read_csv(data_dir / "reeds_generators_transformed.csv")
    assert set(fleet["plant_id"]) <= set(plants["plant_id"])
    assert not fleet.duplicated(["plant_id", "generator_id"]).any()
    assert len(population) == zone_count
    assert (
        population.groupby("st")["frac_of_state_pop"].sum().sub(1).abs().max() < 1e-10
    )

    sample = hierarchy["ba"].iloc[0]
    sample_state = hierarchy["st"].iloc[0].lower()
    other = hierarchy.loc[hierarchy["st"].str.lower() != sample_state].iloc[0]
    weights = app.compute_state_demand_fractions(
        [sample, other["ba"]], hierarchy, population
    )
    pop = population.set_index("region")["total_population"]
    assert weights[sample_state] == pytest.approx(
        pop[sample] / (pop[sample] + pop[other["ba"]])
    )

    app.state.zone_set = zone_set
    app.state.hierarchy_df = hierarchy
    app.state.transmission_df = transmission
    app.state.reeds_annual_demand_avg = (
        demand.groupby("region")["annual_demand_mwh"]
        .mean()
        .rename(index=str.lower)
        .to_dict()
    )
    zones = set(hierarchy["ba"])
    names, aggregations, error, _ = app.run_clustering(
        zones, "nercr", 35, [], demand_weight_method="demand-sqrt"
    )
    assert error is None
    assigned = [zone for members in aggregations.values() for zone in members]
    assert len(assigned) == zone_count
    assert set(assigned) == zones
    exported = yaml.safe_load(app.generate_yaml(names, aggregations))
    assert exported["zone_set"] == zone_set
    assert exported["region_aggregations"] == aggregations
    settings = yaml.safe_load(app.generate_data_settings())
    zonal_tables = {
        "plant_region_table": "plant_region_map.csv",
        "demand_table": "reeds_load_transformed.parquet",
        "transmission_constraints_table": "transmission_capacity_reeds.csv",
        "fuel_price_table": "fuel_prices.parquet",
        "regional_cost_factor_table": "regional_cost_multipliers.csv",
        "distributed_capacity_table": "distributed_capacity.parquet",
        "distributed_profile_table": "distributed_profiles.parquet",
    }
    for table, filename in zonal_tables.items():
        assert settings[table] == {
            "table_name": filename,
            "filters": [["zone_set", "in", [zone_set]]],
        }
    assert settings["RESOURCE_GROUPS"][-1] == app.EXISTING_RESOURCE_GROUPS_SAMPLE_PATH
    assert settings["RESOURCE_GROUPS"][0] == app._get_resource_group_name()
    if zone_set == "z90":
        assert settings["transmission_cost_table"] == "network_costs_z90.csv"


async def test_failed_zone_switch_preserves_current_regions(app, monkeypatch):
    old_aggregations = {"New England": ["p127"]}
    app.state.region_aggregations = old_aggregations
    app.state.selected_bas = {"p127"}
    monkeypatch.setattr(
        app,
        "load_reeds_region_inputs",
        AsyncMock(side_effect=ValueError("region inputs are inconsistent")),
    )
    select = MagicMock(value="z90", disabled=False)

    await app.switch_zone_set(select, "z90")

    assert app.state.zone_set == select.value == "z134"
    assert app.state.region_aggregations is old_aggregations
    assert app.state.selected_bas == {"p127"}
    assert select.disabled is False


# ---------------------------------------------------------------------------
# Box selection
# ---------------------------------------------------------------------------


class _Point:
    def __init__(self, x, y):
        self.x, self.y = x, y


class _LatLng:
    def __init__(self, lat, lng):
        self.lat, self.lng = lat, lng


class _Bounds:
    def __init__(self, a, b):
        self.lat = sorted((a.lat, b.lat))
        self.lng = sorted((a.lng, b.lng))

    def contains(self, p):
        return (
            self.lat[0] <= p.lat <= self.lat[1] and self.lng[0] <= p.lng <= self.lng[1]
        )


class _FakeMap:
    """Plate carrée map: 10 px per degree, origin at (50N, 130W)."""

    def latLngToContainerPoint(self, ll):
        return _Point((ll.lng + 130) * 10, (50 - ll.lat) * 10)

    def mouseEventToContainerPoint(self, event):
        return _Point(event.clientX, event.clientY)

    def mouseEventToLatLng(self, event):
        return _LatLng(50 - event.clientY / 10, event.clientX / 10 - 130)


class _FakeDocument:
    def __init__(self):
        self.boxes = []
        self.listeners = {}

    def createElement(self, tag):
        box = MagicMock()
        box.style = MagicMock()
        box.remove = MagicMock(side_effect=lambda: self.boxes.remove(box))
        self.boxes.append(box)
        return box

    def querySelectorAll(self, selector):
        assert selector == ".selection-box"
        return list(self.boxes)

    def getElementById(self, element_id):
        if element_id == "selectionBox":
            return self.boxes[0] if self.boxes else None
        return MagicMock()

    def addEventListener(self, name, handler):
        self.listeners[name] = handler

    def removeEventListener(self, name, handler):
        if self.listeners.get(name) is handler:
            del self.listeners[name]


@pytest.fixture
def box_app(app, monkeypatch):
    fake_document = _FakeDocument()
    monkeypatch.setattr(app, "document", fake_document)
    monkeypatch.setattr(
        app,
        "L",
        MagicMock(latLngBounds=_Bounds, latLng=_LatLng),
    )
    monkeypatch.setattr(app, "update_selected_display", MagicMock())
    monkeypatch.setattr(app, "set_status", MagicMock())
    app.state.map = _FakeMap()
    app.state.box_select_mode = True
    # West coast, middle, and east coast BAs
    app.state.ba_centroids = {"W": (40, -120), "M": (40, -100), "E": (40, -75)}
    app.state.ba_layers = {ba: MagicMock() for ba in app.state.ba_centroids}
    return app, fake_document


def _press(app, lat, lng):
    app.on_map_mousedown(
        MagicMock(latlng=_LatLng(lat, lng), originalEvent=MagicMock(button=0))
    )


def _mouse(x, y, buttons=1):
    return MagicMock(clientX=x, clientY=y, buttons=buttons)


def test_box_released_outside_map_still_selects(box_app):
    """Releasing past the map edge finishes the box instead of leaving it stuck."""
    app, doc = box_app
    _press(app, 48, -125)
    assert set(doc.listeners) == {"mousemove", "mouseup"}

    doc.listeners["mousemove"](_mouse(400, 150))
    doc.listeners["mouseup"](_mouse(400, 150, buttons=0))  # 90W: west of "E"

    assert app.state.selected_bas == {"W", "M"}
    assert app.state.box_start is None
    assert doc.boxes == []
    assert doc.listeners == {}


def test_box_drag_cancelled_when_button_released_outside_window(box_app):
    """A move with no button held means the release was missed: drop the box."""
    app, doc = box_app
    _press(app, 48, -125)

    doc.listeners["mousemove"](_mouse(900, 150, buttons=0))

    assert app.state.selected_bas == set()
    assert app.state.box_start is None
    assert doc.boxes == []
    assert doc.listeners == {}


def test_new_box_removes_stale_boxes(box_app):
    """Starting a drag clears boxes left on the map by an earlier drag."""
    app, doc = box_app
    doc.createElement("div")  # stale box from an earlier interrupted drag
    _press(app, 48, -125)
    assert len(doc.boxes) == 1


def test_click_after_box_drag_does_not_toggle(box_app, monkeypatch):
    """The click that ends a drag on one BA does not undo the box selection."""
    app, doc = box_app
    toggle = MagicMock()
    monkeypatch.setattr(app, "toggle_ba_selection", toggle)

    _press(app, 48, -125)
    doc.listeners["mouseup"](_mouse(1000, 150, buttons=0))
    app.on_feature_click(MagicMock())
    assert app.state.selected_bas == {"W", "M", "E"}
    toggle.assert_not_called()

    # A plain click (no drag) still toggles the BA under the pointer.
    _press(app, 40, -100)
    doc.listeners["mouseup"](_mouse(300, 100, buttons=0))
    app.on_feature_click(MagicMock())
    toggle.assert_called_once()


def test_app_starts_on_z90_base_zones(cluster_app_module):
    assert cluster_app_module.AppState().zone_set == "z90"
