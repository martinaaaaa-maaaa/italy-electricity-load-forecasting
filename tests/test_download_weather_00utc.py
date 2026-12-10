"""Offline tests for the GFS 00 UTC collector. No archive requests."""
import contextlib
import hashlib
import io
import json
import sys
import unittest
import urllib.error
import urllib.request
from datetime import timedelta
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT))

import download_weather_00utc as gfs
from split_config import FORECAST_TEMP_COLUMNS


def http_error(code):
    return urllib.error.HTTPError('https://example.test', code, 'status', Message(), io.BytesIO())


def stamp_headers(modified, etag='"0123456789abcdef0123456789abcdef-3"'):
    return {'etag': etag, 'last-modified': modified}


def extraction(task, modified, temp=280.15, humidity=40, cloud=5, errors=None, missing_city=None):
    headers = stamp_headers(modified)
    values = {'temp_c': temp, 'humidity_pct': humidity, 'cloud_cover_pct': cloud}
    fields = {}
    for variable, value in values.items():
        points = {}
        for city in gfs.CITIES:
            city_value = None if city == missing_city else value
            points[city] = {'source_value': city_value}
        fields[variable] = {'points': points, 'source': {'headers': headers}}
    return {'policy': gfs.OLD_POLICY, 'task': task, 'fields': fields, 'errors': dict(errors or {})}


def legacy_task(task):
    old = {field: task[field] for field in gfs.REQUEST_IDENTITY}
    old['cutoff_time_utc'] = task['cutoff_0630_utc']
    old['month'] = pd.Timestamp(task['target_time_utc']).strftime('%Y-%m')
    return old


class DateBounds(unittest.TestCase):
    def test_local_days_dst_and_leads(self):
        winter = gfs.tasks_between('2024-01-15', '2024-01-15')
        spring = gfs.tasks_between('2024-03-31', '2024-03-31')
        summer = gfs.tasks_between('2024-07-15', '2024-07-15')
        autumn = gfs.tasks_between('2024-10-27', '2024-10-27')
        self.assertEqual([len(winter), len(spring), len(summer), len(autumn)], [24, 23, 24, 25])
        for tasks, low, high, run, cutoff_0630, cutoff_1000 in (
            (winter, 23, 46, '2024-01-14T00:00:00Z', '2024-01-14T05:30:00Z', '2024-01-14T09:00:00Z'),
            (spring, 23, 45, '2024-03-30T00:00:00Z', '2024-03-30T05:30:00Z', '2024-03-30T09:00:00Z'),
            (summer, 22, 45, '2024-07-14T00:00:00Z', '2024-07-14T04:30:00Z', '2024-07-14T08:00:00Z'),
            (autumn, 22, 46, '2024-10-26T00:00:00Z', '2024-10-26T04:30:00Z', '2024-10-26T08:00:00Z'),
        ):
            leads = [task['lead_hours'] for task in tasks]
            self.assertEqual((min(leads), max(leads)), (low, high))
            self.assertEqual({task['run_time_utc'] for task in tasks}, {run})
            self.assertEqual({task['cutoff_0630_utc'] for task in tasks}, {cutoff_0630})
            self.assertEqual({task['cutoff_1000_utc'] for task in tasks}, {cutoff_1000})
            self.assertTrue(all('/00/atmos/gfs.t00z.pgrb2.0p25.f' in task['url'] for task in tasks))
            self.assertEqual(len({task['url'] for task in tasks}), len(tasks))

    def test_inclusive_rome_bounds_do_not_share_or_skip_hours(self):
        first = gfs.tasks_between('2024-01-01', '2024-01-01')
        second = gfs.tasks_between('2024-01-02', '2024-01-02')
        self.assertEqual(first[0]['target_time_utc'], '2023-12-31T23:00:00Z')
        self.assertEqual(first[-1]['target_time_utc'], '2024-01-01T22:00:00Z')
        self.assertEqual(first[0]['month'], '2024-01')
        self.assertEqual(pd.Timestamp(second[0]['target_time_utc']) - pd.Timestamp(first[-1]['target_time_utc']),
                         pd.Timedelta(hours=1))
        self.assertTrue({task['target_time_utc'] for task in first}.isdisjoint(
            task['target_time_utc'] for task in second))

    def test_dates_must_be_explicit_local_dates(self):
        with self.assertRaises(ValueError):
            gfs.tasks_between('2024-01-02', '2024-01-01')
        with self.assertRaises(ValueError):
            gfs.tasks_between('2024-01-01T01:00:00', '2024-01-02')
        parser = gfs.build_parser()
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                gfs.validate_collection_args(parser.parse_args(['--collect', '--root', 'outside']), parser)
        args = parser.parse_args(['--collect', '--root', 'outside', '--start', '2024-01-01',
                                   '--end', '2024-01-31', '--months', '3'])
        gfs.validate_collection_args(args, parser)
        self.assertEqual(args.months, 3)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(gfs.main([]))


