"""Collect existing GFS forecasts; no demand model or new forecasts are fitted."""
from pathlib import Path
from datetime import datetime, time as wall_time, timedelta, timezone
from zoneinfo import ZoneInfo
from email.utils import parsedate_to_datetime
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import hashlib
import json
import math
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
import zipfile

import pandas as pd

CITIES = {'milano': (45.4642, 9.1900), 'torino': (45.0703, 7.6869),
          'bologna': (44.4949, 11.3426), 'roma': (41.9028, 12.4964),
          'napoli': (40.8518, 14.2681), 'palermo': (38.1157, 13.3615)}
FIELDS = {'temp_c': ('TMP', '2 m above ground', 'K', '2t'),
          'humidity_pct': ('RH', '2 m above ground', '%', '2r'),
          'cloud_cover_pct': ('TCDC', 'entire atmosphere', '%', 'tcc')}
OLD_POLICY = 'gfs00_previous_rome_date_strict0630_v1'
POLICY = 'gfs00_rome_local_day_1000_record0630_v1'
ROME = ZoneInfo('Europe/Rome')
CUTOFF_RULE = (
    'Primary cutoff is 10:00 Europe/Rome on the calendar day before the target local date. '
    'A forecast is retained when archive Last-Modified is at or before that time. '
    '06:30 Europe/Rome on that same day is recorded strictly before the clock and does not by itself exclude a forecast.'
)
REQUEST_IDENTITY = ('target_time_utc', 'run_time_utc', 'lead_hours', 'url', 'key')
MIN_FREE_BYTES = 3_000_000_000
ETAG_PATTERN = re.compile(r'[0-9a-fA-F]{32}(?:-\d+)?')



def iso(value):
    return pd.Timestamp(value).strftime('%Y-%m-%dT%H:%M:%SZ')


def utc_now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def dump_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(obj, indent=2, allow_nan=False), encoding='utf-8')
    temporary.replace(path)


def local_date_bounds(start, end):
    """Inclusive Europe/Rome dates. A timestamp or timezone is rejected."""
    begin, finish = pd.Timestamp(start), pd.Timestamp(end)
    if begin.tzinfo is not None or finish.tzinfo is not None:
        raise ValueError('Use local dates YYYY-MM-DD without a timezone.')
    if begin != begin.normalize() or finish != finish.normalize() or finish < begin:
        raise ValueError('Use ordered inclusive dates YYYY-MM-DD.')
    return begin.date(), finish.date()


def local_day_hours(local_date):
    """UTC hours whose Europe/Rome calendar date is local_date, including 23- and 25-hour days."""
    start = datetime.combine(local_date, wall_time.min, tzinfo=ROME).astimezone(timezone.utc)
    end = datetime.combine(local_date + timedelta(days=1), wall_time.min, tzinfo=ROME).astimezone(timezone.utc)
    hour = start
    while hour < end:
        yield hour
        hour += timedelta(hours=1)


def tasks_between(start, end):
    first, last = local_date_bounds(start, end)
    tasks = []
    day = first
    while day <= last:
        previous_day = day - timedelta(days=1)
        run = datetime.combine(previous_day, wall_time.min, tzinfo=timezone.utc)
        cutoff_0630 = datetime.combine(previous_day, wall_time(6, 30), tzinfo=ROME).astimezone(timezone.utc)
        cutoff_1000 = datetime.combine(previous_day, wall_time(10, 0), tzinfo=ROME).astimezone(timezone.utc)
        run_day = run.strftime('%Y%m%d')
        for target in local_day_hours(day):
            lead = int((target - run).total_seconds() / 3600)
            url = (f'https://noaa-gfs-bdp-pds.s3.amazonaws.com/gfs.{run_day}/00/atmos/'
                   f'gfs.t00z.pgrb2.0p25.f{lead:03d}')
            tasks.append(dict(target_time_utc=iso(target), run_time_utc=iso(run),
                              cutoff_time_utc=iso(cutoff_1000), cutoff_0630_utc=iso(cutoff_0630),
                              cutoff_1000_utc=iso(cutoff_1000), lead_hours=lead, url=url,
                              key=f'{run_day}_00_f{lead:03d}', month=day.strftime('%Y-%m'),
                              local_date=day.isoformat()))
        day += timedelta(days=1)
    return tasks


