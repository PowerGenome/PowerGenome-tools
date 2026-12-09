#!/usr/bin/env python3
"""Build the ReEDS region-definition inputs served by the web app."""

import argparse
import hashlib
import json
from pathlib import Path
from shutil import copyfile

import geopandas as gpd
import pandas as pd
import pyarrow.parquet as pq
import shapely

ZONE_COUNTS = {"z134": 134, "z90": 90}
DEMAND_YEAR = 2050
DEMAND_SCENARIO = "EER2025_IRAlow"


def build_plant_inputs(pg_data_dir, output_dir):
    """Refresh the shared fleet and split its plant assignments by zone set."""
    fleet_source = pg_data_dir / "reeds_generators_transformed.csv"
    fleet_ids = pd.read_csv(fleet_source, usecols=["plant_id"])["plant_id"]
    if fleet_ids.empty or fleet_ids.isna().any():
        raise ValueError("The generator fleet must have a plant ID for every record")
    plants = pd.read_csv(pg_data_dir / "plant_region_map.csv")
    if not {"plant_id", "region", "zone_set"} <= set(plants.columns):
        raise ValueError("PowerGenome-data plant_region_map.csv must include zone_set")

    plant_maps = {}
    for zone_set in ZONE_COUNTS:
        target = output_dir / zone_set
        hierarchy = pd.read_csv(target / "hierarchy.csv", usecols=["ba"])
        plant_map = plants.loc[plants["zone_set"] == zone_set, ["plant_id", "region"]]
        if (
            plant_map.isna().any().any()
            or plant_map["plant_id"].duplicated().any()
            or not set(plant_map["region"]) <= set(hierarchy["ba"])
        ):
            raise ValueError(f"{zone_set}: invalid plant assignments")
        unmapped = set(fleet_ids) - set(plant_map["plant_id"])
        if unmapped:
            raise ValueError(
                f"{zone_set}: {len(unmapped)} fleet plants lack assignments"
            )
        plant_maps[target] = plant_map.sort_values("plant_id")

    for target, plant_map in plant_maps.items():
        plant_map.to_csv(target / "plant_region_map.csv", index=False)
    fleet_output = output_dir.parent / fleet_source.name
    if fleet_output.resolve() != fleet_source.resolve():
        copyfile(fleet_source, fleet_output)


