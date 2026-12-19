"""Bounded packaging checks for the native Windows desktop handoff."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import stat
import struct
import zipfile

MAX_EXE = 128 * 1024 * 1024
NAMES = {'XianyuSaaS.exe', 'Start-XianyuSaaS.cmd', 'README-Windows.md', 'build.json', 'LICENSE'}


def asset_name(version):
    return f'xianyu-saas-{version}-windows-x86_64.zip'


def executable_valid(raw):
    if not 128 <= len(raw) <= MAX_EXE or raw[:2] != b'MZ':
        return False
    offset = struct.unpack_from('<I', raw, 60)[0]
    return offset + 26 <= len(raw) and raw[offset:offset + 4] == b'PE\0\0' and struct.unpack_from('<H', raw, offset + 4)[0] == 0x8664


def verify_archive(path, version, commit):
    prefix = f'xianyu-saas-{version}-windows-x86_64/'
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        if len(entries) != len(NAMES) or {entry.filename for entry in entries} != {prefix + name for name in NAMES}:
            raise ValueError('windows_archive_layout_invalid')
        payloads = {}
        for entry in entries:
            limit = MAX_EXE if entry.filename.endswith('/XianyuSaaS.exe') else 1024 * 1024
            mode = entry.external_attr >> 16
            if entry.file_size > limit or entry.is_dir() or stat.S_ISLNK(mode) or entry.flag_bits & 1:
                raise ValueError('windows_archive_layout_invalid')
            payloads[entry.filename.removeprefix(prefix)] = archive.read(entry)
    record = json.loads(payloads['build.json'])
    exe = payloads['XianyuSaaS.exe']
    if (not executable_valid(exe) or record.get('version') != version or record.get('commit') != commit
            or record.get('platform') != 'windows-x86_64' or record.get('dirty') is not False
            or record.get('sha256') != hashlib.sha256(exe).hexdigest() or record.get('size') != len(exe)
            or b'LOCALAPPDATA' not in payloads['Start-XianyuSaaS.cmd']):
        raise ValueError('windows_build_metadata_invalid')
    return record


def create_archive(directory, destination, version, commit, files, epoch, secret_markers=()):
    directory = Path(directory)
    record_file = directory / 'build-result.json'
    record = json.loads(record_file.read_text(encoding='utf-8'))
    executable = directory / 'XianyuSaaS.exe'
    if executable.is_symlink() or not executable.is_file() or executable.stat().st_size > MAX_EXE:
        raise ValueError('windows_executable_invalid')
    raw = executable.read_bytes()
    if (not executable_valid(raw) or record.get('version') != version or record.get('commit') != commit
            or record.get('dirty') is not False or record.get('platform') != 'windows-x86_64'
            or record.get('sha256') != hashlib.sha256(raw).hexdigest() or record.get('size') != len(raw)
            or record.get('dependency_lock_sha256') != hashlib.sha256(files['deploy/windows/requirements-pinned.txt'][0]).hexdigest()):
        raise ValueError('windows_build_metadata_invalid')
    if any(marker in raw for marker in secret_markers):
        raise ValueError('windows_private_content_rejected')
    public = {key: record[key] for key in ('version', 'commit', 'platform', 'dirty', 'sha256', 'size', 'build_time', 'dependency_lock_sha256', 'authenticode_signed')}
    payloads = {'XianyuSaaS.exe': raw,
        'Start-XianyuSaaS.cmd': files['deploy/windows/Start-XianyuSaaS.cmd'][0],
        'README-Windows.md': files['docs/WINDOWS_DESKTOP.md'][0],
        'LICENSE': files['LICENSE'][0],
        'build.json': (json.dumps(public, sort_keys=True) + '\n').encode('utf-8')}
    prefix = f'xianyu-saas-{version}-windows-x86_64/'
    import time
    timestamp = time.gmtime(max(epoch, 315532800))[:6]
    with zipfile.ZipFile(destination, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name, payload in sorted(payloads.items()):
            entry = zipfile.ZipInfo(prefix + name, timestamp)
            entry.create_system = 3
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, payload)
    return verify_archive(destination, version, commit)
