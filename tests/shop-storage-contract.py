"""Offline acceptance for per-shop log I/O, usage previews and bounded cleanup."""
from contextlib import ExitStack
import logging
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'backend'), str(ROOT / 'worker')]
import bot_manager as bot
import log_files
import shop_storage
from account_storage import AccountStorage
from managed_logs import ShopLog


class StorageTests(unittest.TestCase):
    url = '/api/bot/storage'

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.tenants = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.dict(os.environ, SAAS_TENANTS_DIR=str(self.tenants)))
        stack.enter_context(patch.object(bot, 'TENANTS_ROOT', str(self.tenants)))
        storage = AccountStorage()
        self.root = storage.ensure_account_dir(1)
        self.other = storage.ensure_account_dir(1, 'other')
        self.manager = SimpleNamespace(is_running=Mock(return_value=False), log_cleanup_guard=bot.log_cleanup_guard)
        self.permission = Mock()

        def current(x_shop_account: str = Header('default')):
            return {'account_key': x_shop_account}

        ctx = SimpleNamespace(Auth=SimpleNamespace(current_user=lambda: {'id': 1}),
                              current_shop_account=current, _require_permission=self.permission,
                              worker_manager=self.manager)
        server = FastAPI()
        server.include_router(shop_storage.router(ctx))
        self.client = stack.enter_context(TestClient(server))

    def clean(self, preview, **kwargs):
        return self.client.post(self.url + '/clean-logs', json={'revision': preview['revision']}, **kwargs)

    def test_tail_caps_io_and_discards_cut_prefix(self):
        log = self.root / 'bot.log'
        self.assertEqual(bot.logs(1), '')
        log.write_bytes(b'Z' * (log_files.MAX_TAIL * 2) + '\n一\r\n二\r\n三'.encode())
        sizes = []
        fdopen = os.fdopen

        def instrument(*args, **kwargs):
            stream = fdopen(*args, **kwargs)
            original = stream.read
            stream.read = lambda n: sizes.append(n) or original(n)
            return stream

        with patch.object(log_files.os, 'fdopen', instrument):
            self.assertEqual(bot.logs(1, 2), '二\n三')
            self.assertEqual(sum(sizes), 16384)
            sizes.clear()
            self.assertEqual(bot.logs(1, 100000), '一\n二\n三')
            self.assertEqual(sum(sizes), log_files.MAX_TAIL)
        log.write_bytes(b'\xff\nlast\n')
        self.assertEqual(bot.logs(1, 2), '\ufffd\nlast\n')
        self.assertEqual(bot.logs(1, 0), '')
        self.assertEqual(bot.logs(1, 5, 'other'), '')

    def test_spawn_selects_one_owner_and_keeps_stdout_separate(self):
        bot.ensure_dir(2, initialize=True)
        target = 'windows_runtime.spawn_worker' if os.name == 'nt' else 'bot_manager.subprocess.Popen'
        for mode, filename, enabled in [('desktop', 'bot-startup.log', '1'), ('systemd', 'bot.log', '0')]:
            with patch.dict(os.environ, SAAS_DEPLOYMENT_MODE=mode), patch(target) as spawn, patch.object(bot, '_revoke'):
                _, _, stream = bot._spawn_process(2, 'rules', (2, 'default'), {'worker_memory_mib': 400})
                with stream:
                    options = spawn.call_args.kwargs
                    self.assertIs(options.get('log', options.get('stdout')), stream)
                    self.assertEqual(Path(stream.name).name, filename)
                    self.assertEqual(options['env']['SAAS_MANAGED_WORKER_LOG'], enabled)

    def test_active_worker_rolls_with_reader_and_stdout_open(self):
        with log_files.open_worker_output(self.root, self.tenants, managed=True) as stdout:
            stdout.write('startup\n')
            handler = ShopLog(self.root, maximum=64)
            self.addCleanup(handler.close)
            with log_files.directory(self.root, self.tenants) as folder, os.fdopen(folder.read('bot.log'), 'rb'):
                for n in range(4):
                    handler.emit(logging.LogRecord('worker', logging.INFO, '', 0, str(n) * 48, (), None))
            self.assertTrue(bot.logs(1, 1).startswith('3'))
            for n in range(1, 4):
                self.assertEqual((self.root / f'bot.log.roll.{n}').read_text().strip(), str(3 - n) * 48)
            stdout.write('diagnostic\n')
        self.assertEqual((self.root / 'bot-startup.log').read_text(), 'startup\ndiagnostic\n')

    def test_only_rotate_diagnostics_between_starts(self):
        live = self.root / 'bot.log'
        live.write_bytes(b'live')
        with patch.object(log_files, 'MAX_LOG', 1):
            for n in range(6):
                with log_files.open_worker_output(self.root, self.tenants, managed=True) as stream:
                    stream.write(str(n))
        self.assertEqual((self.root / 'bot-startup.log').read_text(), '5')
        self.assertEqual([(self.root / f'bot-startup.log.roll.{i}').read_text() for i in range(1, 4)], ['4', '3', '2'])
        self.assertEqual(live.read_bytes(), b'live')
        self.assertEqual(self.client.get(self.url).json()['archive_count'], 3)

    def test_preview_is_shop_scoped_and_cleanup_is_allowlisted(self):
        keep = ['chat_history.db', 'orders.db-wal', 'cookies.txt', 'bot.log', 'bot-startup.log',
                'bot.log.1', 'bot.log.2.gz', 'bot.log.roll.4', 'bot.log.roll.1.bak', 'media/bot.log.roll.1']
        for name in keep:
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b'keep')
        for folder in (self.root, self.other):
            (folder / 'bot.log.roll.1').write_bytes(b'archive')
        data = self.client.get(self.url).json()
        self.assertEqual(data['total_bytes'], 4 * len(keep) + 7)
        self.assertEqual(data['sizes']['database'], 8)
        self.assertEqual((data['cleanup_count'], data['cleanup_bytes']), (1, 7))
        self.assertNotIn('cookies', str(data))
        self.assertNotIn(str(self.root), str(data))
        self.assertEqual(self.clean(data, headers={'X-Shop-Account': 'other'}).status_code, 409)
        self.assertEqual(self.client.post(self.url + '/clean-logs', json={
            'revision': data['revision'], 'path': 'chat_history.db'}).status_code, 422)
        self.assertEqual(self.clean(data).json()['archive_count'], 0)
        self.assertEqual((self.other / 'bot.log.roll.1').read_bytes(), b'archive')
        for name in keep:
            self.assertEqual((self.root / name).read_bytes(), b'keep')
        self.assertEqual(self.clean(data).status_code, 409)
        self.permission.side_effect = HTTPException(403)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.clean(data).status_code, 403)

    def test_reject_replacement_and_worker_start_after_preview(self):
        archive = self.root / 'bot.log.roll.1'
        archive.write_bytes(b'old')
        data = self.client.get(self.url).json()
        mtime = archive.stat().st_mtime_ns
        replacement = self.root / 'replacement'
        replacement.write_bytes(b'new')
        os.utime(replacement, ns=(mtime, mtime))
        os.replace(replacement, archive)
        self.assertEqual(self.clean(data).status_code, 409)
        data = self.client.get(self.url).json()
        self.manager.is_running.side_effect = [False, True]
        self.assertEqual(self.clean(data).status_code, 409)
        self.manager.is_running.side_effect = None
        self.manager.is_running.return_value = True
        data = self.client.get(self.url).json()
        self.assertEqual((data['protected_count'], data['cleanup_count']), (1, 0))
        self.assertEqual(archive.read_bytes(), b'new')

    def test_hardlinks_never_count_read_append_or_delete(self):
        data = self.other / 'private.db'
        data.write_bytes(b'private')
        for name in ('bot.log', 'bot.log.roll.1', 'bot-startup.log'):
            os.link(data, self.root / name)
        self.assertEqual(bot.logs(1), '')
        self.assertEqual(self.client.get(self.url).json()['total_bytes'], 0)
        for managed in (True, False):
            with self.assertRaises(OSError):
                log_files.open_worker_output(self.root, self.tenants, managed=managed)
        self.assertEqual(data.read_bytes(), b'private')

    def test_linked_shop_and_nested_directories_are_rejected(self):
        outside = self.tenants / '2'
        outside.mkdir()
        (outside / 'bot.log').write_bytes(b'private')
        (outside / 'bot.log.roll.1').write_bytes(b'private')
        for link in (self.root / 'accounts' / 'linked', self.root / 'nested'):
            if os.name == 'nt':
                import _winapi
                _winapi.CreateJunction(str(outside), str(link))
            else:
                link.symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.client.get(self.url).json()['total_bytes'], 0)
        self.assertEqual(self.client.get(self.url, headers={'X-Shop-Account': 'linked'}).status_code, 409)
        self.assertEqual(bot.logs(1, 1, 'linked'), '')
        self.assertEqual(self.client.get(self.url, headers={'X-Shop-Account': '../2'}).status_code, 409)

    def test_scan_limit_disables_cleanup_and_batch_is_bounded(self):
        for n in range(shop_storage.MAX_CLEANUP + 2):
            (self.root / f'bot.log.{10 ** 18 + n}').write_bytes(b'log')
        with patch.object(shop_storage, 'MAX_ENTRIES', 2):
            limited = self.client.get(self.url).json()
            self.assertTrue(limited['limited'])
            self.assertEqual(limited['cleanup_count'], 0)
            self.assertEqual(self.clean(limited).status_code, 409)
        data = self.client.get(self.url).json()
        self.assertEqual(data['cleanup_count'], shop_storage.MAX_CLEANUP)
        self.assertEqual(self.clean(data).json()['archive_count'], 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