class CutoffAndEtag(unittest.TestCase):
    def setUp(self):
        self.task = gfs.tasks_between('2024-01-15', '2024-01-15')[0]

    def test_1000_retains_and_0630_is_only_a_flag(self):
        early = 'Sun, 14 Jan 2024 04:00:00 GMT'
        at_0630 = 'Sun, 14 Jan 2024 05:30:00 GMT'
        between = 'Sun, 14 Jan 2024 07:00:00 GMT'
        at_1000 = 'Sun, 14 Jan 2024 09:00:00 GMT'
        gfs.check_grib_headers(stamp_headers(early), self.task)
        gfs.check_grib_headers(stamp_headers(at_0630), self.task)
        gfs.check_grib_headers(stamp_headers(between), self.task)
        gfs.check_grib_headers(stamp_headers(at_1000), self.task)
        self.assertEqual(gfs.eligibility(gfs.archive_stamp(stamp_headers(early)), self.task), (True, True))
        self.assertEqual(gfs.eligibility(gfs.archive_stamp(stamp_headers(at_0630)), self.task), (False, True))
        self.assertEqual(gfs.eligibility(gfs.archive_stamp(stamp_headers(between)), self.task), (False, True))
        self.assertEqual(gfs.eligibility(gfs.archive_stamp(stamp_headers(at_1000)), self.task), (False, True))
        with self.assertRaises(ValueError):
            gfs.check_grib_headers(stamp_headers('Sun, 14 Jan 2024 09:00:01 GMT'), self.task)
        with self.assertRaises(ValueError):
            gfs.check_grib_headers(stamp_headers('Sat, 13 Jan 2024 23:59:59 GMT'), self.task)

    def test_flags_keep_the_forecast_between_the_cutoffs(self):
        state = extraction(self.task, 'Sun, 14 Jan 2024 07:00:00 GMT')
        state['task'] = self.task
        state['policy'] = gfs.POLICY
        frame, errors = gfs.states_to_table([state])
        self.assertTrue(errors.empty)
        self.assertEqual(set(frame['available_by_0630']), {False})
        self.assertEqual(set(frame['available_by_1000']), {True})
        self.assertTrue((frame['temp_c'] - 7).abs().max() < 1e-9)
        summary = gfs.coverage_summary(frame)
        self.assertEqual(summary['hours_complete_1000'], 1)
        self.assertEqual(summary['hours_complete_0630'], 0)

    def test_multipart_etag_and_version_consistency(self):
        digest = '0123456789abcdef0123456789abcdef'
        for raw in (digest, f'"{digest}"', f'W/"{digest}"', f'"{digest}-5"', f'W/"{digest}-12"'):
            self.assertTrue(gfs.ETAG_PATTERN.fullmatch(gfs.normalize_etag(raw)))
            gfs.require_etag({'etag': raw})
        for raw in ('', 'W/""', f'{digest}-', 'not-an-etag', f'{digest}-a'):
            with self.assertRaises(ValueError):
                gfs.require_etag({'etag': raw})
        headers = {'etag': f'W/"{digest}-5"', 'last-modified': 'Sun, 14 Jan 2024 04:00:00 GMT'}
        gfs.check_grib_headers(headers, self.task)
        quoted = {'headers': {'etag': f'"{digest}-5"'}}
        weak = {'headers': {'etag': f'W/"{digest}-5"'}}
        self.assertEqual(gfs.same_object_version([quoted, weak]), f'{digest}-5')
        other = {'headers': {'etag': f'"{digest}-6"'}}
        with self.assertRaises(ValueError):
            gfs.same_object_version([quoted, other])


