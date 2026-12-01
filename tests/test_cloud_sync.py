import base64
import importlib.util
import io
import json
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location(
    'cloud_sync', Path(__file__).resolve().parents[1] / 'scripts/sync_data.py')
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


class CloudSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo, self.lan, self.remote, self.target = [self.root / p for p in ('repo', 'lan', 'remote', 'target')]
        self.remote.mkdir()
        self.relative = 'cache/kline/sh600000.json'
        self.url = 'ssh://ubuntu@example.test/home/ubuntu/market-data'
        self.write(['2026-11-19'])

    def write(self, dates, prices=None):
        prices = prices or list(range(10, 10 + len(dates)))
        sync.atomic_json(self.repo / self.relative, {
            'symbol': 'sh600000', 'last_updated': dates[-1], 'bar_count': len(dates),
            'bars': [{'date': d, 'close': p} for d, p in zip(dates, prices)]})

    def publish(self):
        return sync.publish(self.repo, self.lan, quiet=True)

    def upload(self, root=None):
        root = root or self.remote
        descriptor, _, items = sync.distribution_artifacts(self.lan)
        missing = sync.artifact_inventory(root, items)
        stream = io.BytesIO(b''.join((self.lan / i['path']).read_bytes()[i['offset']:] for i in missing))
        return sync.receive_artifacts(root, {'items': missing, 'descriptor': descriptor}, stream)

    def fake_ssh_run(self, command, **kwargs):
        request = json.loads(base64.b64decode(shlex.split(command[-1])[-1]))
        output = io.BytesIO() if kwargs.get('stdout') == subprocess.PIPE else kwargs['stdout']
        sync.handle_remote(self.remote, request, io.BytesIO(), output)
        return subprocess.CompletedProcess(command, 0,
                                           output.getvalue() if isinstance(output, io.BytesIO) else None, b'')

    def fake_ssh_popen(self, command, **kwargs):
        result = self.fake_ssh_run(command, **kwargs)
        process = mock.Mock(returncode=result.returncode)
        process.poll.return_value = result.returncode
        process.stderr = io.BytesIO(result.stderr)
        return process

    def test_private_ssh_urls_reject_passwords_options_and_escaping_paths(self):
        for url in ('ssh://ubuntu:password@example.test/home/ubuntu/data',
                    'ssh://-oProxyCommand/home/ubuntu/data',
                    'ssh://user;touch@example.test/home/ubuntu/data',
                    'ssh://host/home/../etc', 'ssh://host/home/%2e%2e/etc',
                    'ssh://host/', 'ssh://host/home/a?secret=x'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                sync.SSHSource(url)
        source = sync.SSHSource('ssh://ubuntu@example.test:2222/home/ubuntu/data with spaces')
        command = source.command({'action': 'read', 'path': 'latest.json'})
        self.assertIn('2222', command)
        self.assertIn('StrictHostKeyChecking=yes', command)
        self.assertEqual(shlex.split(command[-1])[1], '/home/ubuntu/data with spaces/sync_data.py')

    def test_remote_upload_and_repeated_inventory_send_zero_new_bytes(self):
        self.publish()
        first = self.upload()
        self.assertGreater(first['uploaded_bytes'], 0)
        self.assertEqual(self.upload()['uploaded_bytes'], 0)
        self.assertEqual(sync.latest(self.lan)[0], sync.latest(self.remote)[0])

    def test_cloud_publish_can_materialize_json_for_cloud_programs(self):
        self.publish()
        descriptor, _, items = sync.distribution_artifacts(self.lan)
        missing = sync.artifact_inventory(self.remote, items)
        stream = io.BytesIO(b''.join((self.lan / i['path']).read_bytes() for i in missing))
        request = {'items': missing, 'descriptor': descriptor, 'materialize_target': str(self.target)}
        result = sync.receive_artifacts(self.remote, request, stream)
        self.assertEqual(result['materialized']['written_files'], 1)
        self.assertEqual((self.repo / self.relative).read_bytes(), (self.target / self.relative).read_bytes())
        result = sync.receive_artifacts(self.remote, dict(request, items=[]), io.BytesIO())
        self.assertEqual(result['uploaded_bytes'], 0)
        self.assertEqual(result['materialized']['written_files'], 0)

    def test_interrupted_upload_keeps_prefix_and_resumes_before_committing(self):
        self.publish()
        descriptor, _, items = sync.distribution_artifacts(self.lan)
        missing = sync.artifact_inventory(self.remote, items)
        first_bytes = (self.lan / missing[0]['path']).read_bytes()
        prefix_length = len(first_bytes) // 2
        with self.assertRaisesRegex(OSError, 'interrupted'):
            sync.receive_artifacts(self.remote, {'items': missing, 'descriptor': descriptor},
                                   io.BytesIO(first_bytes[:prefix_length]))
        self.assertFalse((self.remote / 'latest.json').exists())
        resumed = sync.artifact_inventory(self.remote, items)
        self.assertEqual(resumed[0]['offset'], prefix_length)
        result = self.upload()
        self.assertEqual(result['uploaded_bytes'], sum(i['size'] for i in items) - prefix_length)
        self.assertEqual(sync.latest(self.lan)[0], sync.latest(self.remote)[0])

    def test_corrupt_upload_never_advances_latest(self):
        self.publish()
        descriptor, _, items = sync.distribution_artifacts(self.lan)
        missing = sync.artifact_inventory(self.remote, items)
        data = bytearray((self.lan / missing[0]['path']).read_bytes())
        data[0] ^= 1
        with self.assertRaisesRegex(ValueError, 'checksum'):
            sync.receive_artifacts(self.remote, {'items': missing, 'descriptor': descriptor}, io.BytesIO(data))
        self.assertFalse((self.remote / 'latest.json').exists())

    def test_missing_package_prevents_commit_and_preserves_old_latest(self):
        self.publish()
        self.upload()
        old = (self.remote / 'latest.json').read_bytes()
        self.write(['2026-11-19', '2026-11-20'])
        self.publish()
        descriptor, _, items = sync.distribution_artifacts(self.lan)
        missing = [i for i in sync.artifact_inventory(self.remote, items) if i['path'].endswith('/manifest.json')]
        stream = io.BytesIO(b''.join((self.lan / i['path']).read_bytes() for i in missing))
        with self.assertRaisesRegex(ValueError, 'package is missing'):
            sync.receive_artifacts(self.remote, {'items': missing, 'descriptor': descriptor}, stream)
        self.assertEqual((self.remote / 'latest.json').read_bytes(), old)

    def test_remote_protocol_blocks_reads_outside_distribution(self):
        for relative in ('../secret', '/etc/passwd', 'sync_data.py', '.transfer-state.json', None):
            with self.subTest(path=relative), self.assertRaises(ValueError):
                sync.handle_remote(self.remote, {'action': 'read', 'path': relative}, io.BytesIO(), io.BytesIO())

    def test_ssh_download_resumes_after_network_interruption(self):
        self.publish()
        self.upload()
        package = sync.latest(self.remote)[1]['package']
        source = sync.SSHSource(self.url)
        archive = self.root / 'download.zip'
        cache = self.root / 'downloads'
        prefix = (self.remote / package['path']).read_bytes()[:20]

        def interrupted(command, **kwargs):
            kwargs['stdout'].write(prefix)
            process = mock.Mock(returncode=255)
            process.poll.return_value = 255
            process.stderr = io.BytesIO(b'link interrupted')
            return process

        with mock.patch.object(sync.subprocess, 'Popen', side_effect=interrupted):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                source.fetch(package, archive, cache)
        self.assertEqual((cache / (package['sha256'] + '.partial')).read_bytes(), prefix)
        with mock.patch.object(sync.subprocess, 'Popen', side_effect=self.fake_ssh_popen):
            transferred = source.fetch(package, archive, cache)
        self.assertEqual(transferred, package['size'] - len(prefix))
        self.assertEqual(sync.file_hash(archive), package['sha256'])

    def test_ssh_source_bootstrap_and_no_change_pull_use_same_protocol(self):
        self.publish()
        self.upload()
        with mock.patch.object(sync.subprocess, 'run', side_effect=self.fake_ssh_run), \
                mock.patch.object(sync.subprocess, 'Popen', side_effect=self.fake_ssh_popen):
            first = sync.pull(self.url, self.target, quiet=True)
            second = sync.pull(self.url, self.target, quiet=True)
        self.assertEqual(first['written_files'], 1)
        self.assertEqual(second['downloaded_bytes'], 0)
        self.assertEqual(second['written_files'], 0)
        self.assertEqual((self.repo / self.relative).read_bytes(), (self.target / self.relative).read_bytes())

    def test_missing_lan_falls_back_and_installs_a_local_portable_profile(self):
        self.publish()
        sources = [str(self.root / 'offline-lan'), str(self.lan)]
        report = sync.pull_sources(sources, self.target, quiet=True)
        self.assertEqual(len(report['fallbacks']), 1)
        profile = sync.read_json(self.target / 'sync-profile.json')
        self.assertEqual(profile['sources'], sources)
        launcher = (self.target / 'sync-to-local.cmd').read_text()
        self.assertIn('TARGET=%~dp0.', launcher)
        self.assertIn('--profile', launcher)
        self.assertTrue((self.target / 'sync_data.py').is_file())

    def test_stale_source_cannot_roll_back_same_date_historical_revision(self):
        self.publish()
        stale = self.root / 'stale'
        sync.mirror_directory(self.lan, stale)
        self.write(['2026-11-19'], [5])
        self.publish()
        sync.pull(self.lan, self.target, quiet=True)
        before = (self.target / self.relative).read_bytes()
        report = sync.pull_sources([str(stale), str(self.lan)], self.target, quiet=True)
        self.assertEqual(report['written_files'], 0)
        self.assertIn('older', report['fallbacks'][0]['error'])
        self.assertEqual((self.target / self.relative).read_bytes(), before)

    def test_directory_mirror_reuses_verified_packages_without_rehashing(self):
        self.publish()
        first = sync.mirror_directory(self.lan, self.remote)
        self.assertGreater(first['uploaded_bytes'], 0)
        original_hash = sync.file_hash

        def small_metadata_only(path):
            if path.name == 'data.zip':
                raise AssertionError('unnecessary archive rehash')
            return original_hash(path)

        with mock.patch.object(sync, 'file_hash', side_effect=small_metadata_only):
            second = sync.mirror_directory(self.lan, self.remote)
        self.assertEqual(second['uploaded_bytes'], 0)

    def test_migration_keeps_existing_version_and_source_stat_acceleration(self):
        old = self.publish()
        with mock.patch.object(sync, 'inspect_data', side_effect=AssertionError('unnecessary source reparse')):
            report = sync.distribute(self.repo, share=self.lan, quiet=True)
        self.assertEqual(report['local']['version'], old['version'])
        self.assertEqual(report['local']['package_bytes'], 0)
        self.assertEqual(report['destinations'][0]['uploaded_bytes'], 0)

    def test_lan_failure_does_not_block_cloud_and_local_package_is_durable(self):
        real_mirror = sync.mirror_directory

        def fail_lan(source, destination, profile=None):
            if Path(destination) == self.lan:
                raise OSError('LAN unavailable')
            return real_mirror(source, destination, profile)

        with mock.patch.object(sync, 'mirror_directory', side_effect=fail_lan), \
                mock.patch.object(sync, 'mirror_ssh', return_value={'uploaded_bytes': 123}) as cloud:
            report = sync.distribute(self.repo, self.lan, self.url, quiet=True)
        self.assertEqual(report['action'], 'partial')
        self.assertEqual([d['status'] for d in report['destinations']], ['error', 'ok'])
        self.assertTrue((self.repo / 'cache/.data-share/releases/latest.json').is_file())
        cloud.assert_called_once()

    def test_cloud_failure_does_not_block_lan_and_retry_reuses_same_package(self):
        with mock.patch.object(sync, 'mirror_ssh', side_effect=OSError('cloud unavailable')):
            first = sync.distribute(self.repo, self.lan, self.url, quiet=True)
        self.assertEqual(first['destinations'][0]['status'], 'ok')
        self.assertEqual(first['destinations'][1]['status'], 'error')
        version = first['local']['version']
        with mock.patch.object(sync, 'mirror_ssh', return_value={'uploaded_bytes': 0}):
            second = sync.distribute(self.repo, self.lan, self.url, quiet=True)
        self.assertEqual(second['local']['version'], version)
        self.assertEqual(second['local']['package_bytes'], 0)


if __name__ == '__main__':
    unittest.main()
