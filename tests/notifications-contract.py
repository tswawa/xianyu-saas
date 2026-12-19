#!/usr/bin/env python3
"""Offline notification center contracts. No real account, network or production DB."""
import base64
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from ai_customer_service import AIService  # noqa: E402
from db import DB  # noqa: E402
import notifications as center  # noqa: E402
import notification_channels as channels  # noqa: E402
from notification_events import MESSAGES  # noqa: E402
import records  # noqa: E402

URL = '/api/bot/notifications'
WECOM = {'url': 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=hidden-key'}
QQ = {'app_id': '123456789', 'app_secret': 'hidden-credential', 'target_type': 'group', 'openid': 'hidden_OPENID-1'}
TOKEN = (200, b'{"access_token":"hidden-access-token","expires_in":"7200"}')
RECEIPT = (200, b'{"id":"ROBOT1.0_hidden-message-id"}')
RETIRED = ('webhook', 'dingtalk', 'feishu', 'telegram', 'bark', 'email', 'browser')
EVENT = [{'kind': 'test', 'message': '测试通知'}]


class Offline(unittest.TestCase):
    def block_network(self):
        for target, attr in [(socket, 'getaddrinfo'), (socket, 'create_connection'),
                             (socket.socket, 'connect'), (socket.socket, 'connect_ex')]:
            guard = patch.object(target, attr, side_effect=AssertionError('real network forbidden'))
            guard.start()
            self.addCleanup(guard.stop)
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ai = AIService(self.root, environ={'SAAS_AI_MASTER_KEY': base64.b64encode(b'x'*32).decode()},
                            resolver=Mock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))]))


