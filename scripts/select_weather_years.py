#!/usr/bin/env python3
"""Help choose PowerGenome weather years for a model's regions.

Ranks the ReEDS weather years by how typical each is in every model region, finds
the best sets of 2-4 years, counts extreme events and lists extreme weeks, then
prints a ready-to-paste ``weather_year`` setting. The logic lives in
``web/weather_year_utils.py``; this script reads settings and writes the outputs.

Example:

    uv run python scripts/select_weather_years.py settings_examples/wecc_z90_settings
"""

import sys
from pathlib import Path
from typing import Optional

import pandas as pd
import typer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "web"))

import weather_year_utils as wy  # noqa: E402

DATA_DIR = ROOT / "data" / "weather_years"
app = typer.Typer(add_completion=False)


def _zone_sets(data_dir: Path) -> dict[str, set]:
    return {
        p.parent.name: set(pd.read_csv(p, usecols=["zone"])["zone"])
        for p in sorted(data_dir.glob("*/zones.csv"))
    }


@app.command()
def main(
    settings: Path = typer.Argument(
        ..., help="Settings folder or model_definition.yml with model_regions"
    ),
    zone_set: Optional[str] = typer.Option(
        None, help="ReEDS zone set (z90 or z134); detected from region names if omitted"
    ),
    years: Optional[list[int]] = typer.Option(
        None, "--years", help="Limit candidate years (repeat the option)"
    ),
    n_years: list[int] = typer.Option(
        [1, 2, 3],
        "--n-years",
        help="Subset sizes to test, at most 4 (repeat the option)",
    ),
    wind_share: float = typer.Option(
        wy.DEFAULT_WIND_SHARE, help="Stylized wind energy share of demand"
    ),
    solar_share: float = typer.Option(
        wy.DEFAULT_SOLAR_SHARE, help="Stylized solar energy share of demand"
    ),
    recent_weight: float = typer.Option(
        1.0,
        help="How many times the latest year counts relative to the earliest (1 = off)",
    ),
    spread_weight: float = typer.Option(
        0.5, help="Weight on matching the spread across years, 0-1, in subset scores"
    ),
    require: Optional[list[int]] = typer.Option(
        None, "--require", help="Years every set must include (repeat the option)"
    ),
    robustness: bool = typer.Option(
        True, help="Also score every set across spread and recent-year weights"
    ),
    output: Path = typer.Option(Path("weather_year_selection"), help="Output folder"),
    data_dir: Path = typer.Option(DATA_DIR, help="Folder with the weather-year inputs"),
):
    model = wy.read_model_definition(settings)
    sets = _zone_sets(data_dir)
    aggregations = model.get("region_aggregations") or {}
    zones = [z for r in model["model_regions"] for z in aggregations.get(r, [r])]
    zone_set = zone_set or wy.detect_zone_set(zones, sets)
    if zone_set not in sets:
        raise typer.BadParameter(
            f"No data for zone set {zone_set}; have {sorted(sets)}"
        )
    region_map = wy.region_zone_map(
        model["model_regions"], aggregations, sets[zone_set]
    )
    data = wy.load_weather_data(data_dir, zone_set)
    sel = wy.select_weather_years(
        data,
        region_map,
        years=years,
        sizes=tuple(sorted(set(n_years))),
        wind_share=wind_share,
        solar_share=solar_share,
        recent_weight=recent_weight,
        spread_weight=spread_weight,
        required=require,
        check_robustness=robustness,
    )

    output.mkdir(parents=True, exist_ok=True)
    for name, text in wy.selection_csvs(sel).items():
        (output / name).write_text(text)
    (output / "summary.md").write_text(wy.summary_markdown(sel))

    typer.echo(f"Wrote {output}/ (summary.md and CSVs)")
    for row in sel.undercounts.to_dict("records"):
        typer.secho(
            "Warning: " + wy.undercount_message(row, len(region_map)),
            fg=typer.colors.YELLOW,
            err=True,
        )
    for n, g in sel.subsets.groupby("n_years"):
        best = g.sort_values("rank").iloc[0]["weather_years"]
        typer.echo(f"# {wy.set_label(n, sel.required).lower()}")
        typer.echo(wy.weather_year_setting(best))
    for r in wy.robust_picks(sel).itertuples():
        typer.echo(f"# most robust {r.n_years}-year set")
        typer.echo(wy.weather_year_setting(r.weather_years))


if __name__ == "__main__":
    app()
