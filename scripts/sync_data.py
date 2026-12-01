#!/usr/bin/env python3
"""Portable, dependency-free market-data publication and incremental LAN sync."""
from __future__ import annotations

import argparse
import base64
from collections import Counter
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone, date
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from urllib.parse import urlsplit, unquote
import zipfile

SCHEMA = 1
EXTRAS = ('cache/market/sh_sz_turnover.json', 'cache/compass/0AMV.json',
          'config/stock-universe.json')
VERSION_RE = re.compile(r'\d{8}T\d{6}-[a-f0-9]{8}')


class SSHSource:
    """A private distribution directory accessed through the installed SSH client."""
    def __init__(self, url):
        parsed = urlsplit(str(url))
        host, user = parsed.hostname, parsed.username
        if (parsed.scheme != 'ssh' or not host or host.startswith('-')
                or not re.fullmatch(r'[A-Za-z0-9._:-]+', host)
                or (user and not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', user))
                or parsed.password is not None or parsed.query or parsed.fragment):
            raise ValueError('Use ssh://[user@]host[:port]/absolute/distribution/path; passwords are not accepted')
        path = unquote(parsed.path)
        if (not path.startswith('/') or '\\' in path or '\x00' in path
                or '..' in path.split('/') or len(PurePosixPath(path).parts) < 3):
            raise ValueError('SSH distribution path must be a safe absolute subdirectory')
        self.url, self.root = str(url), path.rstrip('/')
        self.destination = f'{user}@{host}' if user else host
        self.port = parsed.port or 22
        if not 0 < self.port <= 65535:
            raise ValueError('Invalid SSH port')

    def command(self, request=None, bootstrap=False):
        command = ['ssh', '-T', '-C', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
                   '-o', 'StrictHostKeyChecking=yes', '-o', 'ServerAliveInterval=15',
                   '-o', 'ServerAliveCountMax=3', '-p', str(self.port), self.destination]
        if bootstrap:
            code = ("import sys,os,tempfile;from pathlib import Path;"
                    "p=Path(sys.argv[1]);p.mkdir(parents=True,exist_ok=True);"
                    "d=sys.stdin.buffer.read();compile(d,'sync_data.py','exec');"
                    "f,n=tempfile.mkstemp(prefix='.client-',dir=p);"
                    "s=os.fdopen(f,'wb');s.write(d);s.flush();os.fsync(s.fileno());s.close();"
                    "os.replace(n,p/'sync_data.py')")
            remote = ['python3', '-c', code, self.root]
        else:
            token = base64.b64encode(encoded(request)).decode('ascii')
            remote = ['python3', self.root + '/sync_data.py', '--remote-request', token]
        return command + [' '.join(shlex.quote(part) for part in remote)]

    def call(self, request, timeout=30):
        result = subprocess.run(self.command(request), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        if result.returncode:
            raise OSError(f'SSH request failed: {result.stderr.decode("utf-8", "replace").strip()}')
        return result.stdout

    def read_bytes(self, relative):
        return self.call({'action': 'read', 'path': relative})

    def bootstrap(self):
        result = subprocess.run(self.command(bootstrap=True), input=Path(__file__).read_bytes(),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        if result.returncode:
            raise OSError(f'SSH setup failed: {result.stderr.decode("utf-8", "replace").strip()}')

    def fetch(self, package, dest, resume_dir, quiet=False):
        resume_dir.mkdir(parents=True, exist_ok=True)
        partial = resume_dir / (package['sha256'] + '.partial')
        offset = partial.stat().st_size if partial.exists() else 0
        if offset >= package['size']:
            if offset == package['size'] and file_hash(partial) == package['sha256']:
                os.replace(partial, dest)
                return 0
            partial.unlink()
            offset = 0
        request = {'action': 'download', 'path': package['path'], 'offset': offset,
                   'size': package['size']}
        with partial.open('ab') as stream:
            process = subprocess.Popen(self.command(request), stdin=subprocess.DEVNULL,
                                       stdout=stream, stderr=subprocess.PIPE)
            last_progress = time.monotonic()
            try:
                while process.poll() is None:
                    if not quiet and time.monotonic() - last_progress >= 5:
                        completed = partial.stat().st_size
                        print(f'cloud download: {completed / 1048576:.2f}/{package["size"] / 1048576:.2f} MiB', flush=True)
                        last_progress = time.monotonic()
                    time.sleep(0.1)
                error = process.stderr.read()
            except BaseException:
                process.kill()
                process.wait()
                raise
            finally:
                process.stderr.close()
            stream.flush()
            os.fsync(stream.fileno())
        if process.returncode:
            raise OSError(f'SSH download interrupted; retry resumes it: {error.decode("utf-8", "replace").strip()}')
        if partial.stat().st_size != package['size'] or file_hash(partial) != package['sha256']:
            partial.unlink(missing_ok=True)
            raise ValueError('Downloaded SSH package checksum mismatch')
        os.replace(partial, dest)
        return package['size'] - offset


def open_source(source):
    if isinstance(source, SSHSource):
        return source
    return SSHSource(source) if str(source).startswith('ssh://') else Path(source).resolve()


def source_label(source):
    return source.url if isinstance(source, SSHSource) else str(source)


def source_bytes(source, relative):
    return source.read_bytes(relative) if isinstance(source, SSHSource) else safe_path(source, relative).read_bytes()


def artifact_allowed(relative):
    return isinstance(relative, str) and (relative == 'latest.json' or
            re.fullmatch(r'versions/\d{8}T\d{6}-[a-f0-9]{8}/(manifest\.json|data\.zip)', relative))


def validate_artifact(item):
    if (not artifact_allowed(item.get('path')) or item['path'] == 'latest.json'
            or not re.fullmatch(r'[a-f0-9]{64}', item.get('sha256', ''))
            or not isinstance(item.get('size'), int) or item['size'] < 1):
        raise ValueError('Invalid immutable artifact')


def artifact_verified(root, item, receipts):
    path = safe_path(root, item['path'])
    stat = signature(path)
    if stat is None or stat[0] != item['size']:
        return False
    receipt = receipts.get(item['path'], {})
    if receipt.get('sha256') == item['sha256'] and receipt.get('stat') == stat:
        return True
    if file_hash(path) != item['sha256']:
        return False
    receipts[item['path']] = {'sha256': item['sha256'], 'stat': stat}
    return True


def artifact_inventory(root, items):
    receipts = read_json(root / '.transfer-state.json', {})
    missing = []
    for item in items:
        validate_artifact(item)
        if artifact_verified(root, item, receipts):
            continue
        partial = root / '.incoming' / (item['sha256'] + '.partial')
        offset = partial.stat().st_size if partial.exists() else 0
        if offset > item['size']:
            partial.unlink()
            offset = 0
        missing.append(dict(item, offset=offset))
    atomic_json(root / '.transfer-state.json', receipts)
    return missing


def check_version_progress(previous, current):
    if not previous or previous['version'] == current['version']:
        return
    old_versions = {d['version'] for d in previous.get('history', [])}
    if (current['version'] in old_versions
            or current.get('created_at', '') < previous.get('created_at', '')):
        raise ValueError('Source version is older than the installed version')
    if not current['snapshot'] and previous['version'] not in {d['version'] for d in current['history']}:
        raise ValueError('Distribution histories diverged; refusing to replace the installed version')


def distribution_artifacts(source):
    descriptor, manifest = latest(source)
    if manifest is None:
        raise ValueError('No published data found')
    items, manifests = [], []
    for desc in manifest['history'] + [descriptor]:
        m = load_manifest(source, desc)
        data = source_bytes(source, desc['manifest_path'])
        items.append({'path': desc['manifest_path'], 'size': len(data), 'sha256': desc['manifest_sha256']})
        items.append(m['package'])
        manifests.append(m)
    if not manifests[0]['snapshot']:
        raise ValueError('Distribution does not start with a snapshot')
    for a, b in zip(manifests, manifests[1:]):
        if b['snapshot'] or b['parent'] != a['version']:
            raise ValueError('Distribution history is discontinuous')
    return descriptor, manifest, items


def commit_distribution(root, descriptor, profile=None):
    manifest = load_manifest(root, descriptor)
    _, previous = latest(root)
    check_version_progress(previous, manifest)
    # Read this particular descriptor, not a concurrently mutable source pointer.
    receipts = read_json(root / '.transfer-state.json', {})
    sequence = [load_manifest(root, d) for d in manifest['history']] + [manifest]
    if not sequence[0]['snapshot']:
        raise ValueError('Distribution has no base snapshot')
    for a, b in zip(sequence, sequence[1:]):
        if b['parent'] != a['version'] or b['snapshot']:
            raise ValueError('Distribution history is discontinuous')
    for m in sequence:
        if not artifact_verified(root, m['package'], receipts):
            raise ValueError('A package is missing or corrupt; latest was not advanced')
    atomic_json(root / '.transfer-state.json', receipts)
    install_receiver(root, sources=profile)
    atomic_json(root / 'latest.json', descriptor)
    return summary(manifest)


def receive_artifacts(root, request, stream):
    """Stream precisely declared bytes; interrupted uploads retain their prefix."""
    receipts = read_json(root / '.transfer-state.json', {})
    received = 0
    for item in request['items']:
        validate_artifact(item)
        offset = item['offset']
        if not isinstance(offset, int) or not 0 <= offset <= item['size']:
            raise ValueError('Invalid upload resume offset')
        partial = root / '.incoming' / (item['sha256'] + '.partial')
        partial.parent.mkdir(parents=True, exist_ok=True)
        actual = partial.stat().st_size if partial.exists() else 0
        if actual != offset:
            raise ValueError('Upload resume state changed; retry inventory')
        remaining = item['size'] - offset
        with partial.open('ab') as out:
            try:
                while remaining:
                    block = stream.read(min(1024 * 1024, remaining))
                    if not block:
                        raise OSError('Upload interrupted; partial prefix retained')
                    out.write(block)
                    received += len(block)
                    remaining -= len(block)
            finally:
                out.flush()
                os.fsync(out.fileno())
        if file_hash(partial) != item['sha256']:
            partial.unlink()
            raise ValueError('Uploaded artifact checksum mismatch')
        dest = safe_path(root, item['path'])
        if dest.exists() and not artifact_verified(root, item, receipts):
            raise ValueError('Refusing to overwrite a conflicting immutable artifact')
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(partial, dest)
        receipts[item['path']] = {'sha256': item['sha256'], 'stat': signature(dest)}
        atomic_json(root / '.transfer-state.json', receipts)
    result = commit_distribution(root, request['descriptor'], request.get('profile'))
    if request.get('materialize_target'):
        target = Path(request['materialize_target'])
        if not target.is_absolute():
            raise ValueError('Cloud JSON target must be an absolute path')
        try:
            applied = pull(root, target, quiet=True)
        except (OSError, ValueError, RuntimeError) as exc:
            raise RuntimeError(f'Cloud version published, but JSON application failed; retry: {exc}') from exc
        result['materialized'] = applied
    return dict(result, uploaded_bytes=received)


def handle_remote(root, request, input_stream, output_stream):
    action = request['action']
    if action in ('read', 'download'):
        relative = request['path']
        if not artifact_allowed(relative):
            raise ValueError('Remote reads are limited to distribution artifacts')
        path = safe_path(root, relative)
        if action == 'read':
            if relative != 'latest.json' and not relative.endswith('/manifest.json'):
                raise ValueError('Use the binary download operation for packages')
            output_stream.write(path.read_bytes() if path.exists() else b'null')
        else:
            if not relative.endswith('/data.zip') or path.stat().st_size != request['size']:
                raise ValueError('Remote package size mismatch')
            offset = request['offset']
            if not isinstance(offset, int) or not 0 <= offset <= request['size']:
                raise ValueError('Invalid download offset')
            with path.open('rb') as stream:
                stream.seek(offset)
                shutil.copyfileobj(stream, output_stream, 1024 * 1024)
        return
    with file_lock(root / 'publish.lock'):
        if action == 'inventory':
            result = {'missing': artifact_inventory(root, request['items'])}
        elif action == 'upload':
            header = input_stream.readline(16 * 1024 * 1024)
            if not header.endswith(b'\n'):
                raise ValueError('Invalid upload header')
            result = receive_artifacts(root, json.loads(header), input_stream)
        else:
            raise ValueError('Unsupported remote operation')
    output_stream.write(encoded(result))


def encoded(obj):
    return (json.dumps(obj, ensure_ascii=False, separators=(',', ':'),
                       allow_nan=False) + '\n').encode('utf-8')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_hash(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def signature(path):
    if not path.is_file():
        return None
    s = path.stat()
    return [s.st_size, s.st_mtime_ns]


def safe_path(root, relative):
    if not isinstance(relative, str) or '\\' in relative or ':' in relative:
        raise ValueError(f'Unsafe relative path: {relative!r}')
    p = PurePosixPath(relative)
    if p.is_absolute() or not p.parts or any(x in ('..', '.') for x in p.parts):
        raise ValueError(f'Unsafe relative path: {relative!r}')
    result = root.joinpath(*p.parts)
    if not result.resolve().is_relative_to(root.resolve()):
        raise ValueError(f'Path escapes destination: {relative}')
    return result


def managed(relative):
    return relative in EXTRAS or re.fullmatch(r'cache/kline/(sh|sz|bj)\d{6}\.json', relative)


def atomic_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def atomic_json(path, obj):
    atomic_bytes(path, encoded(obj))


def read_json(path, default=None):
    return json.loads(path.read_bytes()) if path.is_file() else default


@contextmanager
def file_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as stream:
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f'Another task holds the lock: {path}') from exc
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def separate_paths(a, b):
    a, b = a.resolve(), b.resolve()
    if a.is_relative_to(b) or b.is_relative_to(a):
        raise ValueError('Source and destination must be separate directories')


def inspect_appended_data(data, previous):
    """Validate only new rows when the published historical byte prefix matches."""
    if not previous or not all(k in previous for k in
                               ('bars_length', 'bars_sha256', 'first_date', 'last_date', 'bar_count')):
        return None
    match = re.search(rb'"bars"\s*:\s*\[', data)
    end = data.rfind(b']')
    if not match or end < match.end() + previous['bars_length']:
        return None
    start, length = match.end(), previous['bars_length']
    addition = data[start + length:end]
    if (not addition.lstrip().startswith(b',')
            or digest(data[start:start + length]) != previous['bars_sha256']):
        return None
    try:
        meta = json.loads(data[:start] + b']' + data[end + 1:])
        rows = json.loads(b'[' + addition.lstrip()[1:] + b']')
        dates = [row['date'] for row in rows]
        if (not isinstance(meta, dict) or meta.get('bars') != [] or not dates
                or meta.get('bar_count') != previous['bar_count'] + len(rows)
                or meta.get('last_updated') != dates[-1]
                or dates[0] <= previous['last_date']
                or any(a >= b for a, b in zip(dates, dates[1:]))):
            return None
        for day in dates:
            date.fromisoformat(day)
        # Also reject non-finite values in the small newly appended slice.
        def reject(value):
            raise ValueError(f'Non-finite appended number: {value}')
        json.loads(b'[' + addition.lstrip()[1:] + b']', parse_constant=reject)
        return {'sha256': digest(data), 'size': len(data), 'first_date': previous['first_date'],
                'last_date': dates[-1], 'bar_count': meta['bar_count'],
                'bars_offset': start, 'bars_length': end - start,
                'bars_sha256': digest(data[start:end])}
    except (ValueError, KeyError, TypeError):
        return None


def inspect_data(data, relative, previous=None):
    fast = inspect_appended_data(data, previous)
    if fast is not None:
        return fast
    def reject(value):
        raise ValueError(f'Non-finite JSON number in {relative}: {value}')
    obj = json.loads(data, parse_constant=reject)
    info = {'sha256': digest(data), 'size': len(data)}
    if relative == 'config/stock-universe.json':
        return info
    bars = obj.get('bars') if isinstance(obj, dict) else None
    if not isinstance(bars, list) or not bars:
        raise ValueError(f'Missing daily bars: {relative}')
    dates = [b['date'] for b in bars]
    if any(not isinstance(d, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', d) for d in dates):
        raise ValueError(f'Invalid bar date: {relative}')
    if any(a >= b for a, b in zip(dates, dates[1:])):
        raise ValueError(f'Duplicate or unordered dates: {relative}')
    date.fromisoformat(dates[0])
    date.fromisoformat(dates[-1])
    if obj.get('last_updated') != dates[-1] or obj.get('bar_count') != len(bars):
        raise ValueError(f'Date/count metadata does not match bars: {relative}')
    info.update(first_date=dates[0], last_date=dates[-1], bar_count=len(bars))
    # Cache JSON uses one top-level bars array. Verify its boundaries using the
    # small metadata object; unfamiliar layouts safely use full replacement.
    match = re.search(rb'"bars"\s*:\s*\[', data)
    end = data.rfind(b']')
    if match and end >= match.end():
        start = match.end()
        try:
            empty = json.loads(data[:start] + b']' + data[end + 1:])
            if empty == dict(obj, bars=[]):
                info.update(bars_offset=start, bars_length=end - start,
                            bars_sha256=digest(data[start:end]))
        except (ValueError, UnicodeError):
            pass
    return info


def check_coverage(old, new, relative):
    if old.get('first_date') and new.get('first_date'):
        if new['first_date'] > old['first_date'] or new['last_date'] < old['last_date']:
            raise ValueError(f'Refusing to shorten existing history: {relative}; use a separate data directory')


def append_patch(data, previous, current):
    required = ('bars_offset', 'bars_length', 'bars_sha256', 'bar_count')
    if not all(k in previous and k in current for k in required):
        return None
    if current['bar_count'] <= previous['bar_count']:
        return None
    start = current['bars_offset']
    length = previous['bars_length']
    end = start + current['bars_length']
    addition = data[start + length:end]
    if (digest(data[start:start + length]) != previous['bars_sha256']
            or not addition.lstrip().startswith(b',')):
        return None
    return {'base_offset': previous['bars_offset'], 'base_length': length,
            'head': data[:start].decode('utf-8'), 'addition': addition.decode('utf-8'),
            'tail': data[end:].decode('utf-8')}


def validate_manifest(m):
    if m.get('schema_version') != SCHEMA or not VERSION_RE.fullmatch(m.get('version', '')):
        raise ValueError('Unsupported or invalid distribution manifest')
    if not isinstance(m.get('files'), dict) or not m['files']:
        raise ValueError('Empty distribution manifest')
    for relative, entry in m['files'].items():
        if (not managed(relative) or not re.fullmatch(r'[a-f0-9]{64}', entry.get('sha256', ''))
                or not isinstance(entry.get('size'), int) or entry['size'] < 1):
            raise ValueError(f'Invalid manifest entry: {relative}')
    package = m['package']
    if package['path'] != f"versions/{m['version']}/data.zip":
        raise ValueError('Invalid package path')
    if not re.fullmatch(r'[a-f0-9]{64}', package.get('sha256', '')):
        raise ValueError('Invalid package checksum')
    for relative, op in m['operations'].items():
        if relative not in m['files'] or op['kind'] not in ('append', 'replace'):
            raise ValueError('Invalid package operation')
        expected = 'payload/' + relative + ('.patch.json' if op['kind'] == 'append' else '')
        if op['member'] != expected:
            raise ValueError('Invalid ZIP member path')


def load_manifest(source, descriptor):
    version = descriptor.get('version', '')
    if not VERSION_RE.fullmatch(version):
        raise ValueError('Invalid distribution version')
    if descriptor['manifest_path'] != f'versions/{version}/manifest.json':
        raise ValueError('Invalid manifest path')
    data = source_bytes(source, descriptor['manifest_path'])
    if digest(data) != descriptor['manifest_sha256']:
        raise ValueError('Manifest checksum mismatch')
    m = json.loads(data)
    validate_manifest(m)
    if m['version'] != version:
        raise ValueError('Manifest version mismatch')
    return m


def latest(source):
    if isinstance(source, SSHSource):
        descriptor = json.loads(source.read_bytes('latest.json'))
    else:
        descriptor = read_json(source / 'latest.json')
    return (descriptor, load_manifest(source, descriptor)) if descriptor else (None, None)


def copy_checked(source, dest, expected_sha, expected_size):
    before = signature(source)
    if before is None or before[0] != expected_size:
        raise ValueError(f'Package size mismatch: {source}')
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name('.' + dest.name + '-' + uuid.uuid4().hex + '.partial')
    h = hashlib.sha256()
    try:
        with source.open('rb') as src, partial.open('wb') as out:
            for block in iter(lambda: src.read(1024 * 1024), b''):
                out.write(block)
                h.update(block)
            out.flush()
            os.fsync(out.fileno())
        if signature(source) != before or h.hexdigest() != expected_sha:
            raise ValueError(f'Package checksum mismatch: {source}')
        os.replace(partial, dest)
    finally:
        partial.unlink(missing_ok=True)


def summary(m):
    counts = Counter(entry['last_date'] for relative, entry in m['files'].items()
                     if relative.startswith('cache/kline/') and 'last_date' in entry)
    return {'version': m['version'], 'files': len(m['files']),
            'kline_dates': dict(sorted(counts.items(), reverse=True)),
            'turnover_date': m['files'].get(EXTRAS[0], {}).get('last_date'),
            'compass_date': m['files'].get(EXTRAS[1], {}).get('last_date')}


def install_receiver(share, sources=None, local=False):
    sources = sources or [str(share)]
    launcher = (r'''@echo off
setlocal
__TARGET__
echo Market data sync - Python 3.10+ required
__PROMPT__
where py >nul 2>nul
if not errorlevel 1 (
  py -3 "%~dp0sync_data.py" pull --profile "%~dp0sync-profile.json" --target "%TARGET%"
) else (
  python "%~dp0sync_data.py" pull --profile "%~dp0sync-profile.json" --target "%TARGET%"
)
if errorlevel 1 (echo SYNC FAILED. Please copy the error message.) else (echo SYNC COMPLETE.)
pause
''')
    launcher = launcher.replace('__TARGET__', 'set "TARGET=%~dp0."' if local else 'set "TARGET=%USERPROFILE%\\market-data"')
    prompt = '' if local else ('echo Default data directory: %TARGET%\n'
                              'set /p "CUSTOM_TARGET=Data directory (Enter for default): "\n'
                              'if defined CUSTOM_TARGET set "TARGET=%CUSTOM_TARGET%"')
    launcher = launcher.replace('__PROMPT__', prompt).replace('\n', '\r\n').encode('ascii')
    instructions = ('市场数据共享\n\n需要 Python 3.10 或更高版本，不需要 pip 安装依赖。\n'
                    '双击 sync-to-local.cmd，输入本机数据目录；直接回车写入用户目录的 market-data。\n'
                    '也可以在 PowerShell 执行（修改最后的数据目录即可）：\n'
                    f'python "{share / "sync_data.py"}" pull --profile "{share / "sync-profile.json"}" --target "D:\\market-data"\n\n'
                    '首次拉取完整基础包；以后只补版本差异。重复执行无变化会跳过。\n'
                    '校验所有本地文件：在同一条命令末尾加 --verify。\n'
                    '行情位于目标目录 cache/kline；两市量额位于 cache/market；0AMV 位于 cache/compass。\n'
                    '每份数据保留实际末日，0AMV 不随通达信更新。停牌等较早末日不补造记录。\n'
                    '首次建议使用独立数据目录；已有更长历史时程序会拒绝静默截短。\n'
                    '同步成功后再启动扫描，避免扫描过程中混入不同批次。\n'
                    '成功后接收目录也有 sync-to-local.cmd，以后可从本地双击，离开局域网也能走配置的 SSH 云端。\n'
                    '云端使用系统 SSH，每台电脑需自己的已授权密钥及已核对的 known_hosts；不要复制他人私钥。\n'
                    '不要修改 versions 或 latest.json，不要把本机 .local-update 复制给其他电脑。\n').encode('utf-8-sig')
    for name, data in (('sync_data.py', Path(__file__).read_bytes()),
                       ('sync-to-local.cmd', launcher), ('使用说明.txt', instructions),
                       ('sync-profile.json', encoded({'schema_version': SCHEMA, 'sources': sources}))):
        path = share / name
        if not path.is_file() or path.read_bytes() != data:
            atomic_bytes(path, data)


def publish(repo, share, snapshot=False, quiet=False, _local=False):
    started = time.perf_counter()
    repo, share = Path(repo).resolve(), Path(share).resolve()
    if not (_local and share == repo / 'cache/.data-share/releases'):
        separate_paths(repo, share)
    state_dir = repo / 'cache/.data-share'
    with ExitStack() as locks:
        locks.enter_context(file_lock(state_dir / 'publish.lock'))
        locks.enter_context(file_lock(repo / 'cache/.local-update/update.lock'))
        locks.enter_context(file_lock(share / 'publish.lock'))
        previous_descriptor, previous = latest(share)
        previous_files = previous['files'] if previous else {}
        cached = read_json(state_dir / 'publisher.json', {})
        if cached.get('version') != (previous or {}).get('version') or cached.get('share') != str(share):
            cached = {}
        sources = {p.relative_to(repo).as_posix(): p for p in (repo / 'cache/kline').glob('*.json')
                   if managed(p.relative_to(repo).as_posix())}
        if not sources:
            raise ValueError('No source K-line files found')
        sources.update({name: repo / name for name in EXTRAS if (repo / name).is_file()})
        missing = set(previous_files) - set(sources)
        if missing:
            raise ValueError(f'Previously published sources are missing; nothing deleted: {sorted(missing)[:5]}')
        is_snapshot = snapshot or previous is None
        version = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S') + '-' + uuid.uuid4().hex[:8]
        entries, stats, operations = {}, {}, {}
        appended_rows = 0
        with tempfile.TemporaryDirectory(prefix='publish-', dir=state_dir) as tmp:
            archive = Path(tmp) / 'data.zip'
            with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED, compresslevel=3) as bundle:
                for number, (relative, path) in enumerate(sorted(sources.items()), 1):
                    path = safe_path(repo, relative)
                    before = signature(path)
                    stats[relative] = before
                    old = previous_files.get(relative)
                    if not is_snapshot and old and cached.get('stats', {}).get(relative) == before:
                        entries[relative] = old
                        continue
                    data = path.read_bytes()
                    if signature(path) != before:
                        raise ValueError(f'Source changed during publication: {relative}')
                    if not is_snapshot and old and digest(data) == old['sha256']:
                        entries[relative] = old
                        continue
                    info = inspect_data(data, relative, old)
                    if old:
                        check_coverage(old, info, relative)
                    entries[relative] = info
                    patch = append_patch(data, old, info) if old and not is_snapshot else None
                    kind = 'append' if patch else 'replace'
                    member = 'payload/' + relative + ('.patch.json' if patch else '')
                    bundle.writestr(member, encoded(patch) if patch else data)
                    operations[relative] = {'kind': kind, 'before': old['sha256'] if old else None,
                                            'member': member}
                    if patch:
                        appended_rows += info['bar_count'] - old['bar_count']
                    if not quiet and number % 250 == 0:
                        print(f'publish: {number}/{len(sources)} files prepared', flush=True)
            # Also catch manual writes to an earlier source before advancing latest.
            if any(signature(sources[name]) != stat for name, stat in stats.items()):
                raise ValueError('Source files changed during publication; latest was not advanced')
            if operations or is_snapshot:
                package = {'path': f'versions/{version}/data.zip',
                           'size': archive.stat().st_size, 'sha256': file_hash(archive)}
                history = [] if is_snapshot else previous['history'] + [previous_descriptor]
                manifest = {'schema_version': SCHEMA, 'version': version,
                            'created_at': datetime.now(timezone.utc).isoformat(),
                            'snapshot': is_snapshot, 'parent': None if is_snapshot else previous['version'],
                            'history': history, 'files': entries, 'operations': operations,
                            'package': package}
                validate_manifest(manifest)
                copy_checked(archive, safe_path(share, package['path']), package['sha256'], package['size'])
                manifest_data = encoded(manifest)
                descriptor = {'schema_version': SCHEMA, 'version': version,
                              'manifest_path': f'versions/{version}/manifest.json',
                              'manifest_sha256': digest(manifest_data)}
                atomic_bytes(safe_path(share, descriptor['manifest_path']), manifest_data)
                install_receiver(share)
                atomic_json(share / 'latest.json', descriptor)
            else:
                manifest, version = previous, previous['version']
                package = {'size': 0}
                install_receiver(share)
            atomic_json(state_dir / 'publisher.json', {'version': version, 'share': str(share), 'stats': stats})
        report = dict(summary(manifest), action='snapshot' if is_snapshot else ('delta' if operations else 'unchanged'),
                      changed_files=len(operations), append_files=sum(op['kind'] == 'append' for op in operations.values()),
                      replace_files=sum(op['kind'] == 'replace' for op in operations.values()),
                      appended_rows=appended_rows, package_bytes=package['size'],
                      elapsed_seconds=round(time.perf_counter() - started, 3), share=str(share))
        atomic_json(state_dir / 'publish-latest.json', report)
        return report


def read_member(bundle, op, info):
    entry = bundle.getinfo(op['member'])
    limit = info['size'] * 4 + 1048576 if op['kind'] == 'append' else info['size']
    if entry.file_size > limit or (op['kind'] == 'replace' and entry.file_size != info['size']):
        raise ValueError('Unexpected ZIP member size')
    return bundle.read(entry)


def pull(source, target, verify=False, quiet=False, profile_sources=None):
    started = time.perf_counter()
    source, target = open_source(source), Path(target).resolve()
    if not isinstance(source, SSHSource):
        separate_paths(source, target)
    state_dir = target / 'cache/.data-sync'
    with ExitStack() as locks:
        locks.enter_context(file_lock(state_dir / 'sync.lock'))
        locks.enter_context(file_lock(target / 'cache/.local-update/update.lock'))
        descriptor, current = latest(source)
        if current is None:
            raise ValueError('No published data: latest.json is missing')
        state = read_json(state_dir / 'state.json', {})
        if state.get('created_at'):
            check_version_progress(state, current)
        pending, stats, hashes = {}, {}, {}
        for relative, info in current['files'].items():
            path = safe_path(target, relative)
            stat = signature(path)
            stats[relative] = stat
            cached = state.get('files', {}).get(relative, {})
            if not verify and stat is not None and cached.get('stat') == stat:
                sha = cached.get('sha256')
            else:
                sha = file_hash(path) if stat is not None else None
                if signature(path) != stat:
                    raise ValueError(f'Destination changed during check: {relative}')
            hashes[relative] = sha
            if sha != info['sha256']:
                pending[relative] = sha
        downloaded = 0
        revisions = 0
        if pending:
            descriptors = current['history'] + [descriptor]
            manifests = [load_manifest(source, d) for d in descriptors[:-1]] + [current]
            if not manifests[0]['snapshot']:
                raise ValueError('Distribution history has no starting snapshot')
            for a, b in zip(manifests, manifests[1:]):
                if b['snapshot'] or b['parent'] != a['version']:
                    raise ValueError('Distribution history is discontinuous')
            plans, needed = {}, set()
            for relative, sha in pending.items():
                matches = [i for i, m in enumerate(manifests)
                           if sha is not None and m['files'].get(relative, {}).get('sha256') == sha]
                start = max(matches, default=-1)
                base = safe_path(target, relative) if matches else None
                replacements = [i for i, m in enumerate(manifests) if i > start
                                and m['operations'].get(relative, {}).get('kind') == 'replace']
                if replacements:
                    start, base = max(replacements) - 1, None
                steps = [(i, m['operations'][relative]) for i, m in enumerate(manifests)
                         if i > start and relative in m['operations']]
                if not steps or (base is None and steps[0][1]['kind'] != 'replace'):
                    raise ValueError(f'Cannot reconstruct file: {relative}')
                plans[relative] = (base, steps, not matches and sha is not None)
                needed.update(i for i, _ in steps)
            with tempfile.TemporaryDirectory(prefix='receive-', dir=state_dir) as tmp:
                temp = Path(tmp)
                bundles = {}
                with ExitStack() as opened:
                    for i in sorted(needed):
                        package = manifests[i]['package']
                        archive = temp / f'{i}.zip'
                        if not quiet:
                            print(f'pull: receiving {package["size"] / 1048576:.2f} MiB ({manifests[i]["version"]})', flush=True)
                        if isinstance(source, SSHSource):
                            downloaded += source.fetch(package, archive, state_dir / 'downloads', quiet=quiet)
                        else:
                            copy_checked(safe_path(source, package['path']), archive,
                                         package['sha256'], package['size'])
                            downloaded += package['size']
                        bundles[i] = opened.enter_context(zipfile.ZipFile(archive))
                    prepared = {}
                    for number, (relative, (base, steps, unknown_existing)) in enumerate(plans.items(), 1):
                        data = base.read_bytes() if base is not None else None
                        for i, op in steps:
                            info = manifests[i]['files'][relative]
                            payload = read_member(bundles[i], op, info)
                            if op['kind'] == 'replace':
                                data = payload
                            else:
                                if data is None or digest(data) != op['before']:
                                    raise ValueError(f'Append prerequisite mismatch: {relative}')
                                patch = json.loads(payload)
                                offset, length = patch['base_offset'], patch['base_length']
                                if (not isinstance(offset, int) or not isinstance(length, int)
                                        or offset < 0 or length < 0 or offset + length > len(data)):
                                    raise ValueError('Invalid append slice')
                                data = (patch['head'].encode('utf-8') + data[offset:offset + length]
                                        + patch['addition'].encode('utf-8') + patch['tail'].encode('utf-8'))
                            if digest(data) != info['sha256'] or len(data) != info['size']:
                                raise ValueError(f'Reconstructed file checksum mismatch: {relative}')
                        if digest(data) != current['files'][relative]['sha256']:
                            raise ValueError(f'Final file checksum mismatch: {relative}')
                        if unknown_existing:
                            try:
                                old_info = inspect_data(safe_path(target, relative).read_bytes(), relative)
                            except (ValueError, KeyError, TypeError):
                                old_info = {}
                            check_coverage(old_info, current['files'][relative], relative)
                        stage = safe_path(temp / 'prepared', relative)
                        stage.parent.mkdir(parents=True, exist_ok=True)
                        with stage.open('wb') as out:
                            out.write(data)
                            out.flush()
                            os.fsync(out.fileno())
                        prepared[relative] = stage
                        if not quiet and number % 500 == 0:
                            print(f'pull: {number}/{len(plans)} files verified and staged', flush=True)
                # Validate every destination before the first replacement. A crash
                # midway leaves the version uncommitted; hashes allow safe retry.
                for relative in pending:
                    if signature(safe_path(target, relative)) != stats[relative]:
                        raise ValueError(f'Destination changed during sync: {relative}')
                for relative, stage in prepared.items():
                    dest = safe_path(target, relative)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(stage, dest)
                revisions = len(needed)
        files = {relative: {'sha256': info['sha256'], 'stat': signature(safe_path(target, relative))}
                 for relative, info in current['files'].items()}
        new_state = {'schema_version': SCHEMA, 'source': source_label(source),
                     'version': current['version'], 'files': files,
                     'created_at': current['created_at'], 'history': current['history']}
        if new_state != state:
            atomic_json(state_dir / 'state.json', new_state)
        install_receiver(target, sources=profile_sources or [source_label(source)], local=True)
        report = dict(summary(current), action='updated' if pending else 'unchanged',
                      written_files=len(pending), unchanged_files=len(files) - len(pending),
                      downloaded_bytes=downloaded, packages=revisions, verified=verify,
                      elapsed_seconds=round(time.perf_counter() - started, 3), target=str(target),
                      source=source_label(source))
        atomic_json(state_dir / 'pull-latest.json', report)
        return report


def probe_filesystem(source):
    text = str(source)
    if text.startswith('\\\\'):
        server = text.lstrip('\\').split('\\', 1)[0]
        with socket.create_connection((server, 445), timeout=2):
            pass


def pull_sources(sources, target, verify=False, quiet=False):
    if not sources:
        raise ValueError('Specify --source or a profile with sources')
    labels = [source_label(s) if isinstance(s, SSHSource) else str(s) for s in sources]
    failures = []
    for source in sources:
        try:
            probe_filesystem(source)
            report = pull(source, target, verify=verify, quiet=quiet, profile_sources=labels)
            report['fallbacks'] = failures
            atomic_json(Path(target) / 'cache/.data-sync/pull-latest.json', report)
            return report
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.TimeoutExpired,
                zipfile.BadZipFile) as exc:
            failures.append({'source': str(source), 'error': str(exc)})
            if not quiet:
                print(f'Source unavailable: {source}: {exc}', file=sys.stderr, flush=True)
    raise OSError('All data sources failed: ' + '; '.join(f['error'] for f in failures))


def mirror_directory(source, destination, profile=None):
    started = time.perf_counter()
    probe_filesystem(destination)
    source, destination = Path(source).resolve(), Path(destination).resolve()
    separate_paths(source, destination)
    descriptor, manifest, items = distribution_artifacts(source)
    with file_lock(destination / 'publish.lock'):
        _, previous = latest(destination)
        check_version_progress(previous, manifest)
        missing = artifact_inventory(destination, items)
        transferred = 0
        for item in missing:
            dest = safe_path(destination, item['path'])
            if dest.exists():
                raise ValueError('Conflicting immutable artifact at destination')
            copy_checked(safe_path(source, item['path']), dest, item['sha256'], item['size'])
            transferred += item['size']
        result = commit_distribution(destination, descriptor, profile)
    return dict(result, action='updated' if missing else 'unchanged', uploaded_bytes=transferred,
                elapsed_seconds=round(time.perf_counter() - started, 3), destination=str(destination))


def mirror_ssh(source, destination, profile=None, quiet=False, materialize_target=None):
    started = time.perf_counter()
    source = Path(source).resolve()
    remote = destination if isinstance(destination, SSHSource) else SSHSource(destination)
    descriptor, manifest, items = distribution_artifacts(source)
    remote.bootstrap()
    missing = json.loads(remote.call({'action': 'inventory', 'items': items}, timeout=60))['missing']
    header = {'items': missing, 'descriptor': descriptor, 'profile': profile,
              'materialize_target': materialize_target}
    process = subprocess.Popen(remote.command({'action': 'upload'}), stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        process.stdin.write(encoded(header))
        for item in missing:
            validate_artifact(item)
            path = safe_path(source, item['path'])
            before = signature(path)
            if before is None or before[0] != item['size']:
                raise ValueError('Local artifact changed before upload')
            remaining = item['size'] - item['offset']
            if not quiet:
                print(f'cloud: uploading {remaining / 1048576:.2f} MiB, resume offset {item["offset"]}', flush=True)
            with path.open('rb') as stream:
                stream.seek(item['offset'])
                while remaining:
                    block = stream.read(min(1024 * 1024, remaining))
                    if not block:
                        raise ValueError('Local artifact was truncated')
                    process.stdin.write(block)
                    remaining -= len(block)
            if signature(path) != before:
                raise ValueError('Local artifact changed during upload')
        process.stdin.close()
        process.stdin = None
        output, error = process.communicate()
    except BaseException:
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
            process.stdin = None
        process.kill()
        process.communicate()
        raise
    if process.returncode:
        raise OSError(f'Cloud upload failed; retry resumes it: {error.decode("utf-8", "replace").strip()}')
    result = json.loads(output)
    return dict(result, action='updated' if missing else 'unchanged', destination=remote.url,
                elapsed_seconds=round(time.perf_counter() - started, 3))


def distribute(repo, share=None, cloud=None, snapshot=False, quiet=False, cloud_target=None):
    repo = Path(repo).resolve()
    state_dir = repo / 'cache/.data-share'
    sources = [str(s) for s in (share, cloud) if s]
    if not sources:
        raise ValueError('Configure at least one LAN or cloud destination')
    with file_lock(state_dir / 'distribute.lock'):
        local = state_dir / 'releases'
        if not (local / 'latest.json').exists() and share:
            try:
                probe_filesystem(share)
                share_path = Path(share).resolve()
                if (share_path / 'latest.json').is_file():
                    if not quiet:
                        print('publish: preserving the existing LAN version in local storage', flush=True)
                    seeded = mirror_directory(share_path, local, sources)
                    cached = read_json(state_dir / 'publisher.json', {})
                    if cached.get('version') == seeded['version'] and cached.get('share') == str(share_path):
                        cached['share'] = str(local)
                        atomic_json(state_dir / 'publisher.json', cached)
            except (OSError, ValueError, RuntimeError) as exc:
                if not quiet:
                    print(f'LAN seed unavailable; preparing a local snapshot: {exc}', flush=True)
        publication = publish(repo, local, snapshot=snapshot, quiet=quiet, _local=True)
        install_receiver(local, sources=sources)
        atomic_json(state_dir / 'destinations.json', {'share': str(share) if share else None,
                                                     'cloud': cloud, 'cloud_target': cloud_target})
        destinations = []
        for kind, destination in (('lan', share), ('cloud', cloud)):
            if not destination:
                continue
            try:
                result = (mirror_directory(local, destination, sources) if kind == 'lan'
                          else mirror_ssh(local, destination, sources, quiet=quiet,
                                          materialize_target=cloud_target))
                destinations.append(dict(result, kind=kind, status='ok'))
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
                destinations.append({'kind': kind, 'destination': str(destination), 'status': 'error', 'error': str(exc)})
                if not quiet:
                    print(f'{kind} publication failed: {exc}', file=sys.stderr, flush=True)
        report = {'action': 'partial' if any(d['status'] == 'error' for d in destinations) else 'published',
                  'local': publication, 'destinations': destinations}
        atomic_json(state_dir / 'distribution-latest.json', report)
        return report


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    if len(sys.argv) == 3 and sys.argv[1] == '--remote-request':
        try:
            request = json.loads(base64.b64decode(sys.argv[2], validate=True))
            handle_remote(Path(__file__).resolve().parent, request, sys.stdin.buffer, sys.stdout.buffer)
            return 0
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            print(f'ERROR: {exc}', file=sys.stderr)
            return 1
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    pub = sub.add_parser('publish', help='Publish source caches to a LAN share')
    pub.add_argument('--repo-root', type=Path, default=Path(__file__).resolve().parents[1])
    pub.add_argument('--share', type=Path)
    pub.add_argument('--cloud', help='ssh://[user@]host/absolute/distribution/path')
    pub.add_argument('--cloud-target', help='Optional absolute cloud directory for materialized JSON')
    pub.add_argument('--snapshot', action='store_true', help='Start a fresh full-snapshot checkpoint')
    pub.add_argument('--update', action='store_true', help='Run the local TongdaXin updater first')
    pub.add_argument('--tdx-dir', type=Path, default=Path(r'E:\new_tdx64'))
    rec = sub.add_parser('pull', help='Bootstrap or incrementally synchronize local data')
    rec.add_argument('--source', action='append', help='Directory or ssh:// URL; repeat in preference order')
    rec.add_argument('--profile', type=Path, help='Portable sync-profile.json with ordered sources')
    rec.add_argument('--target', required=True, type=Path)
    rec.add_argument('--verify', action='store_true', help='Hash every local data file, ignoring the stat cache')
    status = sub.add_parser('status', help='Read published coverage without changing local data')
    status.add_argument('--source', required=True)
    args = parser.parse_args()
    try:
        if args.command == 'publish':
            if args.update:
                result = subprocess.run([sys.executable, str(args.repo_root / 'scripts/update_local_data.py'),
                                         '--repo-root', str(args.repo_root), '--tdx-dir', str(args.tdx_dir)])
                if result.returncode:
                    return result.returncode
            configured = read_json(args.repo_root / 'cache/.data-share/destinations.json', {})
            report = distribute(args.repo_root, args.share or configured.get('share'),
                                args.cloud or configured.get('cloud'), args.snapshot,
                                cloud_target=args.cloud_target or configured.get('cloud_target'))
        elif args.command == 'pull':
            profile = read_json(args.profile, {}) if args.profile else {}
            sources = args.source or profile.get('sources', [])
            if not isinstance(sources, list) or any(not isinstance(s, str) for s in sources):
                raise ValueError('Profile sources must be a list of paths or SSH URLs')
            report = pull_sources(sources, args.target, args.verify)
        else:
            _, manifest = latest(open_source(args.source))
            if manifest is None:
                raise ValueError('No published data found')
            report = summary(manifest)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1 if report.get('action') == 'partial' else 0
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.TimeoutExpired,
            zipfile.BadZipFile) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
