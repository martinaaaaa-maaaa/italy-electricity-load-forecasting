from pathlib import Path
import xml.etree.ElementTree as ET
import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
RAW = ROOT / "data/raw/entsoe"
CSV = ROOT / "data/processed/electricity_clean.csv"
START = pd.Timestamp("2025-01-01", tz="Europe/Rome").tz_convert("UTC")
END = pd.Timestamp("2026-01-01", tz="Europe/Rome").tz_convert("UTC")
HOURS = pd.date_range(START, END, freq="h", inclusive="left")
MONTHS = pd.date_range("2024-12-01", "2026-01-01", freq="MS")
TOL = 0.000001  # MW

df = pd.read_csv(CSV)
df.index = pd.to_datetime(df["timestamp_utc"], utc=True)
if not df.index.is_unique:
    raise ValueError("Duplicate timestamps in the hourly CSV.")

print(f"Expected local-year hours: {len(HOURS)}")
print(f"Hours absent from CSV index: {len(HOURS.difference(df.index))}")

for name, column in {
    "actual_load": "actual_load_mw",
    "day_ahead_load": "terna_forecast_mw",
}.items():
    slots = {}
    for month, following in zip(MONTHS[:-1], MONTHS[1:]):
        path = RAW / f"{name}_{month:%Y%m%d}_{following:%Y%m%d}.xml"
        for ts in ET.parse(path).findall(".//{*}TimeSeries"):
            curve = ts.findtext("{*}curveType")
            for p in ts.findall("{*}Period"):
                start = pd.Timestamp(p.findtext("{*}timeInterval/{*}start"))
                end = pd.Timestamp(p.findtext("{*}timeInterval/{*}end"))
                if end <= START or start >= END:
                    continue
                resolution = p.findtext("{*}resolution")
                minutes = {"PT15M": 15, "PT60M": 60, "PT1H": 60}.get(resolution)
                if minutes is None or curve not in {"A01", "A03"}:
                    raise ValueError(f"Unexpected encoding: {path.name}, {resolution}, {curve}")
                step = pd.Timedelta(minutes=minutes)
                count, remainder = divmod(end - start, step)
                points = sorted(
                    (int(pt.findtext("{*}position")), float(pt.findtext("{*}quantity")))
                    for pt in p.findall("{*}Point")
                )
                positions = [pos for pos, _ in points]
                if remainder or len(set(positions)) != len(positions) or any(
                    pos < 1 or pos > count for pos in positions
                ):
                    raise ValueError(f"Invalid period or positions: {path.name}, {start}")
                for i, (pos, value) in enumerate(points):
                    stop = pos + 1
                    if curve == "A03":  # Value holds to next change or period end.
                        stop = points[i + 1][0] if i + 1 < len(points) else count + 1
                    for j in range(pos, stop):
                        t = start + (j - 1) * step
                        if START <= t < END:
                            key = (t, minutes)
                            if key in slots and slots[key] != value:
                                raise ValueError(f"Conflicting source values: {name}, {t}")
                            slots[key] = value

    records = []
    for h in HOURS:
        q = [slots.get((h + pd.Timedelta(minutes=m), 15)) for m in (0, 15, 30, 45)]
        n = sum(v is not None for v in q)
        hourly = slots.get((h, 60))
        if hourly is not None and n:
            raise ValueError(f"Overlapping hourly and quarter-hourly data: {name}, {h}")
        source = sum(q) / 4 if n == 4 else hourly
        kind = "4 quarters" if n == 4 else "native hourly" if hourly is not None else "incomplete"
        saved = df.at[h, column] if h in df.index else float("nan")
        if source is None:
            result = "both missing" if pd.isna(saved) else "CSV value without complete source"
        elif pd.isna(saved):
            result = "CSV missing despite complete source"
        else:
            result = "match" if abs(source - saved) <= TOL else "numeric difference"
        records.append((h, kind, n, source, saved, result))

    audit = pd.DataFrame(records, columns=[
        "timestamp_utc", "source_type", "quarter_count", "source_mw", "csv_mw", "result"
    ])
    print(f"\n{name}:")
    print(audit.groupby(["source_type", "result"]).size().to_string())
    exceptions = audit[audit["result"] != "match"]
    if not exceptions.empty:
        print("First exceptions:")
        print(exceptions.head(10).to_string(index=False))