def normalize_etag(value):
    etag = (value or '').strip()
    if etag[:2].upper() == 'W/':
        etag = etag[2:].strip()
    if len(etag) >= 2 and etag[0] == '"' and etag[-1] == '"':
        etag = etag[1:-1]
    return etag


def require_etag(headers):
    """Accept a single-part or multipart S3 ETag. Quotes and a weak prefix are ignored."""
    raw = headers.get('etag', '')
    etag = normalize_etag(raw)
    if not ETAG_PATTERN.fullmatch(etag):
        raise ValueError(f'Unconfirmed object version: ETag={raw!r}')
    return etag


def archive_stamp(headers):
    modified = headers.get('last-modified')
    if not modified:
        raise ValueError('Missing archive Last-Modified.')
    stamp = pd.Timestamp(parsedate_to_datetime(modified))
    if stamp.tzinfo is None:
        raise ValueError(f'Archive timestamp without timezone: {modified!r}')
    return stamp


def eligibility(stamp, task):
    """06:30 is strictly before that clock. 10:00 includes a stamp exactly at the cutoff."""
    stamp = pd.Timestamp(stamp)
    before_0630 = stamp < pd.Timestamp(task['cutoff_0630_utc'])
    by_1000 = stamp <= pd.Timestamp(task['cutoff_1000_utc'])
    return bool(before_0630), bool(by_1000)


def check_grib_headers(headers, task):
    """Use archive evidence conservatively; 10:00 applies to the actual object version."""
    require_etag(headers)
    stamp = archive_stamp(headers)
    if stamp < pd.Timestamp(task['run_time_utc']):
        raise ValueError(f"Archive timestamp {headers.get('last-modified')} precedes nominal run.")
    before_0630, by_1000 = eligibility(stamp, task)
    if not by_1000:
        local_time = stamp.tz_convert(ROME)
        raise ValueError(f'Excluded at 10:00. Archive time {local_time.isoformat()}; '
                         f'before 06:30 Italy={before_0630}')


def same_object_version(metas):
    etags = {require_etag(meta['headers']) for meta in metas}
    if len(etags) != 1:
        raise ValueError('Global GRIB object version changed across field requests.')
    return etags.pop()


def fetch(root, task, kind, start=None, end=None):
    """Keep successful raw responses byte-for-byte. Check temporal evidence before reading GRIB."""
    if kind == 'index':
        url = task['url'] + '.idx'
        path = root / 'data/raw/gfs_forecast/indexes' / (task['key'] + '.idx')
    else:
        url = task['url']
        path = root / 'data/raw/gfs_forecast/grib' / (task['key'] + '_' + kind + '.grib2')
    meta_path = path.with_suffix(path.suffix + '.request.json')
    if path.exists():
        content = path.read_bytes()
        meta = json.loads(meta_path.read_text())
        if meta['url'] != url or (kind != 'index' and meta['range'] != f'bytes={start}-{end}'):
            raise ValueError(f'Cached source or byte range changed: {path.name}')
        if meta['sha256'] != hashlib.sha256(content).hexdigest():
            raise ValueError(f'Cached original changed: {path.name}')
    else:
        headers = {'User-Agent': 'BSML-GFS-dataset-collector/1.0', 'Accept-Encoding': 'identity'}
        if kind != 'index':
            headers['Range'] = f'bytes={start}-{end}'
        request = urllib.request.Request(url, headers=headers)
        for attempt in range(4):
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    response_headers = {k.lower(): v for k, v in response.headers.items()}
                    if kind == 'index':
                        if response.status != 200:
                            raise RuntimeError(f'Unexpected index HTTP status {response.status}')
                        content = response.read(2_000_001)
                        if len(content) > 2_000_000:
                            raise ValueError('Unexpectedly large index response.')
                    else:
                        if response.status != 206:
                            raise RuntimeError('Range ignored; full global file was not downloaded.')
                        if not response_headers.get('content-range', '').startswith(f'bytes {start}-{end}/'):
                            raise ValueError('Unexpected Content-Range.')
                        check_grib_headers(response_headers, task)
                        content = response.read(end - start + 2)
                break
            except urllib.error.HTTPError as exc:
                if exc.code not in [429, 500, 502, 503, 504] or attempt == 3:
                    raise
                time.sleep(2 ** attempt)
            except (urllib.error.URLError, TimeoutError):
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)
        if kind != 'index':
            if len(content) != end - start + 1 or not content.startswith(b'GRIB') or not content.endswith(b'7777'):
                raise ValueError('Incomplete GRIB response.')
            if content[7] != 2 or int.from_bytes(content[8:16], 'big') != len(content):
                raise ValueError('Invalid GRIB2 message length.')
        else:
            if not any(line.split(':', 1)[0].isdigit() for line in content.decode('utf-8').splitlines()):
                raise ValueError('Invalid GRIB index.')
        path.parent.mkdir(parents=True, exist_ok=True)
        meta = dict(url=url, range=headers.get('Range'), headers=response_headers,
                    sha256=hashlib.sha256(content).hexdigest(), retrieved_at_utc=utc_now())
        temporary = path.with_suffix(path.suffix + '.part')
        temporary.write_bytes(content)
        dump_json(meta_path, meta)
        if path.exists():
            raise RuntimeError('A raw file appeared during download; not overwritten.')
        temporary.replace(path)
    if kind != 'index':
        check_grib_headers(meta['headers'], task)
    meta = dict(meta, raw_file=path.relative_to(root).as_posix())
    return content, meta


