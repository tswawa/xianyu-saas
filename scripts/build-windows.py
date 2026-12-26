"""Build the native Windows app from a bounded public-source file selection."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != 'win32':
        raise SystemExit('Windows packaging requires a native Windows Python environment')
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    stage = output / 'build-input'
    stage.mkdir(exist_ok=True)
    version = json.loads((ROOT / 'package.json').read_text(encoding='utf-8'))['version']
    from packaging.requirements import Requirement
    lock = ROOT / 'deploy/windows/requirements-pinned.txt'
    for line in lock.read_text(encoding='utf-8').splitlines():
        if not line or line.startswith((' ', '#')):
            continue
        requirement = Requirement(line.rstrip(' \\'))
        if requirement.marker is not None and not requirement.marker.evaluate():
            continue
        if importlib.metadata.version(requirement.name) not in requirement.specifier:
            raise SystemExit('installed Windows dependency differs from the lock')
    commit = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip()
    dirty = bool(subprocess.check_output(['git', '-C', str(ROOT), 'status', '--porcelain'], text=True).strip())
    if dirty:
        raise SystemExit('Windows packaging requires a clean committed worktree')
    metadata = {'version': version, 'commit': commit, 'dirty': dirty, 'build_time': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'platform': 'windows-x86_64'}
    (stage / 'build-info.json').write_text(json.dumps(metadata, sort_keys=True), encoding='utf-8')
    tracked = subprocess.check_output(['git', '-C', str(ROOT), 'ls-tree', '-r', '--name-only', '-z', commit]).decode('utf-8').split('\0')
    selected = []
    for name in filter(None, tracked):
        path = Path(name)
        parts = path.parts
        if any(value in {'.local', '.git', 'test-results', 'tests', '__pycache__', 'node_modules', 'tenants', 'data', 'runtime'} for value in parts):
            continue
        allowed = ((parts[0] == 'backend' and path.suffix == '.py')
            or (parts[0] == 'worker' and path.suffix == '.py')
            or name == 'frontend/index.html' or name.startswith('frontend/assets/')
            or name in {'CHANGELOG.md', 'LICENSE', 'worker/NOTICE.md', 'deploy/update-signing.pub', 'deploy/windows/app.ico'})
        if not allowed:
            continue
        source = ROOT / path
        if source.is_symlink() or path.suffix.lower() in {'.db', '.sqlite', '.log', '.key', '.pem', '.lwp'}:
            raise SystemExit('private or linked build input rejected')
        raw = source.read_bytes()
        if any(b'-----BEGIN ' + kind + b'-----' in raw for kind in (b'PRIVATE KEY', b'OPENSSH PRIVATE KEY')):
            raise SystemExit('private-key material rejected')
        selected.append(name)
    required = {'backend/app.py', 'backend/windows_runtime.py', 'backend/login_credentials.py',
                'backend/catalog_sync.py', 'backend/shop_changes.py', 'backend/sync_schedule.py',
                'backend/notification_channels.py', 'backend/notification_events.py', 'backend/notifications.py',
                'backend/notification_smtp.py', 'backend/notification_orders.py', 'frontend/assets/notifications.js',
                'worker/main.py', 'worker/inbox_sync.py', 'worker/trade_sync.py', 'frontend/index.html',
                'frontend/assets/release-notice.json', 'deploy/windows/app.ico'}
    if not required.issubset(selected):
        raise SystemExit('incomplete Windows application inputs')
    datas = [[str(ROOT / name), str(Path(name).parent)] for name in selected]
    datas.append([str(stage / 'build-info.json'), 'backend'])
    modules = {Path(name).stem for name in selected if Path(name).suffix == '.py' and len(Path(name).parts) == 2}
    modules.discard('main')
    modules.update({'pystray', 'pystray._win32', 'PIL.Image', 'uvicorn.logging', 'uvicorn.loops.asyncio', 'uvicorn.protocols.http.httptools_impl',
        'uvicorn.protocols.websockets.websockets_impl', 'uvicorn.lifespan.on', 'openai', 'websockets.legacy.client'})
    modules.update('utils.' + Path(name).stem for name in selected if name.startswith('worker/utils/') and Path(name).suffix == '.py')
    (stage / 'pyinstaller-input.json').write_text(json.dumps({'datas': datas, 'hiddenimports': sorted(modules)}), encoding='utf-8')
    environment = dict(os.environ, XIANYU_WINDOWS_SOURCE_ROOT=str(ROOT), XIANYU_WINDOWS_BUILD_STAGE=str(stage), PYTHONUTF8='1')
    log_path = output / 'build.log'
    with log_path.open('w', encoding='utf-8') as log:
        run = subprocess.run([sys.executable, '-m', 'PyInstaller', '--clean', '--noconfirm', '--distpath', str(output / 'app'),
            '--workpath', str(output / 'work'), str(ROOT / 'deploy/windows/desktop.spec')], cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT)
    if run.returncode:
        print(json.dumps({'build_failed': True, 'log': str(log_path)}))
        return run.returncode
    executable = output / 'app/XianyuSaaS.exe'
    if not executable.is_file():
        raise SystemExit('Windows executable was not produced')
    record = {**metadata, 'executable': executable.relative_to(output).as_posix(), 'size': executable.stat().st_size,
        'sha256': hashlib.sha256(executable.read_bytes()).hexdigest(), 'application_source_files': len(selected), 'self_contained': True,
        'authenticode_signed': False, 'user_data_included': False,
        'dependency_lock_sha256': hashlib.sha256(lock.read_bytes()).hexdigest(), 'python_version': sys.version.split()[0]}
    (output / 'build-result.json').write_text(json.dumps(record, indent=2), encoding='utf-8')
    print(json.dumps(record))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
