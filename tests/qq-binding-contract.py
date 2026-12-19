#!/usr/bin/env python3
"""Offline QQ binding contracts. Tencent's published examples and an in-memory shop DB."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import socket
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
from db import DB
import qq_binding as qq


BASE = '/xianyu-saas/api/bot/notifications/qq'
OWNER = {'X-Test-User': '1'}
OTHER = {'X-Test-User': '2'}
OTHER_SHOP = {**OWNER, 'X-Shop-Account': 'other'}
GROUP = 'GROUP_AT_MESSAGE_CREATE'
USER = 'C2C_MESSAGE_CREATE'
ACK = {'op': 12, 'd': 0}
# Public op 13 fixture in Tencent's event-emit.html. Freeze time to its event_ts.
NOW = 1725442341
BOT = {'X-Bot-Appid': '11111111', 'User-Agent': 'QQBot-Callback'}
FORM = {'app_id': '11111111', 'app_secret': 'DG5g3B4j9X2KOErG', 'target_type': 'group'}
KEY = Ed25519PrivateKey.from_private_bytes(b'DG5g3B4j9X2KOErG' * 2)
CHALLENGE = {'op': 13, 'd': {'plain_token': 'Arq0D5A61EgUu4OxUvOp', 'event_ts': str(NOW)}}


def encoded(payload):
    return json.dumps(payload, ensure_ascii=False).encode('utf-8')


def signed(raw, timestamp=NOW):
    stamp = str(timestamp)
    return {**BOT, 'X-Signature-Timestamp': stamp,
            'X-Signature-Ed25519': KEY.sign(stamp.encode('ascii') + raw).hex()}


class BindingContract(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.enterContext(patch.object(qq, 'time', SimpleNamespace(time=lambda: self.now)))
        db = self.db = DB(':memory:')
        self.addCleanup(db.con.close)
        db.con.executescript('''INSERT INTO users(id,username,password_hash,created_at) VALUES
            (1,'alice','',1),(2,'bob','',1);
            INSERT INTO shop_accounts(id,user_id,account_key,created_at,updated_at) VALUES
            (11,1,'default',1,1),(12,1,'other',1,1),(21,2,'default',1,1);''')

        def user(request: Request):
            uid = request.headers.get('X-Test-User')
            if not uid:
                raise HTTPException(401)
            return db.get_user_by_id(int(uid))

        def shop(request: Request, owner=Depends(user)):
            return db.get_shop_account(owner['id'], account_key=request.headers.get('X-Shop-Account', 'default'))

        self.permission = Mock()
        ctx = SimpleNamespace(db=db, Auth=SimpleNamespace(current_user=user),
                              current_shop_account=shop, _require_permission=self.permission)
        app = FastAPI()
        # Mirror app.py's public prefix without importing its startup jobs or credentials.
        app.include_router(qq.router(ctx), prefix='/xianyu-saas')
        self.client = self.enterContext(TestClient(app, follow_redirects=False))
        # Start the asyncio portal first so Windows can create its internal socketpair.
        for target, name in [(socket, 'getaddrinfo'), (socket, 'create_connection'),
                             (socket.socket, 'connect'), (socket.socket, 'connect_ex')]:
            self.enterContext(patch.object(target, name, side_effect=AssertionError('network forbidden')))

    def start(self, target='group', headers=OWNER, **changes):
        body = {**FORM, 'target_type': target, **changes}
        res = self.client.post(BASE + '/bind', headers=headers, json=body)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.headers['cache-control'], 'no-store')
        binding = res.json()
        self.assertEqual(set(binding), {'binding_id', 'code', 'expires_at', 'callback_path'})
        self.assertEqual(binding['callback_path'], BASE + '/callback/' + binding['binding_id'])
        self.assertRegex(binding['binding_id'], r'^[A-Za-z0-9_-]{32}$')
        self.assertRegex(binding['code'], r'^[A-Z2-9]{8}$')
        self.assertEqual(binding['expires_at'], self.now + 600)
        return binding

    def status(self, binding, headers=OWNER):
        res = self.client.get(BASE + '/bind/' + binding['binding_id'], headers=headers)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers['cache-control'], 'no-store')
        return res.json()

    def dispatch(self, binding, kind=GROUP, **fields):
        data = {'content': '绑定 ' + binding['code'], **fields}
        raw = encoded({'op': 0, 't': kind, 'd': data})
        return self.client.post(binding['callback_path'], content=raw, headers=signed(raw, self.now))

    def test_owner_permission_and_validation_privacy(self):
        url = BASE + '/bind'
        self.assertEqual(self.client.post(url, json=FORM).status_code, 401)
        binding = self.start()
        self.assertEqual(self.permission.call_args.args[1], 'shop.configure')
        poll = url + '/' + binding['binding_id']
        self.assertEqual(self.client.get(poll).status_code, 401)
        self.permission.side_effect = HTTPException(403)
        self.assertEqual(self.client.post(url, headers=OWNER, json=FORM).status_code, 403)
        self.assertEqual(self.client.get(poll, headers=OWNER).status_code, 403)
        self.assertEqual(self.permission.call_args.args[1], 'shop.configure')
        self.permission.side_effect = None
        for change in [{'app_id': 123}, {'app_secret': ['hidden']}, {'target_type': 'channel'}, {'shop_id': 12}]:
            res = self.client.post(url, headers=OWNER, json={**FORM, 'app_secret': 'hidden', **change})
            self.assertEqual(res.status_code, 400)
            self.assertNotIn('hidden', res.text)
        for raw, expected in [(b'{"app_secret":"hidden"', 400), (b'hidden' * 800, 413)]:
            res = self.client.post(url, headers={**OWNER, 'Content-Type': 'application/json'}, content=raw)
            self.assertEqual(res.status_code, expected)
            self.assertNotIn('hidden', res.text)

    def test_official_url_verification(self):
        binding = self.start()
        path = binding['callback_path']
        raw = encoded(CHALLENGE)
        for headers in [BOT, signed(raw)]:
            result = self.client.post(path, headers=headers, content=raw)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json(), {
                'plain_token': 'Arq0D5A61EgUu4OxUvOp',
                'signature': '87befc99c42c651b3aac0278e71ada338433ae26fcb24307bdc5ad38c1adc2d0'
                             '1bcfcadc0842edac85e85205028a1132afe09280305f13aa6909ffc2d652c706'})
        for headers in [{}, {**BOT, 'X-Bot-Appid': '22222222'}, {**BOT, 'X-Signature-Timestamp': str(NOW)},
                        {**BOT, 'X-Signature-Ed25519': '00' * 64}, signed(raw + b' ')]:
            res = self.client.post(path, headers=headers, content=raw)
            self.assertEqual(res.status_code, 401)
            self.assertNotIn(CHALLENGE['d']['plain_token'], res.text)
        for change in [{'event_ts': str(NOW - 301)}, {'event_ts': str(NOW + 301)}, {'plain_token': '{"op":0}'}]:
            raw = encoded({'op': 13, 'd': {**CHALLENGE['d'], **change}})
            self.assertEqual(self.client.post(path, headers=signed(raw), content=raw).status_code, 400)
        self.assertEqual(self.client.post(path + '/', headers=BOT, json=CHALLENGE).status_code, 404)
        self.assertEqual(self.status(binding), {'status': 'pending'})

    def test_official_dispatch_seed_and_raw_bytes(self):
        # sign.html's printed signature does not verify over its displayed body.
        # Check the published seed/public key pair and sign those exact bytes locally.
        binding = self.start(app_secret='naOC0ocQE3shWLAfffVLB1rhYPG7')
        key = Ed25519PrivateKey.from_private_bytes(b'naOC0ocQE3shWLAfffVLB1rhYPG7naOC')
        self.assertEqual(key.public_key().public_bytes_raw(), bytes([
            215, 195, 98, 254, 120, 174, 248, 31, 242, 50, 135, 180, 147, 98, 139, 93,
            176, 42, 60, 79, 227, 11, 33, 94, 77, 25, 96, 155, 93, 118, 103, 58]))
        raw = b'{ "op": 0,"d": {}, "t": "GATEWAY_EVENT_NAME"}'
        headers = {**BOT, 'X-Signature-Timestamp': str(NOW),
                   'X-Signature-Ed25519': key.sign(b'1725442341' + raw).hex()}
        res = self.client.post(binding['callback_path'], headers=headers, content=raw)
        self.assertEqual(res.json(), ACK)
        self.assertEqual(self.status(binding), {'status': 'pending'})

    def test_requires_fresh_signed_raw_message(self):
        binding = self.start()
        path = binding['callback_path']
        raw = encoded({'op': 0, 't': GROUP, 'd': {'content': '绑定 ' + binding['code'], 'group_openid': 'hidden'}})
        for headers in [BOT, signed(raw, NOW - 301), signed(raw, NOW + 301), signed(raw + b' '),
                        {**signed(raw), 'X-Bot-Appid': '22222222'}, {**signed(raw), 'X-Signature-Ed25519': 'abc'},
                        [*signed(raw).items(), ('X-Signature-Timestamp', str(NOW))]]:
            res = self.client.post(path, headers=headers, content=raw)
            self.assertEqual(res.status_code, 401)
            self.assertNotIn('hidden', res.text)
        for raw, expected in [(b'{"hidden":', 400), (b'hidden' * 11000, 413)]:
            res = self.client.post(path, headers=signed(raw), content=raw)
            self.assertEqual(res.status_code, expected)
            self.assertNotIn('hidden', res.text)
        self.assertEqual(self.status(binding), {'status': 'pending'})

    def test_group_exact_command_one_time_and_private_result(self):
        writes = self.db.con.total_changes
        binding = self.start()
        command = '绑定 ' + binding['code']
        for content in ['绑定 WRONG', '转发 ' + command, command + ' 后缀', command + '\n',
                        command.replace(' ', '  '), None]:
            self.assertEqual(self.dispatch(binding, content=content, group_openid='invalid').json(), ACK)
        for kind, fields in [(USER, {'group_openid': 'invalid'}), ('GROUP_MESSAGE_CREATE', {'group_openid': 'invalid'}),
                             (GROUP, {'group_id': 'invalid', 'author': {'user_openid': 'invalid'}}),
                             (GROUP, {'group_openid': 'invalid/path'}), (GROUP, {'group_openid': 'invalid', 'message_type': 103})]:
            self.assertEqual(self.dispatch(binding, kind, **fields).json(), ACK)
        self.assertEqual(self.status(binding), {'status': 'pending'})
        # Tencent's group_at_message_create examples retain ASCII spaces around content.
        res = self.dispatch(binding, content=' ' + command + ' ', group_openid='group-a',
                            author={'member_openid': 'member', 'user_openid': 'sender'})
        self.assertEqual(res.json(), ACK)
        self.assertEqual(self.dispatch(binding, group_openid='replacement').status_code, 404)
        self.assertEqual(self.client.post(binding['callback_path'], headers=BOT, json=CHALLENGE).status_code, 404)
        for headers in [OTHER, OTHER_SHOP]:
            self.assertEqual(self.status(binding, headers), {'status': 'expired'})
        self.assertEqual(self.status(binding), {'status': 'ready', 'openid': 'group-a'})
        self.assertEqual(self.db.con.total_changes, writes)
        self.now = binding['expires_at']
        self.assertEqual(self.status(binding), {'status': 'expired'})

    def test_c2c_exact_author_and_single_concurrent_winner(self):
        binding = self.start('user')
        for kind, fields in [(GROUP, {'author': {'user_openid': 'invalid'}}),
                             (USER, {'author': {'id': 'invalid'}, 'user_openid': 'invalid', 'group_openid': 'invalid'}),
                             (USER, {'author': {'user_openid': 'invalid'}, 'content': ' 绑定 ' + binding['code']})]:
            self.assertEqual(self.dispatch(binding, kind, **fields).json(), ACK)
        self.assertEqual(self.status(binding), {'status': 'pending'})
        with ThreadPoolExecutor(2) as pool:
            calls = {name: pool.submit(self.dispatch, binding, USER, author={'user_openid': name})
                     for name in ('first', 'second')}
            results = {name: job.result().status_code for name, job in calls.items()}
        self.assertCountEqual(results.values(), [200, 404])
        winner = next(name for name, status in results.items() if status == 200)
        self.assertEqual(self.status(binding), {'status': 'ready', 'openid': winner})

    def test_generation_and_enabled_owner_fences(self):
        pending, ready = self.start(), self.start()
        self.assertEqual(self.dispatch(ready, group_openid='private').json(), ACK)
        self.db.con.execute('UPDATE shop_accounts SET generation=generation+1 WHERE id=11')
        self.assertEqual(self.status(ready), {'status': 'expired'})
        self.assertEqual(self.dispatch(pending, group_openid='private').status_code, 404)
        for table, field, row in [('shop_accounts', 'enabled=0', 11), ('users', 'disabled_at=10', 1)]:
            binding = self.start()
            self.db.con.execute(f'UPDATE {table} SET {field} WHERE id=?', (row,))
            self.assertEqual(self.client.post(binding['callback_path'], headers=BOT, json=CHALLENGE).status_code, 404)
            self.assertEqual(self.status(binding), {'status': 'expired'})
            self.db.con.execute('UPDATE shop_accounts SET enabled=1 WHERE id=11')

    @patch.object(qq, '_MAX_PER_USER', 1)
    @patch.object(qq, '_MAX_BINDINGS', 2)
    def test_limits_and_pending_expiry(self):
        first = self.start()
        self.assertEqual(self.client.post(BASE + '/bind', headers=OTHER_SHOP, json=FORM).status_code, 429)
        second = self.start(headers=OTHER)
        self.assertNotEqual(first['binding_id'], second['binding_id'])
        with patch.object(qq, '_MAX_PER_USER', 3):
            self.assertEqual(self.client.post(BASE + '/bind', headers=OWNER, json=FORM).status_code, 429)
        self.now = first['expires_at']
        self.assertEqual(self.dispatch(first, group_openid='late').status_code, 404)
        self.assertEqual(self.status(first), {'status': 'expired'})
        self.start(headers=OTHER)


if __name__ == '__main__':
    unittest.main()