class IndexRange(unittest.TestCase):
    def test_last_record_uses_object_size_and_ignores_average(self):
        task = {'lead_hours': 24}
        index = '\n'.join([
            '1:0:d=20240114:TMP:2 m above ground:24 hour fcst:',
            '2:50:d=20240114:TMP:2 m above ground:24 hour ave fcst:',
            '3:100:d=20240114:RH:2 m above ground:24 hour fcst:',
            '4:200:d=20240114:TCDC:entire atmosphere:24 hour fcst:',
        ]).encode()
        with self.assertRaises(gfs.NeedObjectSize):
            gfs.select_fields(index, task)
        selected = gfs.select_fields(index, task, total_size=1000)
        self.assertEqual(selected['temp_c']['start'], 0)
        self.assertEqual(selected['temp_c']['end'], 49)
        self.assertNotIn('ave fcst', selected['temp_c']['index_line'])
        self.assertEqual(selected['humidity_pct']['end'], 199)
        self.assertEqual(selected['cloud_cover_pct']['end'], 999)
        with self.assertRaises(ValueError):
            gfs.select_fields(index, task, total_size=100)

    def test_head_reads_content_length_without_the_body(self):
        class Response:
            status = 200
            headers = {'Content-Length': '4321'}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n=-1):
                raise AssertionError('HEAD read the GRIB body')

        def opener(request, timeout=60):
            self.assertEqual(request.get_method(), 'HEAD')
            return Response()

        with mock.patch.object(urllib.request, 'urlopen', opener):
            self.assertEqual(gfs.grib_content_length('https://example.test/grib'), 4321)

        calls = []

        def failing(request, timeout=60):
            calls.append(request.get_method())
            raise http_error(404)

        with mock.patch.object(urllib.request, 'urlopen', failing):
            with self.assertRaises(urllib.error.HTTPError):
                gfs.grib_content_length('https://example.test/missing')
        self.assertEqual(calls, ['HEAD'])