def build_region_sets(reeds_dir, counties_path, pg_data_dir, output_dir):
    counties = gpd.read_file(counties_path, columns=["GEOID"]).to_crs(5070)
    transmission = pd.read_csv(pg_data_dir / "transmission_capacity_reeds.csv")
    inputs = reeds_dir / "inputs"
    population = pd.read_csv(
        inputs / "disaggregation/county_population.csv", dtype={"FIPS": str}
    ).rename(columns={"value": "total_population"})
    population["FIPS"] = population["FIPS"].str.removeprefix("p")
    states = pd.read_csv(inputs / "zones/county_state.csv", dtype={"FIPS": str})
    population = population.merge(states[["FIPS", "state"]], on="FIPS", validate="1:1")
    load_path = pg_data_dir / "reeds_load_transformed.parquet"

    for zone_set, expected_count in ZONE_COUNTS.items():
        source = reeds_dir / "inputs" / "zones" / zone_set
        hierarchy = pd.read_csv(source / "hierarchy.csv").rename(columns={"r": "ba"})
        membership = pd.read_csv(source / "county2zone.csv", dtype={"FIPS": str})
        hashes = membership.groupby("r")["FIPS"].agg(
            lambda fips: hashlib.md5(",".join(sorted(fips)).encode("ascii")).hexdigest()
        )
        official_hashes = pd.read_csv(source / "zonehash.csv").set_index("r")["md5"]
        if not hashes.sort_index().equals(official_hashes.sort_index()):
            raise ValueError(
                f"{zone_set}: county memberships do not match ReEDS zone hashes"
            )

        regions = set(hierarchy["ba"])
        if (
            len(hierarchy) != expected_count
            or len(regions) != expected_count
            or regions != set(hashes.index)
        ):
            raise ValueError(
                f"{zone_set}: inconsistent ReEDS hierarchy and county membership"
            )

        zonal_pop = membership.merge(population, on="FIPS", how="left", validate="1:1")
        if zonal_pop[["total_population", "state"]].isna().any().any():
            raise ValueError(
                f"{zone_set}: missing ReEDS population or state for some counties"
            )
        weights = (
            zonal_pop.groupby(["r", "state"], as_index=False)["total_population"]
            .sum()
            .rename(columns={"r": "region", "state": "st"})
        )
        # The ESR calculator expects each base zone to belong to a single state.
        if (
            weights["region"].duplicated().any()
            or not weights.set_index("region")["st"]
            .sort_index()
            .equals(hierarchy.set_index("ba")["st"].sort_index())
            or weights["total_population"].le(0).any()
        ):
            raise ValueError(
                f"{zone_set}: populations disagree with the zone hierarchy"
            )
        weights["st"] = weights["st"].str.lower()
        weights["state_population"] = weights.groupby("st")[
            "total_population"
        ].transform("sum")
        weights["frac_of_state_pop"] = (
            weights["total_population"] / weights["state_population"]
        )

        shapes = membership.merge(
            counties, left_on="FIPS", right_on="GEOID", how="left", validate="1:1"
        )
        if shapes["geometry"].isna().any():
            missing = shapes.loc[shapes["geometry"].isna(), "FIPS"].tolist()
            raise ValueError(f"{zone_set}: missing Census county shapes for {missing}")
        zones = gpd.GeoDataFrame(shapes, geometry="geometry", crs=counties.crs)
        zones = zones[["r", "geometry"]].dissolve(by="r").reset_index()
        if shapely.coverage_is_valid(zones.geometry):
            zones.geometry = shapely.coverage_simplify(zones.geometry, tolerance=700)
        zones = zones.rename(columns={"r": "rb"}).merge(
            hierarchy[["ba", "st"]], left_on="rb", right_on="ba", validate="1:1"
        )
        zones = zones[["rb", "st", "geometry"]].to_crs(4326)
        zones.geometry = shapely.set_precision(zones.geometry, grid_size=0.00001)
        if not zones.is_valid.all() or zones.is_empty.any():
            raise ValueError(f"{zone_set}: invalid zone polygons")

        links = transmission.loc[transmission["zone_set"] == zone_set].drop(
            columns="zone_set"
        )
        endpoints = set(links["region_from"]) | set(links["region_to"])
        if links.empty or not endpoints <= regions:
            raise ValueError(f"{zone_set}: inconsistent ReEDS transmission endpoints")

        hourly = pq.read_table(
            load_path,
            columns=["region", "weather_year", "load_mw"],
            filters=[
                ("zone_set", "=", zone_set),
                ("scenario", "=", DEMAND_SCENARIO),
                ("year", "=", DEMAND_YEAR),
            ],
        ).to_pandas()
        demand = hourly.groupby(["region", "weather_year"])["load_mw"].agg(
            ["sum", "count"]
        )
        if set(demand.index.get_level_values("region")) != regions or not (
            demand["count"].eq(8760).all()
        ):
            raise ValueError(f"{zone_set}: incomplete hourly demand for {DEMAND_YEAR}")

        target = output_dir / zone_set
        target.mkdir(parents=True, exist_ok=True)
        geojson = zones.to_geo_dict(drop_id=True, show_bbox=False)
        (target / "zones.geojson").write_text(
            json.dumps(geojson, separators=(",", ":")) + "\n", encoding="utf-8"
        )
        hierarchy.to_csv(target / "hierarchy.csv", index=False)
        weights.to_csv(target / "state-pop-fraction.csv", index=False)
        links.to_csv(target / "transmission_capacity_reeds.csv", index=False)
        demand["sum"].rename("annual_demand_mwh").round(3).to_csv(
            target / f"reeds_annual_demand_{DEMAND_YEAR}.csv"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reeds-dir", type=Path)
    parser.add_argument("--counties", type=Path)
    parser.add_argument(
        "--plants-only",
        action="store_true",
        help="Refresh the shared fleet and plant maps using existing zone hierarchies",
    )
    parser.add_argument("--pg-data-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, default=Path("data/region_sets"))
    args = parser.parse_args()
    if not args.plants_only:
        if args.reeds_dir is None or args.counties is None:
            parser.error("--reeds-dir and --counties are required for a full build")
        build_region_sets(
            args.reeds_dir, args.counties, args.pg_data_dir, args.output_dir
        )
    build_plant_inputs(args.pg_data_dir, args.output_dir)


if __name__ == "__main__":
    main()