class NeedObjectSize(ValueError):
    """The selected GRIB message is the last index record, so the object length is required."""


def grib_content_length(url):
    """HEAD the global object. Used only when the selected message is the last index record."""
    headers = {'User-Agent': 'BSML-GFS-dataset-collector/1.0', 'Accept-Encoding': 'identity'}
    request = urllib.request.Request(url, headers=headers, method='HEAD')
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                if response.status != 200:
                    raise RuntimeError(f'Unexpected HEAD status {response.status}')
                length = response.headers.get('Content-Length')
                if length is None or not str(length).isdigit():
                    raise ValueError('Missing GRIB Content-Length.')
                return int(length)
        except urllib.error.HTTPError as exc:
            if exc.code not in [429, 500, 502, 503, 504] or attempt == 3:
                raise
            time.sleep(2 ** attempt)
        except (urllib.error.URLError, TimeoutError):
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)


def select_fields(index, task, total_size=None):
    records = []
    for line in index.decode('utf-8').splitlines():
        parts = line.split(':')
        if len(parts) >= 6 and parts[0].isdigit() and parts[1].isdigit():
            records.append(dict(offset=int(parts[1]), parameter=parts[3], level=parts[4], step=parts[5], line=line))
    selected = {}
    for variable, (parameter, level, units, short_name) in FIELDS.items():
        found = [(i, r) for i, r in enumerate(records)
                 if r['parameter'] == parameter and r['level'] == level and r['step'] == f"{task['lead_hours']} hour fcst"]
        if len(found) != 1:
            raise ValueError(f'{variable}: expected exactly one instantaneous field, found {len(found)}')
        i, record = found[0]
        later = [r['offset'] for r in records[i + 1:] if r['offset'] > record['offset']]
        if later:
            end = later[0] - 1
        elif total_size is None:
            raise NeedObjectSize(variable)
        else:
            end = int(total_size) - 1
            if end < record['offset']:
                raise ValueError(f'{variable}: object size does not cover the index offset.')
        selected[variable] = dict(start=record['offset'], end=end, index_line=record['line'])
    return selected


def checkpoint_path(root, task):
    return root / 'data/raw/gfs_forecast/point_records' / (task['key'] + '.json')


def same_forecast_request(old_task, task):
    return all(old_task.get(field) == task[field] for field in REQUEST_IDENTITY)


def archive_checkpoint(path):
    """Keep a failed extraction. The GRIB byte ranges beside it are not deleted."""
    path.rename(path.with_name(path.stem + '.previous_' + str(time.time_ns()) + '.json'))


def reuse_checkpoint(root, task):
    """Return a complete checkpoint, migrating a valid pre-10:00 extraction in place.

    A checkpoint with errors, a missing variable, or an archive time after 10:00 is
    renamed and left for a new attempt. Valid GRIB files are not moved or rewritten.
    """
    path = checkpoint_path(root, task)
    if not path.exists():
        return None
    state = json.loads(path.read_text(encoding='utf-8'))
    old_task = state.get('task') or {}
    if not same_forecast_request(old_task, task):
        raise ValueError(f'Checkpoint belongs to a different forecast request: {path.name}')
    if state.get('policy') not in (POLICY, OLD_POLICY):
        raise ValueError(f"Checkpoint policy mismatch: {state.get('policy')}")
    complete = not state.get('errors') and set(state.get('fields', {})) == set(FIELDS)
    if not complete:
        archive_checkpoint(path)
        return None
    try:
        for field in state['fields'].values():
            check_grib_headers(field['source']['headers'], task)
    except ValueError:
        archive_checkpoint(path)
        return None
    if state.get('policy') != POLICY or old_task != task:
        state = dict(state, policy=POLICY, task=task)
        dump_json(path, state)
    return state


