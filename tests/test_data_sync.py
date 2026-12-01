import importlib.util
import json
import os
from datetime import date, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

spec = importlib.util.spec_from_file_location(
    'data_sync', Path(__file__).resolve().parents[1] / 'scripts/sync_data.py')
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


class DataSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo, self.share, self.target = [self.root / p for p in ('producer', 'share', 'receiver')]
        self.symbol = 'cache/kline/sh600000.json'
        self.write(self.symbol, ['2026-11-18'])

    def write(self, relative, dates, prices=None):
        prices = prices or [10 + i for i in range(len(dates))]
        data = {'symbol': Path(relative).stem, 'adjustment': 'qfq',
                'last_updated': dates[-1], 'bar_count': len(dates),
                'bars': [{'date': d, 'open': p, 'high': p + 1, 'low': p - 1,
                          'close': p, 'volume': 100} for d, p in zip(dates, prices)],
                'history_origin': 'preserved_qfq_baseline', 'baseline_date': dates[0]}
        sync.atomic_json(self.repo / relative, data)

    def publish(self, **kwargs):
        return sync.publish(self.repo, self.share, quiet=True, **kwargs)

    def pull(self, **kwargs):
        return sync.pull(self.share, self.target, quiet=True, **kwargs)

    def manifest(self):
        return sync.latest(self.share)[1]

    def assert_files_equal(self):
        for relative, info in self.manifest()['files'].items():
            self.assertEqual((self.repo / relative).read_bytes(), (self.target / relative).read_bytes())
            self.assertEqual(sync.file_hash(self.target / relative), info['sha256'])

    def rewrite_manifest(self, manifest):
        descriptor = sync.read_json(self.share / 'latest.json')
        data = sync.encoded(manifest)
        sync.atomic_bytes(self.share / descriptor['manifest_path'], data)
        descriptor['manifest_sha256'] = sync.digest(data)
        sync.atomic_json(self.share / 'latest.json', descriptor)

    def test_bootstrap_preserves_independent_dates_and_excludes_machine_state(self):
        self.write(sync.EXTRAS[0], ['2026-11-18'])
        self.write(sync.EXTRAS[1], ['2026-10-09'])
        sync.atomic_json(self.repo / 'cache/.local-update/state.json', {'secret_path': 'E:/new_tdx64'})
        sync.atomic_json(self.repo / 'cache/market/unrelated.json', {'ignored': True})
        report = self.publish()
        self.assertEqual(report['files'], 3)
        self.assertEqual(report['compass_date'], '2026-10-09')
        self.assertEqual(self.pull()['written_files'], 3)
        self.assert_files_equal()
        self.assertFalse((self.target / 'cache/.local-update/state.json').exists())
        self.assertTrue((self.share / 'sync_data.py').is_file())
        self.assertTrue((self.share / 'sync-to-local.cmd').is_file())

    def test_unchanged_publication_and_receiver_do_not_rewrite_data(self):
        first = self.publish()
        self.pull()
        before = sync.signature(self.target / self.symbol)
        self.assertEqual(self.publish()['action'], 'unchanged')
        self.assertEqual(first['version'], self.manifest()['version'])
        with mock.patch.object(sync, 'file_hash', side_effect=AssertionError('unexpected full file read')):
            report = self.pull()
        self.assertEqual(report['written_files'], 0)
        self.assertEqual(report['downloaded_bytes'], 0)
        self.assertEqual(sync.signature(self.target / self.symbol), before)
        self.assertEqual(len(list((self.share / 'versions').iterdir())), 1)

    def test_daily_append_transmits_patch_and_reconstructs_exact_source_bytes(self):
        self.publish()
        self.pull()
        self.write(self.symbol, ['2026-11-18', '2026-11-19'])
        report = self.publish()
        self.assertEqual(report['append_files'], 1)
        self.assertEqual(report['appended_rows'], 1)
        self.assertEqual(self.manifest()['operations'][self.symbol]['kind'], 'append')
        self.assertEqual(self.pull()['packages'], 1)
        self.assert_files_equal()

    def test_missing_multiple_versions_merge_each_symbol_once_and_include_new_stock(self):
        self.publish()
        self.pull()
        self.write(self.symbol, ['2026-11-18', '2026-11-19'])
        self.publish()
        self.write(self.symbol, ['2026-11-18', '2026-11-19', '2026-11-20'])
        self.write('cache/kline/sz000001.json', ['2026-11-20'])
        self.publish()
        report = self.pull()
        self.assertEqual(report['written_files'], 2)
        self.assertEqual(report['packages'], 2)
        self.assert_files_equal()

    def test_historical_revision_with_same_last_date_uses_replacement(self):
        self.write(self.symbol, ['2026-11-18', '2026-11-19'])
        self.publish()
        self.pull()
        self.write(self.symbol, ['2026-11-18', '2026-11-19'], [5, 11])
        report = self.publish()
        self.assertEqual(report['replace_files'], 1)
        self.assertEqual(report['append_files'], 0)
        self.pull()
        self.assert_files_equal()

    def test_repair_corrupt_or_missing_file_even_at_current_version(self):
        self.publish()
        self.pull()
        (self.target / self.symbol).write_bytes(b'broken')
        self.assertEqual(self.pull()['written_files'], 1)
        self.assert_files_equal()
        (self.target / self.symbol).unlink()
        self.assertEqual(self.pull()['written_files'], 1)
        self.assert_files_equal()

    def test_verify_detects_same_size_and_same_mtime_damage(self):
        self.publish()
        self.pull()
        dest = self.target / self.symbol
        original_stat = dest.stat()
        dest.write_bytes(dest.read_bytes().replace(b'"close":10', b'"close":90'))
        os.utime(dest, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        self.assertEqual(self.pull(verify=True)['written_files'], 1)
        self.assert_files_equal()

    def test_corrupt_package_is_rejected_before_any_destination_data_write(self):
        self.publish()
        package = self.share / self.manifest()['package']['path']
        data = bytearray(package.read_bytes())
        data[len(data) // 2] ^= 1
        package.write_bytes(data)
        with self.assertRaisesRegex(ValueError, 'checksum'):
            self.pull()
        self.assertFalse((self.target / self.symbol).exists())
        self.assertFalse((self.target / 'cache/.data-sync/state.json').exists())

    def test_manifest_checksum_failure_does_not_apply_data(self):
        self.publish()
        descriptor = sync.read_json(self.share / 'latest.json')
        (self.share / descriptor['manifest_path']).write_text('{}')
        with self.assertRaisesRegex(ValueError, 'Manifest checksum'):
            self.pull()
        self.assertFalse((self.target / self.symbol).exists())

    def test_append_prerequisite_mismatch_is_rejected_before_apply(self):
        self.publish()
        self.pull()
        before = (self.target / self.symbol).read_bytes()
        self.write(self.symbol, ['2026-11-18', '2026-11-19'])
        self.publish()
        manifest = self.manifest()
        manifest['operations'][self.symbol]['before'] = '0' * 64
        self.rewrite_manifest(manifest)
        with self.assertRaisesRegex(ValueError, 'prerequisite'):
            self.pull()
        self.assertEqual((self.target / self.symbol).read_bytes(), before)

    def test_interrupted_multi_file_commit_recovers_without_committing_false_version(self):
        self.write('cache/kline/sz000001.json', ['2026-11-18'])
        self.publish()
        original = sync.os.replace
        committed = []

        def interrupt(src, dest):
            if str(dest).endswith('sz000001.json') and 'receiver' in str(dest):
                raise OSError('simulated interruption')
            if str(dest).endswith('sh600000.json') and 'receiver' in str(dest):
                committed.append(str(dest))
            return original(src, dest)

        with mock.patch.object(sync.os, 'replace', side_effect=interrupt):
            with self.assertRaisesRegex(OSError, 'interruption'):
                self.pull()
        self.assertEqual(len(committed), 1)
        self.assertFalse((self.target / 'cache/.data-sync/state.json').exists())
        self.assertEqual(self.pull()['written_files'], 1)
        self.assert_files_equal()

    def test_path_traversal_and_unexpected_zip_members_are_rejected(self):
        self.publish()
        manifest = self.manifest()
        manifest['operations'][self.symbol]['member'] = '../../escape.json'
        self.rewrite_manifest(manifest)
        with self.assertRaisesRegex(ValueError, 'ZIP member'):
            self.pull()
        self.assertFalse((self.root / 'escape.json').exists())

    def test_unsafe_manifest_path_is_rejected(self):
        self.publish()
        descriptor = sync.read_json(self.share / 'latest.json')
        descriptor['manifest_path'] = '../escape.json'
        sync.atomic_json(self.share / 'latest.json', descriptor)
        with self.assertRaisesRegex(ValueError, 'manifest path'):
            self.pull()

    def test_existing_longer_history_is_preserved_on_first_join(self):
        self.publish()
        data = json.loads((self.repo / self.symbol).read_bytes())
        data['bars'].insert(0, dict(data['bars'][0], date='2026-11-17'))
        data['bar_count'] += 1
        sync.atomic_json(self.target / self.symbol, data)
        before = (self.target / self.symbol).read_bytes()
        with self.assertRaisesRegex(ValueError, 'shorten'):
            self.pull()
        self.assertEqual((self.target / self.symbol).read_bytes(), before)

    def test_source_disappearance_does_not_delete_published_files(self):
        self.publish()
        self.write('cache/kline/sz000001.json', ['2026-11-18'])
        self.publish()
        before = (self.share / 'latest.json').read_bytes()
        (self.repo / self.symbol).unlink()
        with self.assertRaisesRegex(ValueError, 'sources are missing'):
            self.publish()
        self.assertEqual((self.share / 'latest.json').read_bytes(), before)

    def test_publisher_refuses_to_shorten_history(self):
        self.write(self.symbol, ['2026-11-18', '2026-11-19'])
        self.publish()
        before = (self.share / 'latest.json').read_bytes()
        self.write(self.symbol, ['2026-11-19'])
        with self.assertRaisesRegex(ValueError, 'shorten'):
            self.publish()
        self.assertEqual((self.share / 'latest.json').read_bytes(), before)

    def test_invalid_source_does_not_advance_latest(self):
        self.publish()
        before = (self.share / 'latest.json').read_bytes()
        (self.repo / self.symbol).write_bytes(b'{invalid')
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual((self.share / 'latest.json').read_bytes(), before)

    def test_snapshot_checkpoint_can_update_an_old_receiver(self):
        self.publish()
        self.pull()
        self.write(self.symbol, ['2026-11-18', '2026-11-19'])
        self.publish(snapshot=True)
        self.assertEqual(self.manifest()['history'], [])
        self.assertTrue(self.manifest()['snapshot'])
        self.pull()
        self.assert_files_equal()

    def test_local_update_and_sync_locks_are_enforced(self):
        with sync.file_lock(self.repo / 'cache/.local-update/update.lock'):
            with self.assertRaisesRegex(RuntimeError, 'lock'):
                self.publish()
        self.publish()
        with sync.file_lock(self.target / 'cache/.data-sync/sync.lock'):
            with self.assertRaisesRegex(RuntimeError, 'lock'):
                self.pull()

    def test_overlapping_directories_and_external_symlinks_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'separate'):
            sync.publish(self.repo, self.repo / 'share', quiet=True)
        with self.assertRaises(ValueError):
            sync.safe_path(self.repo, '../outside.json')
        with self.assertRaises(ValueError):
            sync.safe_path(self.repo, 'C:/outside.json')

    def test_exact_existing_files_are_adopted_without_downloading_snapshot(self):
        self.publish()
        dest = self.target / self.symbol
        dest.parent.mkdir(parents=True)
        dest.write_bytes((self.repo / self.symbol).read_bytes())
        report = self.pull()
        self.assertEqual(report['written_files'], 0)
        self.assertEqual(report['downloaded_bytes'], 0)

    def test_extra_receiver_files_are_not_deleted(self):
        self.publish()
        extra = self.target / 'cache/kline/sh600001.json'
        extra.parent.mkdir(parents=True)
        extra.write_bytes(b'user-data')
        self.pull()
        self.assertEqual(extra.read_bytes(), b'user-data')

    def test_whitespace_change_falls_back_to_verified_replacement(self):
        self.publish()
        self.pull()
        self.write(self.symbol, ['2026-11-18', '2026-11-19'])
        obj = json.loads((self.repo / self.symbol).read_bytes())
        (self.repo / self.symbol).write_text(json.dumps(obj, indent=2), encoding='utf-8')
        self.assertEqual(self.publish()['replace_files'], 1)
        self.pull()
        self.assert_files_equal()

    def test_new_receiver_replays_snapshot_and_missing_append_versions(self):
        self.publish()
        self.write(self.symbol, ['2026-11-18', '2026-11-19'])
        self.publish()
        self.write(self.symbol, ['2026-11-18', '2026-11-19', '2026-11-20'])
        self.publish()
        self.assertEqual(self.pull()['packages'], 3)
        self.assert_files_equal()

    def test_append_validation_does_not_parse_the_existing_large_history_again(self):
        days = [(date(2020, 1, 1) + timedelta(days=i)).isoformat() for i in range(1000)]
        self.write(self.symbol, days)
        previous = sync.inspect_data((self.repo / self.symbol).read_bytes(), self.symbol)
        self.write(self.symbol, days + ['2022-09-27'])
        data = (self.repo / self.symbol).read_bytes()
        original = json.loads
        lengths = []

        def track(value, **kwargs):
            lengths.append(len(value))
            return original(value, **kwargs)

        with mock.patch.object(sync.json, 'loads', side_effect=track):
            info = sync.inspect_data(data, self.symbol, previous)
        self.assertEqual(info['bar_count'], 1001)
        self.assertLess(max(lengths), len(data) // 4)


if __name__ == '__main__':
    unittest.main()
