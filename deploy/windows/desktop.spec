# -*- mode: python ; coding: utf-8 -*-
"""One-file native Windows distribution; application sources retain their layout."""
import json
import os
from pathlib import Path
from PyInstaller.utils.hooks import copy_metadata

ROOT = Path(os.environ['XIANYU_WINDOWS_SOURCE_ROOT'])
STAGE = Path(os.environ['XIANYU_WINDOWS_BUILD_STAGE'])
configuration = json.loads((STAGE / 'pyinstaller-input.json').read_text(encoding='utf-8'))
datas = [tuple(value) for value in configuration['datas']]
for distribution in ('openai', 'websockets', 'requests', 'cryptography', 'psutil'):
    datas += copy_metadata(distribution)
analysis = Analysis(
    [str(ROOT / 'deploy/windows/desktop.py')],
    pathex=[str(ROOT / 'backend'), str(ROOT / 'worker')],
    binaries=[],
    datas=datas,
    hiddenimports=configuration['hiddenimports'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'pytest', 'unittest.test', 'IPython', 'matplotlib'],
    noarchive=False,
)
# Load our own .py files from backend/worker so __file__ and module-name
# collisions resolve exactly as they do in the unfrozen application.
application_roots = (ROOT / 'backend', ROOT / 'worker')
analysis.pure = [entry for entry in analysis.pure if not any(Path(entry[1]).is_relative_to(directory) for directory in application_roots)]
pyz = PYZ(analysis.pure)
executable = EXE(
    pyz, analysis.scripts, analysis.binaries, analysis.datas, [],
    name='XianyuSaaS',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / 'deploy/windows/app.ico'),
    version=str(ROOT / 'deploy/windows/version-info.txt'),
)
