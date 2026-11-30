"""Publish a Windows supplement without replacing a release's existing Linux files."""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import windows_package
spec = importlib.util.spec_from_file_location('_windows_release_builder', ROOT / 'scripts/build-release.py')
builder = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = builder
spec.loader.exec_module(builder)
builder.PUBLIC_RUNTIME_LOCKS |= {'deploy/windows/requirements.lock.txt'}


def names(version):
    base = f'xianyu-saas-{version}'
    return [windows_package.asset_name(version), base+'-windows-source.zip', base+'-windows.manifest.json', base+'-windows.manifest.sig']


def verify(directory, version, commit, public_raw):
    expected = names(version)
    if {path.name for path in directory.iterdir()} != set(expected):
        raise ValueError('windows_supplement_asset_set_invalid')
    manifest_raw = (directory / expected[2]).read_bytes()
    signature = base64.b64decode((directory / expected[3]).read_bytes(), validate=True)
    Ed25519PublicKey.from_public_bytes(public_raw).verify(signature, manifest_raw)
    manifest = json.loads(manifest_raw)
    if (manifest.get('schema') != 1 or manifest.get('kind') != 'windows-release-supplement'
            or manifest.get('version') != version or manifest.get('commit') != commit
            or manifest.get('public_key_fingerprint') != 'sha256:'+hashlib.sha256(public_raw).hexdigest()
            or manifest.get('files') != [builder.asset_record(directory / name) for name in expected[:2]]):
        raise ValueError('windows_supplement_manifest_invalid')
    windows_package.verify_archive(directory / expected[0], version, commit)
    with zipfile.ZipFile(directory / expected[1]) as archive:
        prefix = f'xianyu-saas-{version}/'
        source = {entry.filename.removeprefix(prefix) for entry in archive.infolist()}
        if not {'deploy/windows/desktop.py','backend/windows_runtime.py','scripts/build-windows.py','deploy/windows/requirements.lock.txt'} <= source:
            raise ValueError('windows_source_incomplete')
        for entry in archive.infolist():
            if not entry.filename.startswith(prefix) or entry.is_dir() or entry.file_size > 32*1024*1024:
                raise ValueError('windows_source_invalid')
            name = entry.filename.removeprefix(prefix)
            if name != 'backend/build-info.json':
                builder.private_path(name)
        metadata = json.loads(archive.read(prefix+'backend/build-info.json'))
        if metadata.get('version') != version or metadata.get('commit') != commit or metadata.get('dirty') is not False:
            raise ValueError('windows_source_metadata_invalid')
    return {'ok':True,'version':version,'commit':commit,'assets':len(expected),'existing_release_files_changed':False}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    directory = args.output.resolve()
    if not re.fullmatch(r'[0-9a-f]{40}', args.commit):
        raise ValueError('windows_commit_invalid')
    public_raw = builder.public_key((ROOT / 'deploy/update-signing.pub').read_bytes())
    if args.verify:
        print(json.dumps(verify(directory,args.version,args.commit,public_raw)))
        return
    encoded = os.environ.pop('RELEASE_SIGNING_KEY', None)
    key, seed = builder.signing_key(encoded)
    if key.public_key().public_bytes_raw() != public_raw:
        raise ValueError('windows_signing_public_key_mismatch')
    head = builder.git(ROOT,'rev-parse','HEAD').stdout.decode().strip()
    if head != args.commit or builder.git(ROOT,'status','--porcelain','--untracked-files=no').stdout:
        raise ValueError('windows_source_not_exact_clean_commit')
    blobs = builder.read_tree(ROOT,args.commit)
    source_map = {blob.path:blob for blob in blobs}
    protocol = builder.load_protocol(builder.git(ROOT,'cat-file','blob',source_map['backend/platform_update.py'].oid).stdout)
    files = builder.read_blobs(ROOT,blobs,protocol)
    if builder.release_version(files,protocol) != args.version:
        raise ValueError('windows_version_mismatch')
    builder.scan_payloads(files,seed,encoded)
    if directory.exists():
        raise ValueError('windows_supplement_output_exists')
    directory.parent.mkdir(parents=True,exist_ok=True)
    epoch = builder.release_epoch(ROOT,args.commit)
    with tempfile.TemporaryDirectory(prefix='windows-supplement-',dir=directory.parent) as temporary:
        stage = Path(temporary)
        selected = names(args.version)
        windows_package.create_archive(args.input,stage/selected[0],args.version,args.commit,files,epoch,
            secret_markers=(seed,encoded.encode('ascii')))
        files['backend/build-info.json'] = (builder.json_bytes({'version':args.version,'commit':args.commit,'dirty':False}),False)
        builder.write_source_zip(stage/selected[1],files,args.version,epoch)
        manifest = {'schema':1,'kind':'windows-release-supplement','version':args.version,'commit':args.commit,
            'public_key_fingerprint':'sha256:'+hashlib.sha256(public_raw).hexdigest(),
            'files':[builder.asset_record(stage/name) for name in selected[:2]]}
        raw = builder.json_bytes(manifest)
        (stage/selected[2]).write_bytes(raw)
        (stage/selected[3]).write_bytes(base64.b64encode(key.sign(raw)))
        result = verify(stage,args.version,args.commit,public_raw)
        directory.mkdir()
        for path in stage.iterdir():
            path.replace(directory/path.name)
    print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        code = str(error) if isinstance(error,(ValueError,builder.BundleError)) and re.fullmatch('[a-z_]+',str(error)) else 'windows_supplement_failed'
        print(code,file=sys.stderr)
        raise SystemExit(1)
