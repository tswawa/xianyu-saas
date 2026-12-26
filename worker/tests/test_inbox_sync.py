"""Exercise delayed scope, recent seller history and the registered socket offline."""
import asyncio
import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from main import XianyuLive
import inbox_sync


OWNER = '777'
PEER = '888'
CID = '444'
ITEM = '12345'
REF = hashlib.sha256(OWNER.encode()).hexdigest()[:16]


def history(mid, text='你好', offset=0, sender=PEER, cid=CID):
    raw = json.dumps({'contentType': 1, 'text': {'text': text}}).encode()
    return {'msgStatus': 1, 'message': {'messageId': str(mid), 'cid': cid+'@goofish',
        'sender': {'uid': sender+'@goofish'}, 'displayStyle': 1,
        'createAt': int(time.time()*1000)-10000+offset,
        'content': {'contentType': 101, 'custom': {'data':base64.b64encode(raw).decode()}}}}


def record(last=None, seller=OWNER, peer=PEER, item=ITEM, cid=CID):
    return {'type':1, 'singleChatUserConversation': {'singleChatConversation': {
        'cid':cid+'@goofish', 'pairFirst':peer+'@goofish', 'pairSecond':OWNER+'@goofish',
        'extension':{'itemId':item,'itemSellerId':seller}}, 'lastMessage':last}}


def push(mid='990', item=ITEM):
    details = {'senderUserId':PEER,'messageId':mid,'reminderContent':'你好'}
    if item:
        details['itemId'] = item
    return {'1':{'2':CID+'@goofish','5':int(time.time()*1000),'10':details}}


class InboxSyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.private('products_config.json', {'version':1,'types':[]})
        self.private('reply_rules.json', {'version':1,'rules':[{'id':'greeting','keywords':['你好'],'reply':'您好'}]})
        self.private('automation_settings.json', {'version':1,'enabled':True,'rules_enabled':True})
        self.snapshot([])
        self.enterContext(patch.dict(os.environ, {'AUTOMATION_SETTINGS_FILE':str(self.root/'automation_settings.json'),
                                                  'REPLY_RULES_FILE':str(self.root/'reply_rules.json')}))
        api = SimpleNamespace(session=SimpleNamespace(cookies={}), get_message_head_info=Mock(
            return_value={'data':{'commonData':{'itemId':ITEM, 'supportPCTrade':True}}}))
        self.agent = XianyuLive('unb='+OWNER+'; test=offline', api_client=api, data_dir=str(self.root),
                               products_config_path=str(self.root/'products_config.json'), automation_mode='rules')
        self.agent.send_text_reliably = AsyncMock()
        self.sync = self.agent.inbox_sync
        self.store = self.agent.delivery_store
        self.context = self.agent.context_manager
        self.ws = SimpleNamespace(send=AsyncMock())

    def private(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value),encoding='utf8')
        path.chmod(0o600)

    def snapshot(self, ids):
        self.private('shop_snapshot.json',{'version':1,'account_ref':REF,'products':[{'id':i} for i in ids]})

    def connect(self):
        self.agent.ws = self.ws
        self.agent.connection_ready.set()

    def messages(self):
        with closing(sqlite3.connect(self.context.db_path)) as con:
            return con.execute('SELECT role,content FROM messages ORDER BY id').fetchall()

    def live_notices(self):
        with closing(sqlite3.connect(self.context.db_path)) as con:
            return con.execute('SELECT role,notice_account,notice_at FROM messages WHERE notice_account IS NOT NULL').fetchall()

    async def test_only_live_buyer_messages_generate_notice_markers(self):
        self.snapshot([ITEM])
        self.agent.enter_manual_mode(CID)
        seller = push('801')
        seller['1']['10']['senderUserId'] = OWNER
        await self.agent._process_chat_message(seller)
        expired = push('802')
        expired['1']['5'] -= self.agent.message_expire_time + 60000
        await self.agent._process_chat_message(expired)
        with patch.object(self.agent,'is_system_message',return_value=True):
            await self.agent._process_chat_message(push('803'))
        self.assertFalse(self.live_notices())
        buyer = push('804')
        await self.agent._process_chat_message(buyer)
        await self.agent._process_chat_message(buyer)
        self.assertEqual(self.live_notices(), [('user',REF,buyer['1']['5']/1000)])
        self.agent.send_text_reliably.assert_not_awaited()

    async def test_first_message_before_product_sync_recovers_once(self):
        event=self.store.record_inbound_event('event-1','chat:'+CID,push())
        await self.agent._run_inbound_chat_worker(event.chat_id)
        self.assertEqual(self.messages(),[('user','你好')])
        self.agent.send_text_reliably.assert_not_awaited()
        hint=json.loads((self.root/'catalog_refresh.json').read_text())
        self.assertEqual(set(hint),{'account_ref','version','requested_at'})
        self.assertEqual(hint['account_ref'],REF)
        self.assertEqual(len(self.store.pending_inbound_events()),1)
        self.snapshot([ITEM])
        self.store.now_fn=lambda:time.time()+10
        await self.agent._run_inbound_chat_worker(event.chat_id)
        await self.agent._run_inbound_chat_worker(event.chat_id)
        self.assertEqual(self.context.get_customer_conversation_scope(CID,ITEM,REF)['scope'],'owned')
        self.assertEqual(len(self.store.pending_inbound_events()),0)
        self.assertEqual(self.messages().count(('user','你好')),1)
        self.assertEqual(len(self.live_notices()),1)
        self.agent.send_text_reliably.assert_awaited_once()

    async def test_unconfirmed_is_bounded_and_never_sends_old_messages(self):
        event=self.store.record_inbound_event('event-1','chat:'+CID,push())
        await self.agent._run_inbound_chat_worker(event.chat_id)
        self.store.now_fn=lambda:time.time()+130
        await self.agent._run_inbound_chat_worker(event.chat_id)
        self.assertFalse(self.store.pending_inbound_events())
        self.assertEqual(self.store.dead_letter_inbound_count(),0)
        self.agent.send_text_reliably.assert_not_awaited()
        self.assertEqual(self.messages(),[('user','你好')])

    async def test_delayed_identity_without_item_does_not_duplicate_first_push(self):
        event = self.store.record_inbound_event('no-item', 'chat:'+CID, push(item=''))
        await self.agent._run_inbound_chat_worker(event.chat_id)
        self.assertEqual(self.messages(), [('user', '你好')])
        self.connect()
        self.sync._read = AsyncMock(return_value=[record()])
        self.store.now_fn = lambda: time.time()+8
        await self.agent._run_inbound_chat_worker(event.chat_id)
        self.assertEqual(self.context.latest_item_id_by_chat(CID), ITEM)
        self.assertEqual(self.messages().count(('user', '你好')), 1)
        self.agent.send_text_reliably.assert_awaited_once()
        self.assertFalse(self.store.pending_inbound_events())

    async def test_recovered_listing_after_deadline_never_replies(self):
        event = self.store.record_inbound_event('late', 'chat:'+CID, push())
        await self.agent._run_inbound_chat_worker(event.chat_id)
        self.snapshot([ITEM])
        self.store.now_fn = lambda: time.time()+130
        await self.agent._run_inbound_chat_worker(event.chat_id)
        self.assertFalse(self.store.pending_inbound_events())
        self.agent.send_text_reliably.assert_not_awaited()

    async def test_seller_response_while_waiting_wins_before_earlier_push(self):
        event = self.store.record_inbound_event('question', 'chat:'+CID, push())
        await self.agent._run_inbound_chat_worker(event.chat_id)
        response = push('991')
        response['1']['10'].update(senderUserId=OWNER, reminderContent='已经人工回复')
        self.store.record_inbound_event('answer', event.chat_id, response)
        self.snapshot([ITEM])
        self.store.now_fn = lambda: time.time()+10
        for _ in range(2):
            await self.agent._run_inbound_chat_worker(event.chat_id)
        self.assertFalse(self.store.pending_inbound_events())
        self.assertEqual(self.messages(), [('user','你好'), ('assistant','已经人工回复')])
        self.agent.send_text_reliably.assert_not_awaited()

    async def test_history_answer_during_wait_blocks_reply_and_deduplicates_live_first(self):
        event = self.store.record_inbound_event('live', 'chat:'+CID, push())
        await self.agent._run_inbound_chat_worker(event.chat_id)
        self.connect()
        # Even with a platform clock ahead of local receipt time, ID wins.
        first = history('990', offset=12000)
        answer = history('991', '已人工处理', offset=13000, sender=OWNER)
        self.sync._read = AsyncMock(return_value={'userMessageModels':[answer, first]})
        self.assertEqual(await self.sync._merge(self.ws, record(answer)), 1)
        self.store.now_fn = lambda: time.time()+8
        await self.agent._run_inbound_chat_worker(event.chat_id)
        self.assertFalse(self.store.pending_inbound_events())
        self.assertEqual(self.messages(), [('user','你好'), ('assistant','已人工处理'), ('assistant_no_reply','')])
        self.agent.send_text_reliably.assert_not_awaited()

    async def test_verified_foreign_is_not_overridden_by_catalog(self):
        self.context.set_customer_conversation_scope(CID, ITEM, REF, 'foreign')
        self.snapshot([ITEM])
        await self.agent._process_chat_message(push())
        self.assertEqual(self.context.get_customer_conversation_scope(CID, ITEM, REF)['scope'], 'foreign')
        self.agent.send_text_reliably.assert_not_awaited()

    async def test_manual_takeover_during_wait_never_auto_replies(self):
        event = self.store.record_inbound_event('takeover', 'chat:'+CID, push())
        await self.agent._run_inbound_chat_worker(event.chat_id)
        self.agent.enter_manual_mode(CID)
        self.snapshot([ITEM])
        self.store.now_fn = lambda: time.time()+8
        await self.agent._run_inbound_chat_worker(event.chat_id)
        self.assertFalse(self.store.pending_inbound_events())
        self.agent.send_text_reliably.assert_not_awaited()

    async def test_websocket_identity_and_missing_item(self):
        self.connect()
        self.sync._read=AsyncMock(return_value=[record()])
        await self.agent._process_chat_message(push(item=''))
        self.sync._read.assert_awaited_once_with(self.ws,inbox_sync.BY_IDS,[[CID+'@goofish']])
        self.agent.send_text_reliably.assert_awaited_once()
        self.assertEqual(self.context.latest_item_id_by_chat(CID),ITEM)

    async def test_history_only_merges_owned_conversations_and_never_replies(self):
        self.connect()
        first=history('990')
        own=history('991','已回答',2000,OWNER)
        page={'userConvs':[record(own),record(first,seller=PEER),record(first,seller='999')]}
        invalid = history('993','撤回')
        invalid['msgStatus']=2
        self.sync._read=AsyncMock(side_effect=[page,{'userMessageModels':[own,first,first,invalid,
            history('994',cid='450'),history('995',sender='987')]},page])
        await self.sync.scan(self.ws)
        await self.sync.scan(self.ws)
        self.assertEqual(self.sync._read.await_count,3)
        self.assertEqual(self.messages(), [('user','你好'),('assistant','已回答')])
        self.assertFalse(self.live_notices())
        self.assertEqual(self.context.get_customer_conversation_scope(CID,ITEM,REF)['scope'],'owned')
        await self.agent._process_chat_message(push())
        self.assertEqual(len(self.messages()),2)
        self.agent.send_text_reliably.assert_not_awaited()
        self.assertFalse(self.store.pending_inbound_events())

    async def test_scope_binding_and_explicit_non_seller(self):
        self.connect()
        self.sync._read=AsyncMock(side_effect=[[record(peer='456')],[record(item='666')],[record(seller=PEER)]])
        self.assertIsNone(await self.sync.identify(CID,PEER,ITEM))
        self.assertIsNone(await self.sync.identify(CID,PEER,ITEM))
        self.assertEqual(self.sync._read.await_count, 1)  # identity lookup cooldown
        self.sync.identity_retry.clear()
        self.assertIsNone(await self.sync.identify(CID,PEER,ITEM))
        self.sync.identity_retry.clear()
        await self.agent._process_chat_message(push())
        self.assertEqual(self.context.get_customer_conversation_scope(CID,ITEM,REF)['scope'],'foreign')
        self.agent.send_text_reliably.assert_not_awaited()
        self.assertEqual(await self.sync._merge(self.ws,record(history('990'))),0)

    async def test_disconnect_cleans_pending_rpc_and_reconnect_sees_latest(self):
        self.connect()
        sent = asyncio.Event()
        self.ws.send.side_effect = lambda _: sent.set()
        pending = asyncio.create_task(self.sync.scan(self.ws))
        await asyncio.wait_for(sent.wait(), 1)
        self.sync.disconnect(self.ws)
        with self.assertRaises(ConnectionError):
            await pending
        self.assertFalse(self.sync.pending)
        self.ws = SimpleNamespace(send=AsyncMock())
        self.connect()
        first = history('990')
        self.sync._read = AsyncMock(side_effect=[{'userConvs':[record(first)]}, {'userMessageModels':[first]}])
        with patch('inbox_sync.time.time', return_value=time.time()+65):
            await self.sync.scan(self.ws)
        self.assertEqual(self.messages(), [('user','你好')])
        self.agent.send_text_reliably.assert_not_awaited()

    async def test_transport_correlates_socket_and_mid(self):
        self.connect()
        async def respond(raw):
            request=json.loads(raw)
            self.assertEqual(request['lwp'],inbox_sync.NEWEST)
            packet={'code':200,'headers':request['headers'],'body':{'userConvs':[]}}
            self.assertFalse(self.sync.resolve(object(),packet))
            self.assertFalse(self.sync.resolve(self.ws,dict(packet,headers={'mid':'wrong'})))
            self.assertTrue(self.sync.resolve(self.ws,packet))
        self.ws.send.side_effect=respond
        await self.sync.scan(self.ws)
        self.assertFalse(self.sync.pending)
        with self.assertRaises(ConnectionError):
            await self.sync._read(self.ws,'/unsupported',[])
        self.ws.send.assert_awaited_once()

    async def test_rejection_pauses_reads_without_disrupting_live_socket(self):
        self.connect()
        async def reject(raw):
            self.sync.resolve(self.ws, {'code':403,'headers':json.loads(raw)['headers']})
        self.ws.send.side_effect=reject
        with self.assertRaises(ConnectionError):
            await self.sync.scan(self.ws)
        self.assertIsNone(await self.sync.identify(CID,PEER,ITEM))
        self.assertTrue(self.agent.connection_ready.is_set())
        self.ws.send.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