def fetch_hour(root, task):
    state = reuse_checkpoint(root, task)
    if state is not None:
        return task, state, None
    data, errors = {}, {}
    try:
        index, index_meta = fetch(root, task, 'index')
        try:
            selected = select_fields(index, task)
        except NeedObjectSize:
            selected = select_fields(index, task, grib_content_length(task['url']))
    except Exception as exc:
        if isinstance(exc, urllib.error.HTTPError) and exc.code in [401, 403]:
            raise RuntimeError('Archive access denied. Stop and inspect access before continuing.') from exc
        return task, None, {variable: f'{type(exc).__name__}: {exc}' for variable in FIELDS}
    for variable, choice in selected.items():
        try:
            body, meta = fetch(root, task, variable, choice['start'], choice['end'])
            meta['index_line'] = choice['index_line']
            meta['index_sha256'] = index_meta['sha256']
            data[variable] = (body, meta)
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code in [401, 403]:
                raise RuntimeError('Archive access denied. Stop and inspect access before continuing.') from exc
            errors[variable] = f'{type(exc).__name__}: {exc}'
    if data:
        try:
            same_object_version([meta for _, meta in data.values()])
        except ValueError:
            return task, None, {variable: 'Global GRIB object version changed across field requests.' for variable in FIELDS}
    return task, data, errors


def point_value(point, key):
    return point[key] if isinstance(point, dict) else getattr(point, key)


def decode_field(body, meta, task, variable):
    from eccodes import codes_get, codes_new_from_message, codes_release, codes_grib_find_nearest
    handle = codes_new_from_message(body)
    try:
        unit = str(codes_get(handle, 'units')).strip()
        if unit != FIELDS[variable][2] or str(codes_get(handle, 'shortName')) != FIELDS[variable][3]:
            raise ValueError('Wrong variable or unit in decoded message.')
        run = datetime.strptime(f"{int(codes_get(handle, 'dataDate'))}{int(codes_get(handle, 'dataTime')):04d}", '%Y%m%d%H%M').replace(tzinfo=timezone.utc)
        valid = datetime.strptime(f"{int(codes_get(handle, 'validityDate'))}{int(codes_get(handle, 'validityTime')):04d}", '%Y%m%d%H%M').replace(tzinfo=timezone.utc)
        if iso(run) != task['run_time_utc'] or iso(valid) != task['target_time_utc']:
            raise ValueError('Decoded run/target does not match the requested hour.')
        if str(codes_get(handle, 'stepType')) != 'instant':
            raise ValueError('Averaged field rejected.')
        missing = float(codes_get(handle, 'missingValue'))
        points = {}
        for city, (latitude, longitude) in CITIES.items():
            point = codes_grib_find_nearest(handle, latitude, longitude, is_lsm=False, npoints=1)[0]
            native = float(point_value(point, 'value'))
            if not math.isfinite(native) or native == missing:
                native = None
            points[city] = dict(source_value=native, source_unit=unit,
                                grid_latitude=float(point_value(point, 'lat')),
                                grid_longitude=float(point_value(point, 'lon')),
                                distance_km=float(point_value(point, 'distance')))
        return dict(points=points, source=meta)
    finally:
        codes_release(handle)


def write_hour(root, task, data, errors):
    # ecCodes decoding is serial; only independent HTTP transfers use threads.
    state = dict(policy=POLICY, task=task, fields={}, errors=dict(errors or {}))
    for variable, (body, meta) in (data or {}).items():
        try:
            state['fields'][variable] = decode_field(body, meta, task, variable)
        except Exception as exc:
            state['errors'][variable] = f'{type(exc).__name__}: {exc}'
    path = root / 'data/raw/gfs_forecast/point_records' / (task['key'] + '.json')
    dump_json(path, state)
    return state


