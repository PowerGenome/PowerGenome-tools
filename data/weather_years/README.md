# Weather-year inputs

Daily zone-level inputs for `scripts/select_weather_years.py`, built by
`scripts/build_weather_year_inputs.py`. See `docs/weather_years.md` for the method and
`manifest.json` for the pinned inputs, their MD5 checksums and the output checksums.

## Files

* `<zone_set>/zone_daily.parquet`: one row per zone and day, in the zone's local
  standard time, for weather years 2007–2013 and 2016–2023. Columns:
  * `demand_mean_mw` and `demand_peak_mw`: ReEDS EER2025 IRA-Low 2050 demand.
  * `wind_cf_x10000` and `solar_cf_x10000`: existing-fleet daily mean capacity factor
    times 10,000; empty where the zone has no existing capacity.
  * `netload_peak_mw`: daily peak of demand minus the stylized fleet's output (25% wind
    and 30% solar energy shares, sized per transmission group), default mix only.
  * `hydro_mw`: conventional plus run-of-river hydro.
  * `temp_mean_c_x100`: the zone's state mean temperature in °C times 100. Zones in one
    state share a series.
* `<zone_set>/group_daily_peaks.parquet`: coincident daily demand and net-load peaks for
  every hierarchy group with two or more zones (`st`, `transreg`, `transgrp`, `nercr`,
  `interconnect`, `all`), in the group's dominant UTC offset.
* `<zone_set>/zones.csv`: zone hierarchy, standard UTC offset, mean demand, existing
  wind, solar and hydro capacity, stylized wind and solar capacity, and
  `state_demand_share`, the zone's fixed share of its state's demand.
* `state_temperature_daily.parquet`: daily state mean temperature, 1998–2024, for each
  (state, UTC offset) pair that a zone uses.
* `state_hourly_demand.parquet`: hourly demand (whole MW) for each state, one column per
  state, shared by both zone sets. `utc_hour` is hours since 1970-01-01 00:00 UTC. A zone's hourly demand is
  `state_demand_share` times its state's column, so any combination of zones has an
  exact hourly demand series and coincident peak.

All values are integers to keep the files small: MW columns are whole MW, and a column
named `<name>_x<N>` holds the value times N, rounded. Integer columns are delta-encoded
and every file uses zstd level 19. Dates are not delta-encoded, because fastparquet (the
web app's reader) misreads delta-encoded timestamps. `weather_year_utils.WeatherData` decodes them back to
floats when it loads. It also adds `wind_gen_mw` and `solar_gen_mw`, the stylized
fleet's daily mean output, as capacity factor times the stylized capacity in `zones.csv`.

## Rebuilding

```bash
uv run python scripts/build_weather_year_inputs.py \
  --pg-data-dir <PowerGenome-data 2026.12.15.v1 folder with data/ and existing_resource_groups/> \
  --temperature <path>/temperature_state.h5 \
  --reeds-dir <ReEDS checkout>
```

The builder needs `h5py` (in the dev dependency group) and about 5 GB of memory (z134).
Mean net load is not stored: compute it as `demand_mean_mw - wind_gen_mw - solar_gen_mw`
after decoding.
