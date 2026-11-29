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
        self.version, self.commit = '0.5.1', 'a' * 40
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
        self.files = {'deploy/windows/requirements.lock.txt':(lock,False),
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

    def test_windows_index_cannot_be_selected_as_linux_manager(self):
        item = {'name':package.asset_name(self.version),'size':512,'sha256':'a'*64,'kind':'windows-desktop',
            'target':'windows-x86_64','manager_protocol':1}
        records = _parse_index(json.dumps({'schema':2,'version':self.version,'files':[item]}).encode(),self.version)
        self.assertEqual(records[item['name']].platform,'windows')
        with self.assertRaises(ManagerError): _select_record(records,item['name'],'manager','x86_64')


if __name__ == '__main__':
    unittest.main(verbosity=2)