def states_to_table(states):
    rows, errors = [], []
    for state in states:
        task = state['task']
        archive_times = [archive_stamp(v['source']['headers']) for v in state['fields'].values()]
        archive_time = iso(max(archive_times)) if archive_times else None
        before_0630, by_1000 = eligibility(max(archive_times), task) if archive_times else (False, False)
        for city in CITIES:
            row = dict(issue_time_utc=task['run_time_utc'], target_time_utc=task['target_time_utc'],
                       city=city, model='gfs_global_0p25', run_time_utc=task['run_time_utc'],
                       cutoff_time_utc=task['cutoff_time_utc'], lead_hours=task['lead_hours'],
                       archive_last_modified_utc=archive_time)
            for variable in FIELDS:
                point = state['fields'].get(variable, {}).get('points', {}).get(city, {})
                value = point.get('source_value')
                row[variable] = value - 273.15 if value is not None and variable == 'temp_c' else value
            row['available_by_0630'] = before_0630
            row['available_by_1000'] = by_1000
            rows.append(row)
        for variable, error in state['errors'].items():
            errors.append(dict(target_time_utc=task['target_time_utc'], variable=variable, affected_cities=6, cause=error))
    frame = pd.DataFrame(rows).sort_values(['target_time_utc', 'city']).reset_index(drop=True)
    if frame.duplicated(['issue_time_utc', 'target_time_utc', 'city', 'model']).any():
        raise ValueError('Duplicate forecast key.')
    return frame, pd.DataFrame(errors, columns=['target_time_utc', 'variable', 'affected_cities', 'cause'])


def is_true(value):
    if isinstance(value, str):
        return value.strip().lower() == 'true'
    try:
        if pd.isna(value):
            return False
    except TypeError:
        return False
    return bool(value is True or value == True)


def coverage_summary(frame):
    """Hour and local-day coverage for the recorded 06:30 flag and the primary 10:00 flag."""
    empty = dict(hours=0, hours_eligible_0630=0, hours_eligible_1000=0, hours_complete_0630=0,
                 hours_complete_1000=0, local_days=0, local_days_complete_0630=0, local_days_complete_1000=0)
    if frame is None or frame.empty:
        return empty
    hours = []
    for target, part in frame.groupby('target_time_utc', sort=True):
        local_day = pd.Timestamp(target).tz_convert(ROME).strftime('%Y-%m-%d')
        present = bool(part[list(FIELDS)].notna().to_numpy().all()) and len(part) == len(CITIES)
        by_0630 = is_true(part['available_by_0630'].iloc[0])
        by_1000 = is_true(part['available_by_1000'].iloc[0])
        hours.append(dict(local_day=local_day, by_0630=by_0630, by_1000=by_1000,
                          complete_0630=present and by_0630, complete_1000=present and by_1000))
    hour_frame = pd.DataFrame(hours)
    day_0630 = day_1000 = 0
    for _, part in hour_frame.groupby('local_day'):
        day_0630 += int(bool(part['complete_0630'].all()))
        day_1000 += int(bool(part['complete_1000'].all()))
    return dict(hours=int(len(hour_frame)),
                hours_eligible_0630=int(hour_frame['by_0630'].sum()),
                hours_eligible_1000=int(hour_frame['by_1000'].sum()),
                hours_complete_0630=int(hour_frame['complete_0630'].sum()),
                hours_complete_1000=int(hour_frame['complete_1000'].sum()),
                local_days=int(hour_frame['local_day'].nunique()),
                local_days_complete_0630=int(day_0630),
                local_days_complete_1000=int(day_1000))


def format_coverage(summary):
    return (f"10:00 complete hours {summary['hours_complete_1000']}/{summary['hours']} "
            f"(eligible {summary['hours_eligible_1000']}), "
            f"complete local days {summary['local_days_complete_1000']}/{summary['local_days']}; "
            f"06:30 complete hours {summary['hours_complete_0630']}/{summary['hours']} "
            f"(eligible {summary['hours_eligible_0630']}), "
            f"complete local days {summary['local_days_complete_0630']}/{summary['local_days']}")


def wide_temperature(frame):
    """One row per target hour and the six temp_fc_*_c columns named in split_config."""
    repo = Path(__file__).resolve().parents[1]
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))
    from split_config import FORECAST_TEMP_COLUMNS
    wide = frame.pivot(index='target_time_utc', columns='city', values='temp_c')
    wide = wide.rename(columns={city: f'temp_fc_{city}_c' for city in wide.columns})
    missing = [column for column in FORECAST_TEMP_COLUMNS if column not in wide.columns]
    if missing:
        raise ValueError(f'Wide temperature export is missing {missing}')
    out = wide.reset_index().rename(columns={'target_time_utc': 'timestamp_utc'})
    return out[['timestamp_utc', *FORECAST_TEMP_COLUMNS]]


