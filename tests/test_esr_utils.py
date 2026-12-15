import importlib.util
import os

import pandas as pd

# Load esr_utils from the web directory without modifying sys.path
_esr_utils_path = os.path.join(os.path.dirname(__file__), "..", "web", "esr_utils.py")
_spec = importlib.util.spec_from_file_location("esr_utils", _esr_utils_path)
_esr_utils = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None  # For type checkers; loader is required
_spec.loader.exec_module(_esr_utils)

apply_tech_groups = _esr_utils.apply_tech_groups
get_qualified_technologies = _esr_utils.get_qualified_technologies
migrate_legacy_tech_keys = _esr_utils.migrate_legacy_tech_keys
new_resource_tag_key = _esr_utils.new_resource_tag_key

ALLOWED_TECHS = pd.DataFrame(
    {
        "RPS": ["solar", "utilitypv", "wind", "conventional hydroelectric", None],
        "CES": ["solar", "utilitypv", "wind", "nuclear", "CCS"],
    }
)

NEW_RESOURCES = [
    ["LandbasedWind", "Class3", "Conservative", 200],
    ["UtilityPV", "Class1", "Conservative", 100],
    ["Nuclear", "Nuclear - Large", "Moderate", 1000],
    ["NaturalGas", "2-on-1 Combined Cycle (H-Frame) 95% CCS", "Moderate", 500],
    ["NaturalGas", "2-on-1 Combined Cycle (H-Frame)", "Moderate", 500],
]


def powergenome_tag_matches(tag_key, resource_technology):
    """Mirror the matching rule in powergenome.generators.add_model_tags."""
    technology = resource_technology.replace("_", "")
    key = tag_key.replace("_", "")
    return key.lower() in technology.lower()


def powergenome_new_build_name(technology, tech_detail, cost_case):
    return f"{technology}_{tech_detail}_{cost_case}_"


def test_new_resource_tag_key_joins_with_underscore():
    assert new_resource_tag_key("LandbasedWind", "Class3") == "LandbasedWind_Class3"
    assert new_resource_tag_key("Battery", "") == "Battery"
    assert new_resource_tag_key("Battery", None) == "Battery"


def test_qualified_new_build_keys_match_powergenome_resource_names():
    rps, ces = get_qualified_technologies(None, NEW_RESOURCES, ALLOWED_TECHS)

    expected_ces = {
        "LandbasedWind_Class3",
        "UtilityPV_Class1",
        "Nuclear_Nuclear - Large",
        "NaturalGas_2-on-1 Combined Cycle (H-Frame) 95% CCS",
    }
    assert ces == expected_ces
    assert rps == {"LandbasedWind_Class3", "UtilityPV_Class1"}

    # Every qualifying key must tag the new-build resource it came from.
    for technology, tech_detail, cost_case, _ in NEW_RESOURCES:
        key = new_resource_tag_key(technology, tech_detail)
        name = powergenome_new_build_name(technology, tech_detail, cost_case)
        if key in ces:
            assert powergenome_tag_matches(key, name), (key, name)

    # The unabated gas plant must not be tagged by any CES key.
    unabated = powergenome_new_build_name(
        "NaturalGas", "2-on-1 Combined Cycle (H-Frame)", "Moderate"
    )
    assert not any(powergenome_tag_matches(key, unabated) for key in ces)


def test_existing_plant_technologies_are_unchanged():
    plants = pd.DataFrame(
        {"technology": ["Conventional Hydroelectric", "Onshore Wind Turbine", "Coal"]}
    )
    rps, ces = get_qualified_technologies(plants, [], ALLOWED_TECHS)

    assert rps == {"Conventional Hydroelectric", "Onshore Wind Turbine"}
    assert ces == {"Onshore Wind Turbine"}
    for key in rps:
        assert powergenome_tag_matches(key, key)


def test_migrate_legacy_tech_keys_rewrites_only_new_build_keys():
    new_resources = [
        {"technology": "LandbasedWind", "tech_detail": "Class3"},
        {"technology": "Nuclear", "tech_detail": "Nuclear - Large"},
    ]
    saved = [
        "LandbasedWind Class3",
        "Nuclear Nuclear - Large",
        "Conventional Hydroelectric",
        "UtilityPV_Class1",
    ]

    assert migrate_legacy_tech_keys(saved, new_resources) == {
        "LandbasedWind_Class3",
        "Nuclear_Nuclear - Large",
        "Conventional Hydroelectric",
        "UtilityPV_Class1",
    }
    assert migrate_legacy_tech_keys(None, new_resources) == set()


def test_apply_tech_groups_uses_group_names_for_grouped_plants():
    tech_groups = {
        "Biomass": ["Wood/Wood Waste Biomass", "Other Waste Biomass", "Landfill Gas"],
        "Other_peaker": ["Petroleum Liquids"],
    }
    qualified = {
        "Wood/Wood Waste Biomass",
        "Other Waste Biomass",
        "Geothermal",
        "LandbasedWind_Class3",
    }

    keys = apply_tech_groups(qualified, tech_groups)

    assert keys == {"Biomass", "Geothermal", "LandbasedWind_Class3"}
    # PowerGenome renames grouped plants to the group, so the key must match it.
    assert powergenome_tag_matches("Biomass", "Biomass")
    assert not powergenome_tag_matches("Wood/Wood Waste Biomass", "Biomass")


def test_apply_tech_groups_without_grouping_keeps_names():
    qualified = {"Wood/Wood Waste Biomass", "Geothermal"}
    assert apply_tech_groups(qualified, None) == qualified
    assert apply_tech_groups(qualified, {}) == qualified


def test_allowed_techs_file_qualifies_run_of_river_hydro():
    allowed = pd.read_csv(
        os.path.join(
            os.path.dirname(__file__),
            "..",
            "web",
            "data",
            "state_policies",
            "allowed_techs.csv",
        )
    )
    plants = pd.DataFrame(
        {
            "technology": [
                "Run of River Hydroelectric",
                "Conventional Hydroelectric",
                "Hydroelectric Pumped Storage",
            ]
        }
    )
    rps, ces = get_qualified_technologies(plants, [], allowed)

    expected = {"Run of River Hydroelectric", "Conventional Hydroelectric"}
    assert rps == expected
    assert ces == expected