class Center(Offline):
    def setUp(self):
        super().setUp()
        self.db = DB(str(self.root / 'test.db'))
        self.addCleanup(self.db.con.close)
        self.db.con.executescript('''INSERT INTO users(id,username,password_hash,created_at) VALUES
            (1,'aa','',1),(2,'bb','',1);
            INSERT INTO shop_accounts(id,user_id,account_key,created_at,updated_at) VALUES
            (11,1,'default',1,1),(12,1,'other',1,1),(21,2,'default',1,1);''')
        self.info = dict(codes_available=0, running=False, cookies_set=True, connected=False,
                         sync_status='cookie_expired', shop_name='secret-message')
        self.scope = (1, 11, 'default')
        self.refunds = []
        self.clock = [1800000000.0]
        self.home = self.ai.storage.ensure_account_dir(1, 'default')
        trade = SimpleNamespace(refund_events=Mock(side_effect=lambda uid, key: self.refunds))
        self.trade = trade
        for p in [patch.dict(os.environ, SAAS_TESTING='1', SAAS_TENANTS_DIR=str(self.root)),
                  patch.object(records, 'TENANTS_ROOT', str(self.root)), patch.dict(sys.modules, trade_api=trade),
                  patch.object(center, 'time', SimpleNamespace(time=lambda: self.clock[0]))]:
            p.start()
            self.addCleanup(p.stop)

        def user(request: Request):
            if request.headers.get('visitor'):
                raise HTTPException(401)
            return self.db.get_user_by_id(int(request.headers.get('uid', 1)))

        def shop(request: Request, current=Depends(user)):
            row = self.db.get_shop_account(current['id'], account_key=request.headers.get('X-Shop-Account', 'default'))
            if not row or not row['enabled']:
                raise HTTPException(404)
            return row

        self.ctx = SimpleNamespace(db=self.db, ai_service=self.ai, records=records, current_shop_account=shop,
            Auth=SimpleNamespace(current_user=user), _require_permission=Mock(), bot_status=Mock(return_value=self.info),
            get_ai_status=Mock(return_value={'current_error_code': 'secret-ai-diagnostic'}), maintenance_active=lambda: False)
        app = FastAPI()
        app.include_router(center.router(self.ctx))
        # Windows asyncio needs its own internal socketpair to create the test portal.
        self.client = self.enterContext(TestClient(app))
        self.block_network()
        self.body = dict(revision=0, enabled=True, events=dict.fromkeys(MESSAGES, True), cooldown_minutes=1,
                         channels={'qq': {'enabled': True, 'config': QQ}})

    def assert_private(self, text):
        for value in (*QQ.values(), WECOM['url'], 'hidden-access-token', 'hidden-message-id', 'hidden-error'):
            self.assertNotIn(value, text)

    def save(self, **fields):
        res = self.client.post(URL, json={**self.body, **fields})
        self.assertEqual(res.status_code, 200, res.text)
        self.assert_private(res.text)
        self.assertFalse(res.json()['browser'])
        self.assertEqual(set(res.json()['channels']), {'wecom', 'qq'})
        return res.json()

    def history(self, **options):
        return self.client.get(URL + '/events', **options).json()['items']

    def tick(self, seconds=0):
        self.clock[0] += seconds
        center._tick(self.ctx, lambda: False)

    def test_scope_secret_integrity_and_revisions(self):
        self.assertEqual(self.client.get(URL, headers={'visitor':'1'}).status_code, 401)
        self.assertEqual(self.client.get(URL, headers={'uid':'2','X-Shop-Account':'other'}).status_code, 404)
        before = self.client.get(URL).json()
        self.assertFalse(before['enabled'] or before['browser'] or any(before['events'].values()))
        self.tick()
        self.ctx.bot_status.assert_not_called()
        saved = self.save()
        self.assertEqual(saved['channels']['qq'], {'enabled': True, 'configured': True})
        self.assertEqual(self.client.post(URL, json=self.body).status_code, 409)
        self.assert_private(str(list(self.db.con.iterdump())))
        blob = center._snapshot(self.db, self.scope)[1]['qq']
        self.assertEqual(center._open(self.ctx, self.scope, 'qq', blob), QQ)
        for scope, name in [((1, 12, 'other'), 'qq'), ((2, 21, 'default'), 'qq'), (self.scope, 'wecom')]:
            with self.assertRaises(Exception):
                center._open(self.ctx, scope, name, blob)
        self.tick()
        for headers in [{'uid':'2'}, {'X-Shop-Account':'other'}]:
            self.assertEqual(self.client.get(URL, headers=headers).json(), before)
            self.assertEqual(self.history(headers=headers), [])
        self.save(revision=1, channels={'qq': {'enabled': False}})
        self.assertEqual(center._snapshot(self.db, self.scope)[1]['qq'], blob)
        self.save(revision=2, channels={'qq': {'enabled': False, 'clear': True}})
        self.assertFalse(center._snapshot(self.db, self.scope)[1])
        self.ctx.bot_status.reset_mock()
        self.db.con.execute('UPDATE users SET disabled_at=3 WHERE id=1')
        self.tick()
        self.ctx.bot_status.assert_not_called()
        self.assertEqual(self.client.get(URL).status_code, 404)

    def test_rejections_and_no_secret_echo(self):
        for value in [dict(cooldown_minutes=0), dict(events={'made_up':True}), dict(enabled='hidden-credential'),
                      dict(user_id=2), dict(threshold=False), dict(channels={'qq': {'enabled': True}}),
                      dict(channels={'qq': {'enabled': True, 'config': {**QQ, 'app_id': 123}}}),
                      dict(channels={'qq': {'enabled': True, 'config': {**QQ, 'openid': '../hidden-credential'}}}),
                      dict(channels={'wecom': {'enabled': True, 'config': {'url': 'http://localhost/hidden-credential'}}})]:
            res = self.client.post(URL, json={**self.body, **value})
            self.assertEqual(res.status_code, 400)
            self.assertNotIn('hidden-credential', res.text)
        self.ai.environ.clear()
        self.assertEqual(self.client.post(URL, json=self.body).status_code, 503)
        self.save(channels={})
        self.assertFalse(self.client.get(URL).json()['channels']['qq']['configured'])

    @patch.object(channels, 'send', return_value=True)
    def test_legacy_settings_and_history_inert_ciphertext_retained(self, send):
        self.save(events={'stock_zero': True}, channels={'wecom': {'enabled': True, 'config': WECOM}})
        _, credentials, _ = center._snapshot(self.db, self.scope)
        legacy = {k: center._seal(self.ctx, self.scope, k, {'token': 'hidden-credential'}) for k in RETIRED}
        with self.db.con:
            self.db.con.execute('UPDATE notification_settings SET credentials=?,options=?', (
                json.dumps({**credentials, **legacy}),
                json.dumps(dict(browser=True, channels=[*RETIRED, 'wecom'], events=['stock_zero']))))
            self.db.con.execute('''INSERT INTO notification_events
                (user_id,account_id,created_at,kind,message,browser,results) VALUES (1,11,?,'test','old',1,?)''',
                (self.clock[0], json.dumps({'email': 'sent', 'wecom': 'failed'})))
        settings = self.client.get(URL).json()
        self.assertFalse(settings['browser'])
        self.assertEqual(set(settings['channels']), {'wecom', 'qq'})
        self.assertEqual(self.history()[0]['results'], {'wecom': 'failed'})
        self.assertFalse(self.history()[0]['browser'])
        self.assertFalse(self.history(params={'after': 0}))
        self.tick()
        send.assert_called_once()
        self.assertEqual(send.call_args.args[1:3], ('wecom', WECOM))
        self.assertEqual(self.history()[0]['results'], {'wecom': 'sent'})
        self.assertEqual(self.db.con.execute('SELECT browser FROM notification_events ORDER BY id').fetchall()[-1][0], 0)
        for name in RETIRED:
            body = dict(self.body, revision=1, channels={name: {'enabled': False, 'clear': True}})
            self.assertEqual(self.client.post(URL, json=body).status_code, 400)
            self.assertEqual(self.client.post(URL + '/test', json={'revision': 1, 'channel': name}).status_code, 400)
        self.save(revision=1, browser=True, channels={'wecom': {'enabled': False, 'clear': True}})
        self.assertEqual(center._snapshot(self.db, self.scope)[1], legacy)
        self.assertEqual(send.call_count, 1)

    @patch.object(channels, 'send', return_value=True)
    def test_scoped_sources_coalescing_and_browser_cursor(self, send):
        delivery = sqlite3.connect(self.home / 'delivery_state.db')
        self.addCleanup(delivery.close)
        delivery.executescript('''CREATE TABLE delivery_events(order_key TEXT, status TEXT, created_at REAL, last_error TEXT);
            INSERT INTO delivery_events VALUES ('old','delivered',1,''),('secret-order','failed',1800000001,'secret-error');''')
        chat = sqlite3.connect(self.home / 'chat_history.db')
        self.addCleanup(chat.close)
        chat.executescript('''CREATE TABLE conversation_flags(chat_id TEXT,needs_human INTEGER);
            CREATE TABLE messages(id INTEGER, chat_id TEXT, item_id TEXT, content TEXT);
            INSERT INTO conversation_flags VALUES ('secret-id',1);
            INSERT INTO messages VALUES (1,'secret-id','1','secret-message');''')
        self.refunds.extend([dict(order_id='old',state='active',updated_at=1),
                             dict(order_id='secret-order',state='active',updated_at=1800000001)])
        self.save()
        with patch.object(records, '_customer_conversation_filter', return_value=('1', ())):
            self.tick(2)
            first = self.history()
            self.assertEqual({item['kind'] for item in first}, MESSAGES.keys() - {'stock_low'})
            self.assertTrue(all(e['results'] == {'qq': 'sent'} and not e['browser'] for e in first))
            self.assertEqual(send.call_count, 1)
            self.assertNotIn('secret-', str(send.call_args.args[3]) + str(first) + str(list(self.db.con.iterdump())))
            self.ctx.bot_status.assert_called_with(1, 'default')
            self.trade.refund_events.assert_called_with(1, 'default')
            cursor = self.client.get(URL + '/events?after=-1').json()
            self.assertFalse(cursor['items'])
            self.assertEqual(cursor['cursor'], first[0]['id'])
            self.tick(65)
            self.assertEqual(first, self.history())
            self.info.update(codes_available=4, connected=True, sync_status='verified')
            delivery.execute("INSERT INTO delivery_events VALUES ('new-a','delivered',1800000068,'')")
            delivery.commit()
            self.refunds[-1].update(state='refunded', updated_at=1800000068)
            self.tick(2)
            self.assertFalse(cursor['browser'])
            self.assertFalse(self.history(params={'after': cursor['cursor']}))
            recent = [item for item in self.history() if item['id'] > cursor['cursor']]
            self.assertEqual({item['kind'] for item in recent}, {'stock_low','new_order','refund'})
            delivery.executescript("""INSERT INTO delivery_events VALUES ('new-b','delivered',1800000070,''),
                ('new-c','delivered',1800000070,'');""")
            self.tick(3)
            self.assertEqual(send.call_count, 2)
            self.tick(60)
            self.assertEqual(self.history()[0]['message'], '收到 2 笔新订单')
            self.assertEqual(send.call_count, 3)
            self.save(revision=1, enabled=False, channels={})
            self.assertFalse(self.history(params={'after':0}))
            self.tick(60)
            self.assertEqual(send.call_count, 3)

    @patch.object(channels, 'send', side_effect=RuntimeError('hidden-credential'))
    def test_failure_test_cooldown_retention_and_cancel(self, send):
        self.save(events={'stock_zero':True})
        body = dict(channel='qq', revision=1)
        res = self.client.post(URL+'/test',json=body)
        self.assertEqual(res.json(), {'ok': False, 'reason': 'unavailable'})
        self.assertEqual(self.client.post(URL+'/test',json=body).status_code, 429)
        self.assertEqual(self.history()[0]['results'], {'qq': 'failed'})
        self.assertNotIn('hidden-credential',str(self.history()))
        self.assertFalse(self.history(params={'after':0}))
        self.tick()
        self.info['codes_available'] = 5
        self.tick(1)
        self.info['codes_available'] = 0
        self.tick(2)
        self.assertEqual(send.call_count,2)
        self.tick(60)
        self.assertEqual(send.call_count,3)
        with self.db.con:
            center._record(self.db, self.scope, EVENT * 201, [], self.clock[0])
        self.assertEqual(self.db.con.execute('SELECT COUNT(*) FROM notification_events').fetchone()[0],200)
        self.save(revision=1, enabled=False)
        result, _ = center._deliver(self.ctx, self.scope, 1, ['qq'], EVENT, [], lambda: False)
        self.assertEqual(result, {'qq': 'cancelled'})
        self.assertEqual(send.call_count, 3)

    def test_real_adapter_test_api_and_poll_rejection_are_private(self):
        self.save(events={'stock_zero': True}, channels={**self.body['channels'],
                  'wecom': {'enabled': True, 'config': WECOM}})
        denied = (200, b'{"err_code":40034105,"id":"hidden-message-id","message":"hidden-error"}')
        self.ai._request_pinned = Mock(side_effect=[TOKEN, denied, (200, b'{"errcode":0}'), TOKEN, denied,
                                                    TOKEN, RECEIPT])
        with patch.dict(os.environ, SAAS_TESTING='0'):
            body = {'channel': 'qq', 'revision': 1}
            reply = self.client.post(URL + '/test', json=body)
            self.assertEqual(reply.json(), {'ok': False, 'reason': 'permission'})
            self.assertEqual(self.history()[0]['results'], {'qq': 'failed'})
            self.tick(31)
            item = self.history()[0]
            self.assertEqual(item['results'], {'wecom': 'sent', 'qq': 'failed'})
            self.assertEqual(item['reasons'], {'qq': 'permission'})
            self.assertEqual(self.client.post(URL + '/test', json=body).json(), {'ok': True})
            self.assertEqual(self.history()[0]['results'], {'qq': 'sent'})
        self.assertEqual(self.ai._request_pinned.call_count, 7)
        self.assert_private(str(self.history()) + str(list(self.db.con.iterdump())))

    def test_change_between_qq_posts_cancels_delivery(self):
        self.save()
        sent = []

        def pinned(url, body, headers, *, before_send, **kwargs):
            before_send()
            sent.append(url)
            with self.db._lock, self.db.con:
                self.db.con.execute('UPDATE notification_settings SET revision=2, enabled=0')
            return TOKEN

        self.ai._request_pinned = pinned
        with patch.dict(os.environ, SAAS_TESTING='0'):
            reply = self.client.post(URL + '/test', json={'channel': 'qq', 'revision': 1})
        self.assertEqual(sent, ['https://api.bot.qq.com/app/getAppAccessToken'])
        self.assertEqual(reply.json(), {'ok': False, 'reason': 'cancelled'})
        self.assertEqual(self.history()[0]['results'], {'qq': 'cancelled'})

    def test_lifecycle(self):
        center.start(self.ctx)
        self.assertIsNone(center._thread)
        with patch.dict(os.environ, SAAS_TESTING='0'):
            try:
                center.start(self.ctx)
                thread = center._thread
                center.start(self.ctx)
                self.assertIs(thread,center._thread)
                self.assertTrue(thread.is_alive())
            finally:
                center.stop()
            self.assertFalse(thread.is_alive())