def output_names(full):
    long_name = 'weather_forecast_clean.csv' if full else 'weather_forecast_partial.csv'
    wide_name = 'weather_forecast_gfs.csv' if full else 'weather_forecast_gfs_partial.csv'
    return long_name, wide_name


def export_table(frame, errors, folder):
    folder.mkdir(parents=True, exist_ok=True)
    frame.to_csv(folder / 'weather_forecast_clean.csv', index=False, na_rep='')
    errors.to_csv(folder / 'source_errors.csv', index=False)
    missing = []
    flagged = []
    for city in CITIES:
        part = frame.loc[frame.city == city]
        for variable in FIELDS:
            values = pd.to_numeric(part[variable], errors='raise')
            missing.append(dict(city=city, column=variable, expected_hours=len(part),
                                missing_count=int(values.isna().sum()), missing_pct=round(100 * values.isna().mean(), 6)))
            low, high = (-50, 60) if variable == 'temp_c' else (0, 100)
            for i in part.index[values.notna() & ~values.between(low, high)]:
                flagged.append(dict(target_time_utc=part.loc[i, 'target_time_utc'], city=city,
                                    variable=variable, value=float(part.loc[i, variable]), action='flagged; retained'))
    pd.DataFrame(missing).to_csv(folder / 'missing_values_report.csv', index=False)
    pd.DataFrame(flagged, columns=['target_time_utc', 'city', 'variable', 'value', 'action']).to_csv(folder / 'flagged_values.csv', index=False)
    return int(frame[list(FIELDS)].isna().sum().sum()), len(flagged)


def collection_config(start, end):
    # JSON normalises coordinate tuples to lists.
    config = dict(start_date=start, end_date=end, policy=POLICY, cities=CITIES,
                  fields={name: list(value) for name, value in FIELDS.items()})
    return json.loads(json.dumps(config))


def ensure_config(root, config):
    config_path = root / 'collection_config.json'
    if not config_path.exists():
        if any((root / name).exists() for name in ('progress', 'reports', 'data')):
            raise ValueError('Output folder already contains data without matching configuration.')
        dump_json(config_path, config)
        return
    stored = json.loads(config_path.read_text(encoding='utf-8'))
    if stored == config:
        return
    upgraded = dict(stored, policy=POLICY)
    if stored.get('policy') == OLD_POLICY and upgraded == config:
        dump_json(config_path, config)
        return
    raise ValueError('Different interval or policy in this output folder. Use a separate folder.')


def progress_state(path):
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding='utf-8'))


def month_is_verified(path):
    state = progress_state(path)
    return state.get('verified') is True and state.get('policy') == POLICY


def months_due(root, months, retry_month, months_per_run):
    if retry_month:
        chosen = [retry_month]
    else:
        verified = {month for month in months if month_is_verified(root / 'progress' / (month + '.json'))}
        chosen = [month for month in months if month not in verified][:months_per_run]
    if any(month not in months for month in chosen):
        raise ValueError('Requested retry month is outside the configured period.')
    return chosen


def require_free_space(root, min_free_bytes):
    if shutil.disk_usage(root).free < min_free_bytes:
        raise RuntimeError('Less than 3 GB free: preserve originals and free space before starting another month.')


