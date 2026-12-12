# 2025 electricity aggregation check

Run from the repository root with the original ENTSO-E XML files available locally:

    python notebooks/marco/checks/verify_2025_aggregation.py

All 8,760 hourly timestamps in local year 2025 (Europe/Rome) are present in the CSV.

- Actual load: all 8,760 hourly values match the mean of the four quarter-hourly values.
- Terna forecasts: all 8,759 available hourly values match the mean of the four quarter-hourly values.
- At midnight on 1 January 2025 in Italy (23:00 UTC on 31 December 2024), all four Terna values are missing from the source. The hourly forecast is also missing in the CSV and was not interpolated.

## Benchmark limitation

The historical ENTSO-E extract does not establish which version of each Terna forecast was available at 10:00 Europe/Rome on the previous day. Historical actual-load figures may also have been revised.

This check verifies hourly aggregation only. No forecasts were scored on the 2025 test set.