class CacheAndMonths(unittest.TestCase):
    def test_cached_valid_grib_is_reused_and_a_partial_file_is_not(self):
        task = gfs.tasks_between('2024-01-15', '2024-01-15')[0]
        with TemporaryDirectory() as folder:
            root = Path(folder)
            content = b'cached-grib-bytes'
            path = root / 'data/raw/gfs_forecast/grib' / (task['key'] + '_temp_c.grib2')
            path.parent.mkdir(parents=True)
            path.write_bytes(content)
            meta = dict(url=task['url'], range='bytes=0-16',
                        headers=stamp_headers('Sun, 14 Jan 2024 04:00:00 GMT'),
                        sha256=hashlib.sha256(content).hexdigest())
            gfs.dump_json(path.with_suffix(path.suffix + '.request.json'), meta)
            with mock.patch.object(urllib.request, 'urlopen', side_effect=AssertionError('network')):
                loaded, loaded_meta = gfs.fetch(root, task, 'temp_c', 0, 16)
            self.assertEqual(loaded, content)
            self.assertEqual(path.read_bytes(), content)
            self.assertEqual(loaded_meta['sha256'], meta['sha256'])
            path.write_bytes(b'different')
            with self.assertRaises(ValueError):
                gfs.fetch(root, task, 'temp_c', 0, 16)
            self.assertEqual(path.read_bytes(), b'different')
            path.unlink()
            partial = path.with_suffix(path.suffix + '.part')
            partial.write_bytes(b'interrupted')

            def reject(request, timeout=60):
                raise http_error(404)

            with mock.patch.object(urllib.request, 'urlopen', reject):
                with self.assertRaises(urllib.error.HTTPError):
                    gfs.fetch(root, task, 'temp_c', 0, 16)
            self.assertEqual(partial.read_bytes(), b'interrupted')
            self.assertFalse(path.exists())

    def test_checkpoint_migration_retries_and_month_status(self):
        task = gfs.tasks_between('2024-01-15', '2024-01-15')[0]
        with TemporaryDirectory() as folder:
            root = Path(folder)
            valid = extraction(legacy_task(task), 'Sun, 14 Jan 2024 04:00:00 GMT')
            gfs.dump_json(gfs.checkpoint_path(root, task), valid)
            migrated = gfs.reuse_checkpoint(root, task)
            self.assertEqual(migrated['policy'], gfs.POLICY)
            self.assertEqual(migrated['task'], task)
            stored = json.loads(gfs.checkpoint_path(root, task).read_text(encoding='utf-8'))
            self.assertEqual(stored['policy'], gfs.POLICY)
            other = gfs.tasks_between('2024-01-15', '2024-01-15')[1]
            failed = extraction(other, 'Sun, 14 Jan 2024 04:00:00 GMT', errors={'temp_c': 'earlier failure'})
            failed['policy'] = gfs.POLICY
            gfs.dump_json(gfs.checkpoint_path(root, other), failed)
            self.assertIsNone(gfs.reuse_checkpoint(root, other))
            self.assertFalse(gfs.checkpoint_path(root, other).exists())
            archived = list(gfs.checkpoint_path(root, other).parent.glob(other['key'] + '.previous_*.json'))
            self.assertEqual(len(archived), 1)
            third = gfs.tasks_between('2024-01-15', '2024-01-15')[2]
            late = extraction(third, 'Sun, 14 Jan 2024 10:00:00 GMT')
            late['policy'] = gfs.POLICY
            gfs.dump_json(gfs.checkpoint_path(root, third), late)
            self.assertIsNone(gfs.reuse_checkpoint(root, third))
            self.assertTrue(list(gfs.checkpoint_path(root, third).parent.glob(third['key'] + '.previous_*.json')))
            gfs.dump_json(root / 'progress' / '2024-01.json',
                          {'complete': True, 'policy': gfs.OLD_POLICY, 'month': '2024-01'})
            gfs.dump_json(root / 'progress' / '2024-02.json',
                          {'processed': True, 'verified': True, 'policy': gfs.POLICY, 'month': '2024-02'})
            self.assertEqual(gfs.months_due(root, ['2024-01', '2024-02', '2024-03'], None, 1), ['2024-01'])
            self.assertEqual(gfs.months_due(root, ['2024-01', '2024-02', '2024-03'], None, 2),
                             ['2024-01', '2024-03'])
            self.assertEqual(gfs.months_due(root, ['2024-01', '2024-02'], '2024-02', 1), ['2024-02'])

    def test_existing_download_is_migrated_without_network(self):
        tasks = gfs.tasks_between('2024-01-01', '2024-01-01')
        with TemporaryDirectory() as folder:
            root = Path(folder)
            config = gfs.collection_config('2024-01-01', '2024-01-01')
            config['policy'] = gfs.OLD_POLICY
            gfs.dump_json(root / 'collection_config.json', config)
            gfs.dump_json(root / 'progress' / '2024-01.json',
                          {'complete': True, 'policy': gfs.OLD_POLICY, 'month': '2024-01'})
            sentinel = None
            for task in tasks:
                gfs.dump_json(gfs.checkpoint_path(root, task),
                              extraction(legacy_task(task), 'Sun, 31 Dec 2023 04:00:00 GMT'))
            sentinel_task = tasks[0]
            sentinel = root / 'data/raw/gfs_forecast/grib' / (sentinel_task['key'] + '_temp_c.grib2')
            sentinel.parent.mkdir(parents=True, exist_ok=True)
            sentinel.write_bytes(b'keep-this-grib')

            def reject(request, timeout=60):
                raise AssertionError('network')

            with mock.patch.object(urllib.request, 'urlopen', reject):
                frame, verified, full = gfs.collect_batch(
                    root, '2024-01-01', '2024-01-01', months_per_run=1, workers=2, min_free_bytes=0)
                again, verified_again, full_again = gfs.collect_batch(
                    root, '2024-01-01', '2024-01-01', months_per_run=1, workers=2, min_free_bytes=0)
            self.assertEqual(sentinel.read_bytes(), b'keep-this-grib')
            self.assertEqual(verified, ['2024-01'])
            self.assertTrue(full and full_again and verified_again == ['2024-01'])
            self.assertEqual(len(frame), 24 * 6)
            self.assertEqual(len(again), len(frame))
            stored = json.loads(gfs.checkpoint_path(root, tasks[0]).read_text(encoding='utf-8'))
            self.assertEqual(stored['policy'], gfs.POLICY)
            self.assertEqual(stored['task']['month'], '2024-01')
            self.assertEqual(json.loads((root / 'collection_config.json').read_text(encoding='utf-8'))['policy'],
                             gfs.POLICY)
            long_path = root / 'data/processed' / 'weather_forecast_clean.csv'
            wide_path = root / 'data/processed' / 'weather_forecast_gfs.csv'
            self.assertTrue(long_path.is_file() and wide_path.is_file())
            wide = pd.read_csv(wide_path)
            self.assertEqual(list(wide.columns), ['timestamp_utc', *FORECAST_TEMP_COLUMNS])
            self.assertEqual(len(wide), 24)
            self.assertEqual(wide['timestamp_utc'].iloc[0], '2023-12-31T23:00:00Z')
            summary = json.loads((root / 'reports/weather_forecast/cutoff_coverage.json').read_text(encoding='utf-8'))
            self.assertEqual(summary['hours_complete_1000'], 24)
            self.assertEqual(summary['local_days_complete_1000'], 1)
            self.assertEqual(summary['hours_complete_0630'], 24)
            self.assertEqual(summary['local_days_complete_0630'], 1)
            with self.assertRaises(ValueError):
                gfs.ensure_config(root, gfs.collection_config('2024-02-01', '2024-02-02'))

    def test_complete_local_day_coverage_fails_when_one_hour_is_missing(self):
        tasks = gfs.tasks_between('2024-03-31', '2024-03-31')
        states = [extraction(task, 'Sat, 30 Mar 2024 04:00:00 GMT') for task in tasks]
        for state, task in zip(states, tasks):
            state['task'] = task
            state['policy'] = gfs.POLICY
        frame, _ = gfs.states_to_table(states)
        summary = gfs.coverage_summary(frame)
        self.assertEqual(summary['hours'], 23)
        self.assertEqual(summary['local_days_complete_1000'], 1)
        self.assertEqual(summary['local_days_complete_0630'], 1)
        broken = extraction(tasks[0], 'Sat, 30 Mar 2024 04:00:00 GMT', missing_city='roma')
        broken['task'] = tasks[0]
        broken['policy'] = gfs.POLICY
        states[0] = broken
        partial, _ = gfs.states_to_table(states)
        partial_summary = gfs.coverage_summary(partial)
        self.assertEqual(partial_summary['hours_complete_1000'], 22)
        self.assertEqual(partial_summary['local_days_complete_1000'], 0)
        self.assertEqual(gfs.output_names(True), ('weather_forecast_clean.csv', 'weather_forecast_gfs.csv'))
        self.assertEqual(gfs.output_names(False)[1], 'weather_forecast_gfs_partial.csv')
        text = Path(gfs.__file__).read_text(encoding='utf-8')
        self.assertNotIn('FORECAST_COVERAGE_VERIFIED', text)


if __name__ == '__main__':
    unittest.main()
