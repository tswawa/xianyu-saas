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
import threading
import time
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
import shop_sync  # noqa: E402
import sync_schedule  # noqa: E402

URL = '/api/bot/notifications'
WECOM = {'url': 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=hidden-key'}
QQ = {'app_id': '123456789', 'app_secret': 'hidden-credential', 'target_type': 'group', 'openid': 'hidden_OPENID-1'}
SMTP = dict(host='smtp.example.com', port='465', sender='sender@example.com', password='hidden-app-key',
            recipients='first@example.com,second@example.com')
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
                  patch.object(center, 'time', SimpleNamespace(time=lambda: self.clock[0], monotonic=time.monotonic))]:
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
        for value in (*QQ.values(), WECOM['url'], SMTP['password'], SMTP['sender'], 'first@example.com',
                      'second@example.com', 'hidden-access-token', 'hidden-message-id', 'hidden-error'):
            self.assertNotIn(value, text)

    def save(self, **fields):
        res = self.client.post(URL, json={**self.body, **fields})
        self.assertEqual(res.status_code, 200, res.text)
        self.assert_private(res.text)
        self.assertFalse(res.json()['browser'])
        self.assertEqual(set(res.json()['channels']), {'wecom', 'qq', 'smtp'})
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
        self.assertEqual(set(settings['channels']), {'wecom', 'qq', 'smtp'})
        self.assertEqual(settings['channels']['smtp'], {'enabled':False,'configured':False})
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
            self.assertEqual({item['kind'] for item in first}, MESSAGES.keys() - {'stock_low','order_paid','delivery_success','buyer_message'})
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

    def bind_seller(self):
        self.enterContext(patch.object(shop_sync, 'TENANTS_ROOT', str(self.root)))
        ref = shop_sync.account_ref({'unb':'87654'})
        self.db.update_shop_account(1, 11, display_name='示例甲店', account_ref=ref, status='ready')
        self.ai.storage.write_text(1,'default','cookies.txt','unb=87654; _m_h5_tk=offline_token')
        shop_sync.save_snapshot(1, {'version':1,'account_ref':ref,'nickname':'示例甲店',
            'products':[{'id':'101','title':'演示商品','description':'secret-description'}]}, 'default')
        self.assertTrue(sync_schedule.ensure_trade_store(1,'default',ref))
        self.trades = sqlite3.connect(self.home / f'trades-{ref}.db')
        self.addCleanup(self.trades.close)
        self.delivery = sqlite3.connect(self.home / 'delivery_state.db')
        self.addCleanup(self.delivery.close)
        self.delivery.execute('''CREATE TABLE delivery_events(order_key TEXT, platform_order_id TEXT,
            item_id TEXT, notice_item_id TEXT, status TEXT, platform_status TEXT, paid_amount TEXT, delivery_type TEXT,
            event_at REAL, created_at REAL, verified_at REAL, delivered_at REAL, platform_shipped_at REAL,
            buyer_id TEXT DEFAULT 'secret-buyer', delivery_payload TEXT DEFAULT 'secret-password')''')

    def fast_check(self, seconds=0):
        self.clock[0] += seconds
        center._poll_shop(self.ctx, self.scope, lambda: False, fast=True)

    @patch.object(channels, 'send', return_value=True)
    def test_buyer_messages_fast_private_scoped_and_delayed(self, send):
        self.bind_seller()
        self.assertFalse(self.client.get(URL).json()['events']['buyer_message'])
        self.save(events={'buyer_message':True},mail_details=True, channels={
            'qq':{'enabled':True,'config':QQ}, 'wecom':{'enabled':True,'config':WECOM},
            'smtp':{'enabled':True,'config':SMTP}})
        ref = shop_sync.account_ref({'unb':'87654'})
        start = self.clock[0]
        chat = sqlite3.connect(self.home/'chat_history.db')
        self.addCleanup(chat.close)
        chat.executescript('''CREATE TABLE messages(id INTEGER PRIMARY KEY,role TEXT,chat_id TEXT,item_id TEXT,
                              notice_account TEXT,notice_at REAL,platform_ref TEXT,source_id TEXT,content TEXT);
            CREATE TABLE customer_conversation_scope(chat_id TEXT PRIMARY KEY,item_id TEXT,account_ref TEXT,scope TEXT);''')
        def push(index, scope='owned', role='user', owner=ref, stamp=None, mid=None, item='101'):
            with chat:
                cid = f'private-chat-{index}'
                chat.execute('INSERT INTO customer_conversation_scope VALUES(?,?,?,?)',(cid,item,owner,scope))
                chat.execute('INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?)',
                             (index,role,cid,item,owner,stamp if stamp is not None else start+1,
                              mid or f'private-mid-{index}',f'private-source-{index}','PRIVATE_BUYER_TEXT'))
        push(1,stamp=start-1)
        push(2,role='assistant')
        push(3,scope='foreign')
        push(4,owner='f'*16)
        push(5,scope='unknown',item='102')
        push(6,owner=None)  # history import
        self.fast_check(2)
        send.assert_not_called()
        push(7)
        push(8,mid='private-mid-7')  # redelivery of one platform message
        push(9)
        self.fast_check(3)
        self.assertEqual(send.call_count,3)
        self.assertEqual({call.args[1] for call in send.call_args_list},{'qq','wecom','smtp'})
        self.assertEqual(self.history()[0]['message'],'收到 2 条买家新消息，请在工作台查看')
        with chat:
            chat.execute("UPDATE customer_conversation_scope SET scope='owned' WHERE scope='unknown'")
        self.fast_check(3)
        self.assertEqual(send.call_count,6)
        self.assertEqual(self.history()[0]['message'],'收到 1 条买家新消息，请在工作台查看')
        self.tick(35)
        self.assertEqual(len(self.history()),2)
        for call in send.call_args_list:
            self.assertNotIn('PRIVATE_BUYER_TEXT',str(call.args[3]))
            self.assertNotIn('private-',str(call.args[3]))
        state = center._snapshot(self.db,self.scope)[2]
        self.assertNotIn('private-', state)
        self.assertNotIn('PRIVATE_BUYER_TEXT',state+str(self.history()))
        self.assert_private(str(self.history()))
        # A previous client cannot inadvertently clear a new event, but an
        # explicit switch-off is respected immediately, including across restart.
        self.assertTrue(self.save(revision=1,events={},channels={})['events']['buyer_message'])
        self.save(revision=2,events={'buyer_message':False},channels={})
        push(10,stamp=start+44)
        self.fast_check(4)
        self.save(revision=3,events={'buyer_message':True},channels={})
        self.fast_check(3)
        self.assertEqual(send.call_count,6)
        push(11,stamp=start+49)
        self.fast_check(3)
        self.assertEqual(send.call_count,9)
        push(12,scope='unknown',item='103',stamp=self.clock[0])
        self.fast_check(3)
        self.assertEqual(send.call_count,9)
        shop_sync.save_snapshot(1, {'version':1,'account_ref':ref,'nickname':'示例甲店',
            'products':[{'id':'103','title':'新商品'}]}, 'default')
        self.fast_check(3)
        self.fast_check(3)
        self.assertEqual(send.call_count,12)

    @patch.object(channels,'send',return_value=True)
    def test_worker_chat_store_imports_never_create_alerts(self, send):
        self.bind_seller()
        with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'worker'), *sys.path]):
            from context_manager import ChatContextManager
        self.save(events={'buyer_message':True}, channels={'smtp':{'enabled':True,'config':SMTP}})
        ref = shop_sync.account_ref({'unb':'87654'})
        store = ChatContextManager(db_path=str(self.home/'chat_history.db'), now_fn=lambda:self.clock[0])
        self.clock[0] += 1
        history = [{'role':'user','sender':'702','text':'PRIVATE_HISTORY','timestamp_ms':self.clock[0]*1000,
                    'mid':'990','content_type':'text','media':[]}]
        self.assertEqual(store.merge_inbox_history('601','101',ref,'702',history),1)
        self.fast_check(3)
        send.assert_not_called()
        self.assertTrue(store.add_message_by_chat('601','702','101','user','PRIVATE_IMAGE',source_id='msg-991',
                        content_type='image', notice_account=ref, notice_at=self.clock[0]))
        self.assertTrue(store.add_message_by_chat('601','87654','101','assistant','PRIVATE_REPLY',source_id='reply-991'))
        self.fast_check(3)
        self.fast_check(3)
        send.assert_called_once()
        self.assertEqual(self.history()[0]['kind'],'buyer_message')
        self.assertNotIn('PRIVATE', str(send.call_args.args[3])+str(self.history()))
        self.assertEqual(self.history()[0]['results'],{'smtp':'sent'})

    @patch.object(channels, 'send', return_value=True)
    def test_buyer_mail_details_opt_in_is_private_and_not_retroactive(self, send):
        self.bind_seller()
        from email import policy
        from email.parser import BytesParser
        import notification_smtp
        with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'worker'), *sys.path]):
            from context_manager import ChatContextManager
        store = ChatContextManager(db_path=str(self.home/'chat_history.db'), now_fn=lambda:self.clock[0])
        ref = shop_sync.account_ref({'unb':'87654'})
        def incoming(chat, user, body, mid, *, role='user', kind='text', ownership='owned', owner=ref):
            store.set_customer_conversation_scope(chat, '101', owner, ownership)
            store.add_message_by_chat(chat, user, '101', role, body, source_id=mid,
                content_type=kind, notice_account=owner, notice_at=self.clock[0])
        cfg = {'smtp':{'enabled':True,'config':SMTP},'qq':{'enabled':True,'config':QQ},
               'wecom':{'enabled':True,'config':WECOM}}
        prefs = self.save(events={'buyer_message':True}, channels=cfg, mail_details=True)
        self.assertFalse(prefs['mail_buyer_details'])
        incoming('chat-0','900012301','before-consent','m0')
        self.clock[0] += 2
        prefs = self.save(revision=1,events={'buyer_message':True}, channels={},mail_buyer_details=True)
        self.assertTrue(prefs['mail_buyer_details'])
        self.assertTrue(prefs['mail_details'])  # unrelated order setting must be preserved
        self.clock[0] += 2
        incoming('chat-1','900012302','这个还有吗？','m1')
        incoming('chat-2','900012303','可以马上发货吗？','m2')
        incoming('chat-1','900012302','https://cdn.example.com/PRIVATE_ATTACHMENT','m3',kind='image')
        incoming('chat-3','900012304','PRIVATE_REPLY','m4',role='assistant')
        incoming('chat-4','900012305','PRIVATE_FOREIGN','m5',ownership='foreign')
        incoming('chat-5','900012306','PRIVATE_OTHER','m6',owner='a'*16)
        self.fast_check(3)
        self.assertEqual(send.call_count,3)
        delivered = {c.args[1]:c.args[3] for c in send.call_args_list}
        detail = delivered['smtp'][0]['mail_detail']
        self.assertIn('示例甲店', detail)
        self.assertIn('买家 ID：900012302\n消息：这个还有吗？',detail)
        self.assertIn('买家 ID：900012303\n消息：可以马上发货吗？',detail)
        self.assertIn('买家 ID：900012302\n消息：[图片]',detail)
        self.assertIn('另有 1 条',detail)
        for forbidden in ('PRIVATE_', 'before-consent', '900012301', '900012304', '900012305', '900012306', 'chat-'):
            self.assertNotIn(forbidden,detail)
        mail = BytesParser(policy=policy.default).parsebytes(notification_smtp._message(SMTP['sender'],delivered['smtp']))
        self.assertIn('这个还有吗？', mail.get_content())
        self.assertNotIn('900012302',str(mail['Subject']))
        for channel in ('qq','wecom'):
            self.assertNotIn('mail_detail', delivered[channel][0])
        public = str(self.history()) + str(list(self.db.con.iterdump())) + str(self.client.get(URL).json())
        for secret in ('这个还有吗', '可以马上发货吗', '900012302', '900012303'):
            self.assertNotIn(secret, public)
        self.fast_check(3)
        self.assertEqual(send.call_count,3)
        self.assertTrue(self.save(revision=2,events={'buyer_message':True},channels={},mail_details=False)['mail_buyer_details'])
        incoming('chat-1','900012302','单独开启消息详情','m8')
        self.fast_check(3)
        self.assertIn('单独开启消息详情',send.call_args.args[3][0]['mail_detail'])
        replaced = self.save(revision=3,events={'buyer_message':True},channels={'smtp':cfg['smtp']})
        self.assertFalse(replaced['mail_buyer_details'])
        incoming('chat-1','900012302','after-reset','m7')
        self.fast_check(3)
        self.assertNotIn('mail_detail',send.call_args.args[3][0])

    def test_buyer_preview_limits_sensitive_data_and_headers(self):
        from notification_events import _message_preview
        def preview(content):
            return _message_preview({'user_id':'12345@goofish','content_type':'text','content':content})
        self.assertEqual(preview('还有吗\r\n明天能到吗'), '买家 ID：12345\n消息：还有吗 明天能到吗')
        for content in ('验证码：123456','提取码 abcd','token=unsafe','13500009999','test@example.com',
                        'https://example.com/private'):
            self.assertNotIn(content,preview(content))
        self.assertIn('完整内容请在工作台查看',preview('长'*501))
        self.assertNotIn('长'*501,preview('长'*501))

    @patch.object(channels, 'send', return_value=True)
    def test_detail_preferences_do_not_follow_new_mailboxes(self, send):
        self.bind_seller()
        previous = self.save(events={'stock_zero':True,'buyer_message':True}, mail_details=True,
                             mail_buyer_details=True, channels={'smtp':{'enabled':True,'config':SMTP}})
        self.assertTrue(previous['mail_details'] and previous['mail_buyer_details'])
        self.tick(1)
        send.assert_called_once()
        self.assertNotIn('mail_detail', send.call_args.args[3][0])
        updated = self.save(revision=1, events={'buyer_message':True}, channels={'smtp':{
            'enabled':True, 'config':dict(SMTP, recipients='replacement@example.org')}})
        self.assertFalse(updated['mail_details'] or updated['mail_buyer_details'])

    def test_mail_sealed_and_explicit_opt_in(self):
        smtp = {'smtp':{'enabled':True,'config':SMTP}}
        for invalid in ({'mail_details':1}, {'mail_buyer_details':'true'},
                        {'channels':{'smtp':{'enabled':True,'config':dict(SMTP,port='25')}}},
                        {'channels':{'smtp':{'enabled':True,'config':dict(SMTP,host='127.0.0.1')}}}):
            res = self.client.post(URL, json={**self.body, **invalid})
            self.assertEqual(res.status_code,400)
            self.assert_private(res.text)
        before = self.save(channels=smtp)
        self.assertFalse(before['mail_details'])
        self.assertEqual(before['channels']['smtp'],{'enabled':True,'configured':True})
        blob = center._snapshot(self.db,self.scope)[1]['smtp']
        self.assertEqual(center._open(self.ctx,self.scope,'smtp',blob),SMTP)
        with self.assertRaises(Exception):
            center._open(self.ctx,(1,12,'other'),'smtp',blob)
        self.assertFalse(self.client.get(URL,headers={'X-Shop-Account':'other'}).json()['channels']['smtp']['configured'])
        self.assert_private(str(list(self.db.con.iterdump())))
        self.save(revision=1,channels={'smtp':{'enabled':False}})
        self.assertEqual(center._snapshot(self.db,self.scope)[1]['smtp'],blob)
        self.save(revision=2,channels={'smtp':{'enabled':False,'clear':True}})
        self.assertNotIn('smtp',center._snapshot(self.db,self.scope)[1])

    @patch.object(channels,'send',return_value=True)
    def test_payment_and_confirmed_shipment_fast_dedup_and_private_details(self,send):
        self.bind_seller()
        self.save(events={'new_order':True,'order_paid':True,'delivery_success':True}, mail_details=True,
                  channels={'smtp':{'enabled':True,'config':SMTP},'qq':{'enabled':True,'config':QQ}})
        now = self.clock[0]
        with self.trades:
            self.trades.executemany('''INSERT INTO trades(order_id,item_id,buyer_id,title,state,amount,created_at,orders_at,observed_at)
                VALUES (?,'101','secret-buyer','演示商品','awaiting_payment','9.90',?,?,?)''',
                [('80001',now-86400,now,now),('80002',now+1,now+1,now+1)])
        self.fast_check(2)
        self.assertEqual([r['kind'] for r in self.history()],['new_order'])
        self.assertEqual(send.call_count,2)
        with self.delivery:
            self.delivery.execute('''INSERT INTO delivery_events(order_key,platform_order_id,item_id,notice_item_id,status,
                   platform_status,paid_amount,delivery_type,event_at,created_at,verified_at,delivered_at)
                   VALUES('secret-id','80002','101','101','delivered','2','9.9','redeem',?,?,?,?)''', (now+2,)*4)
        self.fast_check(1)
        self.assertEqual([r['kind'] for r in self.history()],['order_paid','new_order'])
        self.fast_check(1)
        self.assertEqual(send.call_count,4)
        with self.trades:
            self.trades.execute("UPDATE trades SET state='shipped', paid_at=? WHERE order_id='80002'",(now+3,))
        with self.delivery:
            self.delivery.execute('UPDATE delivery_events SET platform_shipped_at=?',(now+4,))
        self.fast_check(1)
        self.assertEqual([r['kind'] for r in self.history()],['delivery_success','order_paid','new_order'])
        self.assertEqual(send.call_count,6)
        sent = {call.args[1]:call.args[3] for call in send.call_args_list[-2:]}
        self.assertNotIn('mail_detail',sent['qq'][0])
        text = sent['smtp'][0]['mail_detail']
        for phrase in ('演示商品','示例甲店','¥9.9','卡密','北京时间'):
            self.assertIn(phrase,text)
        self.assertNotIn('secret-',str(sent))
        self.assertNotIn('80002',text)
        self.assertNotIn('演示商品',str(self.history()))
        self.assertNotIn('secret-',str(self.history()))
        self.assert_private(str(self.history()))
        self.fast_check(200)
        self.assertEqual(send.call_count,6)

    @patch.object(channels,'send',return_value=True)
    def test_same_timestamp_burst_muted_history_and_rebinding(self, send):
        self.bind_seller()
        self.save(events={'order_paid':True},channels={'smtp':{'enabled':True,'config':SMTP}})
        now = self.clock[0]
        with self.trades:
            self.trades.executemany('''INSERT INTO trades(order_id,state,paid_at,orders_at,observed_at)
                  VALUES(?,'awaiting_shipment',?,?,?)''',[(str(i),now+1,now+2,now+2) for i in range(1,206)])
        self.fast_check(3)
        self.fast_check(3)
        self.fast_check(3)
        self.assertEqual(send.call_count,2)
        self.assertEqual([r['message'] for r in self.history()],['有 5 笔订单已付款','有 200 笔订单已付款'])
        self.assertNotIn('mail_detail',send.call_args.args[3][0])
        self.save(revision=1,enabled=False,channels={})
        with self.trades:
            self.trades.execute("INSERT INTO trades(order_id,state,paid_at,orders_at,observed_at) VALUES('301','completed',?,?,?)",(now+10,)*3)
        self.tick(10)
        self.save(revision=2,events={'order_paid':True},channels={})
        self.fast_check(10)
        self.assertEqual(send.call_count,2)
        self.db.update_shop_account(1,11,account_ref='0'*16)
        self.assertEqual(self.client.get(URL).json()['channels']['smtp'], {'enabled':False,'configured':False})
        self.assertEqual(self.client.post(URL+'/test',json={'channel':'smtp','revision':3}).status_code,400)
        self.assertEqual(send.call_count,2)

    @patch.object(channels, 'send', return_value=True)
    def test_late_order_page_and_atomic_cursor(self, send):
        self.bind_seller()
        self.save(events={'new_order':True}, channels={'smtp':{'enabled':True,'config':SMTP}}, mail_details=True)
        start = self.clock[0]
        def record(oid, stamp):
            with self.trades:
                self.trades.execute('''INSERT INTO trades(order_id,title,state,created_at,orders_at,observed_at)
                    VALUES(?,?,'awaiting_payment',?,?,?)''', (oid,'private@example.com',stamp,stamp,stamp))
        record('7001', start+12)
        self.fast_check(15)
        record('7002', start+4)
        record('7003', start-1)
        self.tick(30)
        self.tick(30)
        self.assertEqual(send.call_count, 2)
        self.assertNotIn('private@example.com',str(send.call_args.args[3]))
        self.assertEqual([i['message'] for i in self.history()],['收到 1 笔新订单']*2)
        # A delayed sender cannot submit after the account generation changes.
        with patch.object(channels,'send') as transport:
            def changed(*args, before_send=None, **kwargs):
                with self.db.con:
                    self.db.con.execute('UPDATE shop_accounts SET generation=generation+1 WHERE id=11')
                before_send()
                self.fail('stale SMTP attempt')
            transport.side_effect = changed
            record('7004', start+80)
            self.fast_check(10)
            self.assertEqual(self.history()[0]['results'], {'smtp':'cancelled'})
            transport.assert_called_once()

    @patch.object(channels, 'send', return_value=True)
    def test_late_old_client_save_and_same_account_after_reconnect(self, send):
        self.bind_seller()
        self.save(events={'order_paid':True,'delivery_success':True},channels={'smtp':{'enabled':True,'config':SMTP}},
                  mail_details=True)
        before = self.client.get(URL).json()
        # The pre-SMTP UI doesn't submit unknown keys on its next save.
        after = self.save(revision=1, events={'new_order':True}, channels={'qq':{'enabled':False}})
        self.assertTrue(after['events']['order_paid'] and after['events']['delivery_success'])
        self.assertTrue(after['mail_details'] and after['channels']['smtp']['enabled'])
        self.assertEqual(before['channels'],after['channels'])
        self.fast_check(1)
        self.assertFalse(self.history())
        send.assert_not_called()

    def test_mail_receipt_unknown_never_causes_resend(self):
        self.save(channels={'smtp':{'enabled':True,'config':SMTP}})
        with patch.dict(os.environ,SAAS_TESTING='0'), patch('notification_smtp.deliver',return_value='smtp_unknown') as smtp:
            res = self.client.post(URL+'/test',json={'channel':'smtp','revision':1})
            self.assertEqual(res.json(),{'ok':False,'reason':'smtp_unknown'})
            self.assertEqual(self.history()[0]['results'],{'smtp':'unknown'})
            self.assert_private(str(self.history()))
            self.assertEqual(self.client.post(URL+'/test',json={'channel':'smtp','revision':1}).status_code,429)
            smtp.assert_called_once()

    def test_lifecycle(self):
        center.start(self.ctx)
        self.assertIsNone(center._thread)
        with patch.dict(os.environ, SAAS_TESTING='0'), patch.object(threading, 'excepthook') as failed:
            try:
                center.start(self.ctx)
                thread = center._thread
                center.start(self.ctx)
                self.assertIs(thread,center._thread)
                self.assertTrue(thread.is_alive())
            finally:
                center.stop()
            self.assertFalse(thread.is_alive())
            failed.assert_not_called()


@patch.dict(os.environ, SAAS_TESTING='0')
class Adapters(Offline):
    def setUp(self):
        super().setUp()
        self.block_network()

    def test_validation_strict_fields_and_fixed_endpoints(self):
        self.assertEqual(channels.CHANNELS, ('wecom', 'qq', 'smtp'))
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