@patch.dict(os.environ, SAAS_TESTING='0')
class Adapters(Offline):
    def setUp(self):
        super().setUp()
        self.block_network()

    def test_validation_strict_fields_and_fixed_endpoints(self):
        self.assertEqual(channels.CHANNELS, ('wecom', 'qq'))
        for name in RETIRED:
            with self.assertRaises(ValueError):
                channels.validate(name, WECOM)
        for url in ['http://example.test', 'https://u@notify.example.test', 'https://127.0.0.1',
                    'https://169.254.169.254/','https://[::1]', 'https://[::ffff:127.0.0.1]',
                    'https://[64:ff9b::7f00:1]', 'https://notify.localhost', 'https://0177.0.0.1',
                    WECOM['url'].replace('.com/', '.com.example.test/'), WECOM['url'] + '&extra=token',
                    WECOM['url'] + '\nX-Header: test', WECOM['url'] + '#abc']:
            with self.assertRaises(ValueError, msg=url):
                channels.validate('wecom', {'url': url})
        with self.assertRaises(ValueError):
            channels.validate('wecom', {**WECOM, 'secret': 'no'})
        for change in [dict(app_id=123), dict(app_id='1x'), dict(app_secret=''), dict(app_secret='a\rb'),
                       dict(target_type='users'), dict(openid='..'), dict(openid='A%2FB'), dict(openid='a/b'),
                       dict(openid='x?key=y'), dict(openid='x#y'), dict(openid='x' * 2049), dict(url=WECOM['url']),
                       dict(msg_id='fake'), dict(access_token='fake')]:
            with self.assertRaises(ValueError):
                channels.validate('qq', {**QQ, **change})
        for field in QQ:
            with self.assertRaises(ValueError):
                channels.validate('qq', {k: v for k, v in QQ.items() if k != field})
        self.ai.resolver.assert_not_called()

    def assert_pinned(self, request):
        options = request.kwargs
        parsed, addresses = options['resolved_target']
        self.assertEqual(parsed.geturl(), request.args[0])
        self.assertEqual(addresses[0][3], ('8.8.8.8', 443))
        self.assertFalse(options['allow_loopback'])
        self.assertTrue(options['agent'])
        self.assertEqual(options['timeout'], 6)
        self.assertEqual(request.args[2]['Accept-Encoding'], 'identity')

    def test_qq_token_and_proactive_text_only(self):
        for kind, path in [('group', 'groups'), ('user', 'users')]:
            self.ai._request_pinned = Mock(side_effect=[TOKEN, RECEIPT])
            self.assertTrue(channels.send(self.ai, 'qq', {**QQ, 'target_type': kind}, EVENT))
            auth, msg = self.ai._request_pinned.call_args_list
            self.assert_pinned(auth)
            self.assert_pinned(msg)
            self.assertEqual(auth.args[0], 'https://api.bot.qq.com/app/getAppAccessToken')
            self.assertEqual(json.loads(auth.args[1]), {'appId': QQ['app_id'], 'clientSecret': QQ['app_secret']})
            self.assertNotIn('Authorization', auth.args[2])
            self.assertEqual(msg.args[0], f"https://api.bot.qq.com/v2/{path}/{QQ['openid']}/messages")
            self.assertEqual(msg.args[2]['Authorization'], 'QQBot hidden-access-token')
            self.assertEqual(json.loads(msg.args[1]), {'msg_type': 0, 'content': '【店铺通知】测试通知'})
            self.assertNotIn(QQ['app_secret'], str(msg.args))
        self.assertEqual(self.ai.resolver.call_count, 4)

    def test_qq_fails_closed_without_retry_or_fallback(self):
        invalid = [(302, TOKEN[1]), (200, b'{"access_token":"token","code":100016}'),
                   (200, b'{"access_token":"a\\r\\nb"}'), (200, b'{"access_token":"token","expires_in":0}'),
                   (200, b'{}'), (200, TOKEN[1] + b' ' * 65536)]
        for reply in invalid:
            self.ai._request_pinned = Mock(return_value=reply)
            self.assertFalse(channels.send(self.ai, 'qq', QQ, EVENT))
            self.assertEqual(self.ai._request_pinned.call_count, 1)
        for reply, reason in [((401, b''), 'auth'), ((403, b''), 'permission'), ((429, b''), 'rate_limit'),
                              ((200, b'{"err_code":40054013,"id":"x"}'), 'permission'),
                              ((200, b'{"code":"40054004","id":"x"}'), 'target'),
                              ((200, b'{"err_code":40034145}'), 'rate_limit'),
                              ((200, b'{"code":0,"err_code":999,"id":"x"}'), 'rejected'),
                              ((202, RECEIPT[1]), 'rejected'), ((307, RECEIPT[1]), 'rejected'),
                              ((200, RECEIPT[1] + b' ' * 65536), 'invalid_response'),
                              ((200, b'{"code":0}'), 'invalid_response'), ((200, b'{"id":" "}'), 'invalid_response'),
                              ((200, b'[]'), 'invalid_response'), ((200, b'bad json'), 'invalid_response')]:
            reasons = {}
            self.ai._request_pinned = Mock(side_effect=[TOKEN, reply])
            self.assertFalse(channels.send(self.ai, 'qq', QQ, EVENT, reasons=reasons))
            self.assertEqual(reasons, {'qq': reason})
            self.assertEqual(self.ai._request_pinned.call_count, 2)

    def test_private_or_mixed_dns_blocks_both_steps(self):
        public = self.ai.resolver.return_value
        mixed = public + [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.1', 443))]
        transition = [(socket.AF_INET6, socket.SOCK_STREAM, 6, '', ('2002:808:808::1', 443, 0, 0))]
        for name, config, answers in [('wecom', WECOM, [mixed]), ('qq', QQ, [transition]), ('qq', QQ, [public, mixed])]:
            self.ai.resolver.side_effect = answers
            self.ai._request_pinned = Mock(return_value=TOKEN)
            with self.assertRaises(Exception):
                channels.send(self.ai, name, config, EVENT)
            self.assertEqual(self.ai._request_pinned.call_count, len(answers) - 1)

    def test_wecom_pinned_success_and_rejections(self):
        self.ai._request_pinned = Mock(return_value=(200, b'{"errcode":0}'))
        self.assertTrue(channels.send(self.ai, 'wecom', WECOM, EVENT))
        request = self.ai._request_pinned.call_args
        self.assert_pinned(request)
        self.assertEqual(request.args[0], WECOM['url'])
        self.assertNotIn('Authorization', request.args[2])
        self.assertEqual(json.loads(request.args[1]), {'msgtype': 'text', 'text': {'content': '【店铺通知】测试通知'}})
        for reply in [(302, b'{"errcode":0}'), (200, b'{"errcode":999}'), (200, b'{}'), (200, b'bad')]:
            self.ai._request_pinned = Mock(return_value=reply)
            self.assertFalse(channels.send(self.ai, 'wecom', WECOM, EVENT))
            self.assertEqual(self.ai._request_pinned.call_count, 1)


if __name__ == '__main__':
    unittest.main()
