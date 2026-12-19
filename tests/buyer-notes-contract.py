#!/usr/bin/env python3
"""Offline FastAPI contract for buyer annotations and selected FAQ history."""

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
import buyer_notes
import records
import shop_sync
from account_storage import AccountStorage
from ai_customer_service import AIServiceError


REF = hashlib.sha256(b'87654321').hexdigest()[:16]
BASE = '/api/bot/conversations/'
NOTE = BASE + 'first/buyer-note'
PREVIEW = BASE + 'first/faq-messages'
DRAFT = BASE + 'first/faq-draft'
NOTE_MAP = '/api/bot/buyer-notes/map'
SAVE = {'note': '  仅店主可见  ', 'tags': [' VIP ', 'vip', '复购'], 'expected_revision': 0}
SELECTION = {'item_id': '100001', 'message_ids': [3, 2]}


@contextmanager
def fixture_db(path):
    with closing(sqlite3.connect(path)) as db, db:
        yield db


def seed(storage, uid, key):
    root = storage.ensure_account_dir(uid, key)
    storage.write_text(uid, key, 'cookies.txt', 'unb=87654321; _m_h5_tk=fixture; cookie2=test')
    storage.write_text(uid, key, 'shop_snapshot.json', json.dumps({
        'account_ref': REF, 'version': 1, 'nickname': 'fixture',
        'products': [{'id': item, 'description': 'unreviewed product text'} for item in ('100001', '100002')],
    }))
    with fixture_db(root / 'chat_history.db') as db:
        db.executescript('''
            CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id TEXT, user_id TEXT, item_id TEXT,
                                   role TEXT, content TEXT, source_id TEXT, content_type TEXT DEFAULT 'text');
            CREATE TABLE customer_conversation_scope(chat_id TEXT, item_id TEXT, account_ref TEXT, scope TEXT);
            CREATE TABLE conversation_peer_names(chat_id TEXT, peer_id TEXT, nickname TEXT);
            INSERT INTO conversation_peer_names VALUES ('first', 'peer-42', '测试买家');
        ''')
        db.execute("INSERT INTO customer_conversation_scope VALUES ('foreign', '100001', ?, 'foreign')", (REF,))
        db.executemany('''INSERT INTO messages(chat_id,user_id,item_id,role,content) VALUES (?,?,?,?,?)''', [
            ('first', 'peer-42', '100002', 'user', '其他商品的消息'),
            ('first', 'peer-42', '100001', 'user', '测试买家 peer-42 能否离线阅读？138 0000 1234 a@demo.test'),
            ('first', '87654321', '100001', 'assistant', '可以离线阅读。'),
            ('first', '87654321', '100001', 'assistant', '未选择的回复'),
            ('again', 'peer-42', '100002', 'user', '另一个会话'),
            ('other', 'peer-43', '100001', 'user', '另一位买家'),
            ('foreign', 'peer-42', '100001', 'user', '外店消息'),
            ('ambiguous', 'peer-42', '100001', 'user', '甲'),
            ('ambiguous', 'peer-43', '100001', 'user', '乙'),
            ('seller', '87654321', '100001', 'user', '本店'),
            ('outgoing', '87654321', '100001', 'assistant', '没有买家'),
            ('first', '87654321', '100001', 'assistant_pending', '未发出'),
            ('first', '87654321', '100001', 'assistant', '发你这份\n特殊课程内部讲义\n答题参考章节'),
            ('first', 'peer-42', '100001', 'user', '引用的 特殊课程 内部讲义'),
            ('first', '87654321', '100001', 'assistant', '这是 plum-rose'),
            ('first', 'peer-42', '100001', 'user', 'PLUM rose 无效'),
            ('first', 'someone-else', '100001', 'assistant', '错误发送人'),
            ('first', 'peer-42', '100001', 'user', '微信号：fixture'),
            ('first', '87654321', '100001', 'assistant', 'https://example.test/private?pwd=321'),
            ('first', 'peer-42', '100001', 'user', '收件人张三 地址测试市测试路1号'),
            ('first', '87654321', '100001', 'assistant', 'Cookie: unb=123; api_key=sk-fake'),
            ('first', 'peer-42', '100001', 'user', '卡密 1234 提取码: ABCD'),
            ('first', 'peer-42', '100001', 'user', '订单号：123456789 身份证 12345678901234567X'),
            ('first', 'peer-42', '100001', 'user', 'Bearer ABCDEF'),
        ])
        db.execute("INSERT INTO messages VALUES (25,'first','87654321','100001','assistant','系统已发','order:xyz','text')")
        db.execute("INSERT INTO messages VALUES (26,'first','peer-42','100001','user','图片内容',NULL,'image')")
    with fixture_db(root / 'delivery_state.db') as db:
        db.executescript('''
            CREATE TABLE chat_bindings(chat_id TEXT, buyer_id TEXT, item_id TEXT, conflicted INTEGER);
            INSERT INTO chat_bindings VALUES ('first','peer-42','100001',0);
            CREATE TABLE delivery_events(delivery_payload TEXT, status TEXT);
            INSERT INTO delivery_events VALUES ('特殊课程内部讲义
答题参考章节','delivered');
            CREATE TABLE inventory(secret TEXT, status TEXT);
            INSERT INTO inventory VALUES ('plum-rose', 'used');
        ''')
    return root