def collect_batch(root, start, end, months_per_run=1, retry_month=None, workers=4, min_free_bytes=MIN_FREE_BYTES):
    if not start or not end:
        raise ValueError('start and end are required inclusive Europe/Rome dates.')
    if months_per_run < 1:
        raise ValueError('months_per_run must be positive.')
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    config = collection_config(start, end)
    ensure_config(root, config)
    require_free_space(root, min_free_bytes)
    all_tasks = tasks_between(start, end)
    months = sorted({task['month'] for task in all_tasks})
    reports = root / 'reports/weather_forecast'
    reports.mkdir(parents=True, exist_ok=True)
    chosen = months_due(root, months, retry_month, months_per_run)
    for month in chosen:
        require_free_space(root, min_free_bytes)
        selected = [task for task in all_tasks if task['month'] == month]
        print(f'Month {month}: {len(selected)} target hours, {len(selected) * 6} city rows', flush=True)
        states = []
        iterator = iter(selected)
        # Bounded prefetch avoids keeping an entire month of binary fields in RAM.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = {}
            def schedule():
                try:
                    task = next(iterator)
                except StopIteration:
                    return False
                pending[pool.submit(fetch_hour, root, task)] = task
                return True
            for _ in range(workers * 2):
                if not schedule():
                    break
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    pending.pop(future)
                    task, data, errors = future.result()
                    if errors is None and isinstance(data, dict) and 'policy' in data:
                        state = data
                    else:
                        state = write_hour(root, task, data, errors)
                    states.append(state)
                    if len(states) % 24 == 0 or len(states) == len(selected):
                        print(f'{month}: {len(states)}/{len(selected)} hours checked', flush=True)
                    schedule()
        frame, error_table = states_to_table(states)
        assert len(frame) == len(selected) * 6
        folder = reports / 'months' / month
        missing, flagged = export_table(frame, error_table, folder)
        summary = coverage_summary(frame)
        verified = (len(error_table) == 0 and missing == 0 and summary['hours'] == len(selected)
                    and summary['hours_complete_1000'] == summary['hours'])
        dump_json(root / 'progress' / (month + '.json'),
                  dict(month=month, processed=True, verified=verified, complete=verified,
                       source_errors=len(error_table), checked_at_utc=utc_now(), hours=len(selected),
                       city_rows=len(frame), missing_cells=missing, flagged_values=flagged, policy=POLICY,
                       coverage=summary))
        print(f'{month}: saved; verified={verified}; source errors={len(error_table)}, '
              f'missing cells={missing}, flagged={flagged}', flush=True)
        print(f'{month}: {format_coverage(summary)}', flush=True)
    processed = [m for m in months if progress_state(root / 'progress' / (m + '.json')).get('processed') is True]
    verified_months = [m for m in months if month_is_verified(root / 'progress' / (m + '.json'))]
    if not processed:
        raise RuntimeError('No month has been processed.')
    combined = pd.concat([pd.read_csv(reports / 'months' / m / 'weather_forecast_clean.csv') for m in processed], ignore_index=True)
    combined = combined.sort_values(['target_time_utc', 'city']).reset_index(drop=True)
    full = len(verified_months) == len(months)
    long_name, wide_name = output_names(full)
    output = root / 'data/processed' / long_name
    output.parent.mkdir(parents=True, exist_ok=True)
    combined.to_csv(output, index=False, na_rep='')
    wide_temperature(combined).to_csv(root / 'data/processed' / wide_name, index=False, na_rep='')
    assert not combined.duplicated(['issue_time_utc', 'target_time_utc', 'city', 'model']).any()
    if full:
        assert len(combined) == len(all_tasks) * 6
    missing_report = []
    for city in CITIES:
        part = combined.loc[combined.city == city]
        for variable in FIELDS:
            missing_report.append(dict(city=city, column=variable, expected_hours=len(part),
                                       missing_count=int(part[variable].isna().sum()),
                                       missing_pct=round(float(part[variable].isna().mean()) * 100, 6)))
    pd.DataFrame(missing_report).to_csv(reports / 'missing_values_report.csv', index=False)
    dictionary = [dict(column='issue_time_utc', meaning='Nominal GFS model-run initialisation; not official publication time', unit='UTC'),
                  dict(column='target_time_utc', meaning='Forecast valid time', unit='UTC'),
                  dict(column='city', meaning='Requested Italian city', unit=''),
                  dict(column='temp_c', meaning='Forecast 2-metre temperature', unit='Celsius'),
                  dict(column='humidity_pct', meaning='Forecast 2-metre relative humidity', unit='percent'),
                  dict(column='cloud_cover_pct', meaning='Forecast instantaneous total cloud cover', unit='percent'),
                  dict(column='model', meaning='GFS global forecast product on the 0.25-degree grid', unit=''),
                  dict(column='run_time_utc', meaning='Nominal GFS model-run initialisation', unit='UTC'),
                  dict(column='lead_hours', meaning='Hours between model initialisation and forecast valid time', unit='hours'),
                  dict(column='archive_last_modified_utc', meaning='Latest S3 object modification among successfully extracted fields; conservative archive evidence, not first official publication', unit='UTC'),
                  dict(column='cutoff_time_utc', meaning='Primary cutoff: 10:00 Europe/Rome on the calendar day before the target local date', unit='UTC'),
                  dict(column='available_by_0630', meaning='True when archive Last-Modified is strictly before 06:30 Europe/Rome on D-1. False does not remove the forecast.', unit=''),
                  dict(column='available_by_1000', meaning='True when archive Last-Modified is at or before 10:00 Europe/Rome on D-1. This is the retention rule.', unit='')]
    pd.DataFrame(dictionary).to_csv(reports / 'data_dictionary.csv', index=False)
    summary = coverage_summary(combined)
    dump_json(reports / 'cutoff_coverage.json', summary)
    dump_json(reports / 'dataset_metadata.json', dict(policy=POLICY, source_kind='operational_model_forecast',
              model='gfs_global_0p25', start_date=start, end_date=end, timezone='Europe/Rome dates, UTC timestamps',
              cutoff_rule=CUTOFF_RULE,
              issue_time_definition='nominal model-run initialisation time; not official public release time',
              availability_evidence='S3 Last-Modified of the archived GRIB object, retained at or before 10:00 Europe/Rome; not first publication time',
              processed_months=processed, verified_months=verified_months, expected_months=months,
              full_period_verified=full, full_period_checked=full,
              month_status='verified requires no source errors, no missing weather cells, and every hour available at or before 10:00. A processed month is exported and is collected again until it is verified.',
              coverage=summary, long_csv=output.name, wide_temperature_csv=wide_name,
              rows=len(combined), missing_weather_cells=int(combined[list(FIELDS)].isna().sum().sum()),
              raw_grib_preserved=None, raw_grib_preservation_status='not audited by collection completion; verify originals separately', raw_point_records_are_extractions=True,
              interpolation=False, imputation=False, includes_era5=False, created_at_utc=utc_now()))
    print(f'Progress: processed {len(processed)}/{len(months)}, verified {len(verified_months)}/{len(months)}; {output}', flush=True)
    print(format_coverage(summary), flush=True)
    return combined, verified_months, full


