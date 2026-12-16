# Weather-year inputs

Daily zone-level inputs for `scripts/select_weather_years.py`, built by
`scripts/build_weather_year_inputs.py`. See `docs/weather_years.md` for the method and
`manifest.json` for the pinned inputs, their MD5 checksums and the output checksums.

## Files

* `<zone_set>/zone_daily.parquet`: one row per zone and day, in the zone's local
  standard time, for weather years 2007–2013 and 2016–2023. Columns:
  * `demand_mean_mw` and `demand_peak_mw`: ReEDS EER2025 IRA-Low 2050 demand.
  * `wind_cf` and `solar_cf`: existing-fleet daily mean capacity factor; empty where the
    zone has no existing capacity.
  * `wind_gen_mw` and `solar_gen_mw`: daily mean output of the stylized fleet (25% wind
    and 30% solar energy shares, sized per transmission group).
  * `netload_peak_mw`: daily peak of demand minus that output, default mix only.
  * `hydro_mw`: conventional plus run-of-river hydro.
  * `temp_mean_c`: the zone's state mean temperature. Zones in one state share a series.
* `<zone_set>/group_daily_peaks.parquet`: coincident daily demand and net-load peaks for
  every hierarchy group with two or more zones (`st`, `transreg`, `transgrp`, `nercr`,
  `interconnect`, `all`), in the group's dominant UTC offset.
* `<zone_set>/zones.csv`: zone hierarchy, standard UTC offset, mean demand, existing
  wind, solar and hydro capacity, and stylized wind and solar capacity.
* `state_temperature_daily.parquet`: daily state mean temperature, 1998–2024, for each
  (state, UTC offset) pair that a zone uses.

## Rebuilding

```bash
uv run python scripts/build_weather_year_inputs.py \
  --pg-data-dir <PowerGenome-data 2026.12.15.v1 folder with data/ and existing_resource_groups/> \
  --temperature <path>/temperature_state.h5 \
  --reeds-dir <ReEDS checkout>
```

The builder needs `h5py` (in the dev dependency group) and about 5 GB of memory (z134).
Mean net load is not stored: compute it as `demand_mean_mw - wind_gen_mw - solar_gen_mw`.