class FakeAI:
    def __init__(self):
        self.calls = []
        self.answer = '问：支持离线阅读吗？\n答：支持。'

    def _chat(self, scope, messages, **kwargs):
        self.calls.append((scope, messages))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def user(request: Request):
    if request.headers.get('x-user') == 'none':
        raise HTTPException(401)
    return {'id': int(request.headers.get('x-user', '7')), 'denied': request.headers.get('deny')}


def current_shop(request: Request, owner=Depends(user)):
    key = request.headers.get('x-shop-account', 'default')
    if key not in ('default', 'second'):
        raise HTTPException(404)
    return {'id': owner['id'] * 10 + (key == 'second'), 'account_key': key, 'account_ref': REF}


def require(owner, name):
    if owner['denied'] == name:
        raise HTTPException(403)


class BuyerNotesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, SAAS_TENANTS_DIR=temp.name))
        self.enterContext(patch.object(records, 'TENANTS_ROOT', temp.name))
        self.enterContext(patch.object(shop_sync, 'TENANTS_ROOT', temp.name))
        storage = AccountStorage(temp.name)
        self.root = seed(storage, 7, 'default')
        seed(storage, 7, 'second')
        seed(storage, 8, 'default')
        self.ai = FakeAI()
        self.ctx = SimpleNamespace(
            Auth=SimpleNamespace(current_user=user), current_shop_account=current_shop, records=records,
            ai_service=self.ai, AIServiceError=AIServiceError, _require_permission=require,
            _ai_scope=lambda u, a: (u['id'], a['id'], a['account_key']), _conversation_path_id=str.strip,
            read_secret=lambda uid, name, key: storage.read_text(uid, key, name),
            load_verified_snapshot=shop_sync.load_verified_snapshot,
        )
        self.client = self.new_client()

    def new_client(self):
        app = FastAPI()
        app.include_router(buyer_notes.router(self.ctx))
        return self.enterContext(TestClient(app))

    def test_persistence_scope_revision_and_map(self):
        self.assertEqual(self.client.get(NOTE).json()['revision'], 0)
        saved = self.client.put(NOTE, json=SAVE)
        self.assertEqual(saved.json(), {'note': '仅店主可见', 'revision': 1, 'tags': ['VIP', '复购'], 'item_id': '100001'})
        self.assertEqual(saved.headers['cache-control'], 'no-store')
        self.assertEqual(self.new_client().get(BASE + 'again/buyer-note').json()['note'], '仅店主可见')
        self.assertEqual(self.client.get(BASE + 'other/buyer-note').json()['note'], '')
        for headers in ({'x-shop-account': 'second'}, {'x-user': '8'}):
            self.assertEqual(self.client.get(NOTE, headers=headers).json()['note'], '')
        result = self.client.post(NOTE_MAP, json={'chat_ids': ['first', 'again', 'other', 'foreign', 'absent', 'ambiguous']})
        self.assertEqual(set(result.json()['notes']), {'first', 'again'})
        self.assertNotIn('peer-42', result.text)
        self.assertEqual(self.client.put(NOTE, json=SAVE).status_code, 409)
        self.assertEqual(self.client.put(NOTE, json={'note': '', 'tags': [], 'expected_revision': 1}).json()['revision'], 2)
        self.assertEqual(self.client.put(NOTE, json=SAVE).status_code, 409)
        self.assertEqual(self.client.get(NOTE).json()['tags'], [])

    def test_identity_validation_and_permission(self):
        for chat in ['absent', 'foreign', 'outgoing', 'ambiguous', 'seller']:
            path = BASE + chat
            self.assertEqual(self.client.get(path + '/buyer-note').status_code, 404)
            self.assertEqual(self.client.put(path + '/buyer-note', json=SAVE).status_code, 404)
            self.assertEqual(self.client.post(path + '/faq-draft', json=SELECTION).status_code, 404)
        for invalid in [{'buyer_id': 'peer-43'}, {'tags': ['  ']}, {'tags': ['a']*11}, {'note': '字'*1001},
                        {'tags': ['x'*21]}, {'expected_revision': True}]:
            self.assertIn(self.client.put(NOTE, json={**SAVE, **invalid}).status_code, (400, 422))
        self.assertEqual(self.client.get(NOTE, headers={'x-user': 'none'}).status_code, 401)
        self.assertEqual(self.client.get(NOTE, headers={'x-shop-account': 'unknown'}).status_code, 404)
        self.assertEqual(self.client.put(NOTE, json=SAVE, headers={'deny': 'records.read'}).status_code, 403)
        for permission in ['records.read', 'automation.ai']:
            self.assertEqual(self.client.get(PREVIEW, headers={'deny': permission}).status_code, 403)
            self.assertEqual(self.client.post(DRAFT, json=SELECTION, headers={'deny': permission}).status_code, 403)
        self.assertFalse(self.ai.calls)

    def test_only_filtered_selected_history_reaches_ai(self):
        self.client.put(NOTE, json=SAVE)
        preview = self.client.get(PREVIEW).json()
        self.assertEqual([m['id'] for m in preview['messages']], [2, 3, 4], preview)
        self.assertFalse(self.ai.calls)
        response = self.client.post(DRAFT, json=SELECTION)
        self.assertEqual(response.json(), {'content': '问:支持离线阅读吗?\n答:支持。', 'saved': False,
                                           'review_required': True, 'item_id': '100001'})
        [(scope, messages)] = self.ai.calls
        self.assertEqual(scope, (7, 70, 'default'))
        self.assertIn('FAQ', messages[0]['content'])
        lines = json.loads(messages[1]['content'])
        self.assertIn('能否离线阅读', lines[0]['买家'])
        self.assertEqual(lines[1], {'卖家': '可以离线阅读。'})
        self.assertNotIn('未选择', str(messages))
        for forbidden in ['仅店主可见', 'VIP', '测试买家', '87654321', 'first', '100001', 'peer-42', '138', '1234',
                          'demo.test', 'plum', '讲义', 'unreviewed product text', 'sk-fake']:
            self.assertNotIn(forbidden, str(messages) + str(preview['messages']))
        self.assertFalse((self.root / 'ai_knowledge').exists())
        self.assertEqual(self.client.post(DRAFT, json=SELECTION, headers={'x-shop-account': 'second'}).status_code, 200)
        self.assertEqual(self.ai.calls[-1][0], (7, 71, 'second'))

    def test_untrusted_and_stale_selection_cannot_invoke_ai(self):
        for change in [{'item_id': '100002'}, {'item_id': '999999'}, {'message_ids': [2, 2]},
                       {'message_ids': []}, {'message_ids': [True]}, {'message_ids': [2] * 41},
                       {'content': 'arbitrary input'}, {'source_text': 'arbitrary input'}, {'buyer_id': 'other'}]:
            self.assertIn(self.client.post(DRAFT, json={**SELECTION, **change}).status_code, (404, 409, 422))
        for bad_id in [1, 5, 6, 7, 999, *range(12, 27)]:
            result = self.client.post(DRAFT, json={**SELECTION, 'message_ids': [2, bad_id]})
            self.assertEqual(result.status_code, 409, (bad_id, result.text))
        self.assertEqual(self.client.get(PREVIEW).status_code, 200)
        with fixture_db(self.root / 'delivery_state.db') as db:
            db.execute("INSERT INTO delivery_events VALUES ('可以离线阅读。','delivered')")
        self.assertEqual(self.client.post(DRAFT, json=SELECTION).status_code, 409)
        with fixture_db(self.root / 'delivery_state.db') as db:
            db.execute('UPDATE chat_bindings SET conflicted=1')
        self.assertEqual(self.client.get(PREVIEW).status_code, 404)
        (self.root / 'delivery_state.db').unlink()
        self.assertEqual(self.client.post(DRAFT, json=SELECTION).status_code, 503)
        self.assertFalse(self.ai.calls)

    def test_verified_snapshot_and_output_guards(self):
        for answer in ['特殊课程内部讲义', 'plum-rose', '密码: EXAMPLE', AIServiceError('response_invalid', 502, 'PRIVATE')]:
            self.ai.answer = answer
            response = self.client.post(DRAFT, json=SELECTION)
            self.assertEqual(response.status_code, 502)
            self.assertNotIn('PRIVATE', response.text)
        with fixture_db(self.root / 'chat_history.db') as db:
            db.execute("INSERT INTO customer_conversation_scope VALUES ('first','100001',?,'owned')", (REF,))
        (self.root / 'shop_snapshot.json').unlink()
        self.assertEqual(self.client.get(NOTE).status_code, 200)
        self.assertEqual(self.client.post(DRAFT, json=SELECTION).status_code, 404)
        self.assertEqual(len(self.ai.calls), 4)


if __name__ == '__main__':
    unittest.main(verbosity=2)