def export_compact(root):
    """Export results/provenance, not the much larger original GRIB archive."""
    root = Path(root).resolve()
    archive = root / 'gfs00_0630_progress.zip'
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as bundle:
        for directory in ['data/processed', 'reports/weather_forecast', 'progress', 'data/raw/gfs_forecast/point_records']:
            for path in sorted((root / directory).rglob('*')):
                if path.is_file():
                    bundle.write(path, path.relative_to(root))
        if (root / 'collection_config.json').exists():
            bundle.write(root / 'collection_config.json', 'collection_config.json')
    return archive


def build_parser():
    import argparse
    parser = argparse.ArgumentParser(description='Collect archived GFS 00 UTC forecast fields for inclusive Europe/Rome dates.')
    parser.add_argument('--collect', action='store_true', help='Explicitly enable network collection.')
    parser.add_argument('--root', type=Path, help='Persistent collection folder with enough disk space; separate from the delivered analysis files.')
    parser.add_argument('--start', help='Inclusive Europe/Rome start date, YYYY-MM-DD. Required with --collect.')
    parser.add_argument('--end', help='Inclusive Europe/Rome end date, YYYY-MM-DD. Required with --collect.')
    parser.add_argument('--month', help='Optional specific local month, YYYY-MM, including a month already verified.')
    parser.add_argument('--months', type=int, default=1, help='How many unverified local months to collect this run.')
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--export-compact', action='store_true')
    return parser


def validate_collection_args(args, parser):
    if args.root is None:
        parser.error('--collect requires --root pointing to a persistent collection folder.')
    if not args.start or not args.end:
        parser.error('--collect requires --start and --end as inclusive Europe/Rome dates YYYY-MM-DD.')
    if args.workers < 1:
        parser.error('--workers must be positive.')
    if args.months < 1:
        parser.error('--months must be positive.')


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.collect:
        parser.print_help()
        return
    validate_collection_args(args, parser)
    try:
        import eccodes
    except ImportError as exc:
        raise SystemExit('Install the optional collection dependency eccodes before collecting GRIB data.') from exc
    frame, verified, full = collect_batch(args.root, args.start, args.end, args.months, args.month, args.workers)
    print('Verified months:', len(verified))
    print('Available city-hour rows:', len(frame))
    print('Full period verified:', full)
    print(format_coverage(coverage_summary(frame)))
    missing = int(frame[list(FIELDS)].isna().sum().sum())
    print('Missing weather cells:', missing)
    if missing:
        print('Inspect reports/weather_forecast/months/<YYYY-MM>/source_errors.csv and missing_values_report.csv.')
    if args.export_compact:
        print('Compact archive:', export_compact(args.root))


if __name__ == '__main__':
    main()
