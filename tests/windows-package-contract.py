"""Offline tests for the Windows handoff, PE header and signed-index compatibility."""
import hashlib
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT), str(ROOT / 'backend')]
import windows_package as package
from deploy.manager.installer import _parse_index, _select_record
from deploy.manager.errors import ManagerError


class WindowsPackageContracts(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='windows-package-contract-')
        self.root = Path(self.temporary.name)
        self.version, self.commit = '0.5.0', 'a' * 40
        self.exe = bytearray(512)
        self.exe[:2] = b'MZ'
        struct.pack_into('<I', self.exe, 60, 128)
        self.exe[128:132] = b'PE\0\0'
        struct.pack_into('<H', self.exe, 132, 0x8664)
        (self.root / 'XianyuSaaS.exe').write_bytes(self.exe)
        lock = b'fixture==1.0\n'
        self.record = {'version': self.version, 'commit': self.commit, 'dirty': False, 'platform': 'windows-x86_64',
            'sha256': hashlib.sha256(self.exe).hexdigest(), 'size':len(self.exe), 'build_time':'2026-11-30T00:00:00+00:00',
            'dependency_lock_sha256':hashlib.sha256(lock).hexdigest(),'authenticode_signed':False}
        self.files = {'deploy/windows/requirements-pinned.txt':(lock,False),
            'deploy/windows/Start-XianyuSaaS.cmd':(b'@echo off\r\nset "DEST=%LOCALAPPDATA%\\Programs\\XianyuSaaS"\r\n',False),
            'docs/WINDOWS_DESKTOP.md':(b'Windows fixture only',False),'LICENSE':(b'GPL fixture only',False)}
        self.save()

    def tearDown(self):
        self.temporary.cleanup()

    def save(self):
        (self.root/'build-result.json').write_text(json.dumps(self.record),encoding='utf-8')

    def build(self, name='bundle.zip'):
        path = self.root/name
        package.create_archive(self.root,path,self.version,self.commit,self.files,1795957894)
        return path

    def test_valid_native_metadata_and_source_files_roundtrip(self):
        path = self.build()
        self.assertEqual(package.verify_archive(path,self.version,self.commit)['commit'],self.commit)
        with zipfile.ZipFile(path) as archive:
            self.assertEqual(len(archive.namelist()),5)
            self.assertFalse(any('build-result' in name for name in archive.namelist()))

    def test_dirty_wrong_commit_hash_and_dependency_lock_are_rejected(self):
        for key,value in [('dirty',True),('commit','b'*40),('sha256','0'*64),('dependency_lock_sha256','0'*64)]:
            original = self.record[key]
            self.record[key] = value
            self.save()
            with self.assertRaises(ValueError): self.build(key+'.zip')
            self.record[key] = original
        self.save()

    def test_tampered_executable_and_extra_paths_are_rejected(self):
        path = self.build()
        with zipfile.ZipFile(path,'a') as archive: archive.writestr('../private.txt','never accepted')
        with self.assertRaises(ValueError): package.verify_archive(path,self.version,self.commit)
        self.exe[0] = 0
        (self.root/'XianyuSaaS.exe').write_bytes(self.exe)
        self.assertFalse(package.executable_valid(self.exe))
        with self.assertRaises(ValueError): self.build('tampered.zip')

    def test_windows_files_do_not_change_the_linux_signed_index(self):
        item = {'name':package.asset_name(self.version),'size':512,'sha256':'a'*64,'kind':'windows-desktop',
            'target':'windows-x86_64','manager_protocol':1}
        with self.assertRaises(ManagerError):
            _parse_index(json.dumps({'schema':2,'version':self.version,'files':[item]}).encode(),self.version)

    def test_signed_supplement_and_source_are_verified(self):
        import base64
        import runpy
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        api = runpy.run_path(str(ROOT/'scripts/build-windows-addon.py'),run_name='windows_addon_contract')
        directory = self.root/'signed'
        directory.mkdir()
        selected = api['names'](self.version)
        package.create_archive(self.root,directory/selected[0],self.version,self.commit,self.files,1795957894)
        source = {name:(b'fixture source',False) for name in ('deploy/windows/desktop.py','backend/windows_runtime.py',
            'scripts/build-windows.py','deploy/windows/requirements-pinned.txt')}
        source['backend/build-info.json'] = (json.dumps({'version':self.version,'commit':self.commit,'dirty':False}).encode(),False)
        api['builder'].write_source_zip(directory/selected[1],source,self.version,1795957894)
        key = Ed25519PrivateKey.generate()
        public = key.public_key().public_bytes_raw()
        manifest = {'schema':1,'kind':'windows-release-supplement','version':self.version,'commit':self.commit,
            'public_key_fingerprint':'sha256:'+hashlib.sha256(public).hexdigest(),
            'files':[api['builder'].asset_record(directory/name) for name in selected[:2]]}
        raw = json.dumps(manifest).encode()
        (directory/selected[2]).write_bytes(raw)
        (directory/selected[3]).write_bytes(base64.b64encode(key.sign(raw)))
        self.assertTrue(api['verify'](directory,self.version,self.commit,public)['ok'])
        with (directory/selected[0]).open('ab') as output: output.write(b'tampered')
        with self.assertRaises(ValueError): api['verify'](directory,self.version,self.commit,public)



if __name__ == '__main__':
    unittest.main(verbosity=2)
