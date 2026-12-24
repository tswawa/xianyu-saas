"""Read recent seller conversations over the Worker's registered IM connection.

The ordinary receive loop owns recv(). Queries never send messages, mark chats
read, or dispatch historical content into automation or fulfillment.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import re
import time

from loguru import logger

import trade_sync
from utils.xianyu_utils import generate_mid

NEWEST = '/r/Conversation/listNewestPagination'
BY_IDS = '/r/Conversation/getByCids'
HISTORY = '/r/MessageManager/listUserMessages'
FIRST = 9007199254740991
PAGE_SIZE = 50
HISTORY_SIZE = 20


def _id(value):
    if isinstance(value, dict):
        value = value.get('uid')
    if type(value) not in (str, int):
        return ''
    value = str(value).removesuffix('@goofish')
    return value if re.fullmatch(r'[1-9][0-9]{0,63}', value) else ''


def _obj(value):
    if isinstance(value, str) and len(value) <= 65536:
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return {}
    return value if isinstance(value, dict) else {}


@dataclass(frozen=True)
class Conversation:
    cid: str
    wire_cid: str
    peer: str
    item: str
    owned: bool


def conversation(record, owner):
    row = _obj(record)
    if str(row.get('type')) != '1':
        return None
    single = _obj(row.get('singleChatUserConversation'))
    chat = _obj(single.get('singleChatConversation'))
    extension = _obj(chat.get('extension'))
    cid = _id(chat.get('cid'))
    pair = {_id(chat.get('pairFirst')), _id(chat.get('pairSecond'))}
    item = _id(extension.get('itemId'))
    seller = _id(extension.get('itemSellerId'))
    if not cid or not item or len(pair) != 2 or '' in pair or owner not in pair or seller not in pair:
        return None
    return Conversation(cid, str(chat['cid']), (pair - {owner}).pop(), item, seller == owner)


def _message(agent, chat, model):
    if not isinstance(model, dict) or str(model.get('msgStatus')) != '1':
        return None
    msg = _obj(model.get('message'))
    sender = _id(msg.get('sender'))
    mid = msg.get('messageId')
    if (_id(msg.get('cid')) != chat.cid or sender not in {chat.peer, str(agent.myid)}
            or str(msg.get('displayStyle')) != '1' or type(mid) not in (str, int)
            or not re.fullmatch(r'[a-zA-Z0-9_.:-]{1,128}', str(mid))):
        return None
    stamp = agent._parse_message_timestamp(msg.get('createAt'))
    if not stamp or not 1_000_000_000_000 <= stamp <= time.time() * 1000 + 60000:
        return None
    ext = _obj(msg.get('extension'))
    if 'itemId' in ext and _id(ext['itemId']) != chat.item:
        return None
    content = _obj(msg.get('content'))
    if str(content.get('contentType')) == '101':
        raw = _obj(content.get('custom')).get('data')
        if isinstance(raw, str) and len(raw) <= 65536 and not raw.lstrip().startswith('{'):
            try:
                raw = base64.b64decode(raw, validate=True).decode('utf8')
            except (ValueError, UnicodeError):
                return None
        content = _obj(raw)
    if str(content.get('contentType')) not in ('1', '2'):
        return None
    parsed = agent._normalize_chat_content({'content': content})
    if not parsed['text']:
        return None
    text = parsed['text'][:agent.MAX_CHAT_CONTENT_CHARS]
    if sender == str(agent.myid) and agent.check_toggle_keywords(text):
        return None
    return {'mid': str(mid), 'timestamp_ms': stamp, 'sender': sender, 'text': text,
            'role': 'user' if sender == chat.peer else 'assistant',
            'media': parsed['media'], 'content_type': parsed['content_type']}


class InboxSync:
    def __init__(self, agent):
        self.agent = agent
        self.owner = str(agent.myid)
        self.ref = hashlib.sha256(self.owner.encode()).hexdigest()[:16]
        self.pending = {}
        self.lock = asyncio.Lock()
        self.blocked_until = 0.0
        self.last_start = 0.0
        self.last_rpc = 0.0
        self.next_cursor = FIRST
        self.identity_retry = {}

    def _ready(self, ws):
        a = self.agent
        return (ws is not None and a.ws is ws and a.connection_ready.is_set() and str(a.myid) == self.owner
                and not a.token_circuit_open and not a.authentication_failure_code
                and time.time() >= max(self.blocked_until, a._scope_backoff_until))

    def resolve(self, ws, packet):
        if not isinstance(packet, dict) or not isinstance(packet.get('headers'), dict):
            return False
        mid = packet['headers'].get('mid')
        if not isinstance(mid, str) or mid not in self.pending:
            return False
        socket, future = self.pending[mid]
        if ws is not socket or future.done():
            return False
        future.set_result(packet)
        return True

    def disconnect(self, ws):
        for socket, future in tuple(self.pending.values()):
            if socket is ws and not future.done():
                future.set_exception(ConnectionError('inbox disconnected'))

    async def _read(self, ws, route, body):
        if route not in (NEWEST, BY_IDS, HISTORY) or not self._ready(ws):
            raise ConnectionError('inbox unavailable')
        async with self.lock:
            delay = self.last_rpc + 0.6 - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            if not self._ready(ws):
                raise ConnectionError('inbox unavailable')
            mid = generate_mid()
            future = asyncio.get_running_loop().create_future()
            self.pending[mid] = ws, future
            self.last_rpc = time.monotonic()
            try:
                packet = {'lwp': route, 'headers': {'mid': mid}, 'body': body}
                await asyncio.wait_for(ws.send(json.dumps(packet)), timeout=4)
                response = await asyncio.wait_for(future, timeout=6)
                if response.get('code') != 200 or not self._ready(ws):
                    self.blocked_until = time.time() + 1800
                    raise ConnectionError('inbox query rejected')
                return response.get('body')
            except (TimeoutError, OSError):
                self.blocked_until = max(self.blocked_until, time.time() + 60)
                raise
            finally:
                self.pending.pop(mid, None)
                if not future.done():
                    future.cancel()

    async def identify(self, chat_id, sender, item_id):
        ws = self.agent.ws
        if not self._ready(ws) or not _id(chat_id) or not _id(sender) or self.lock.locked():
            return None
        # A deferred event is checked locally every few seconds. Do not hit
        # the IM API at the same rate when it cannot establish a seller.
        key = (chat_id, sender, item_id)
        now = time.monotonic()
        if self.identity_retry.get(key, 0) > now:
            return None
        if len(self.identity_retry) >= 512:
            self.identity_retry = {k: end for k, end in self.identity_retry.items() if end > now}
            if len(self.identity_retry) >= 512:
                return None
        self.identity_retry[key] = now + 30
        try:
            result = await self._read(ws, BY_IDS, [[chat_id + '@goofish']])
            rows = result if isinstance(result, list) else _obj(result).get('userConvs')
            if not isinstance(rows, list) or len(rows) != 1:
                return None
            chat = conversation(rows[0], self.owner)
            if (chat and chat.cid == chat_id and sender in (chat.peer, self.owner)
                    and (not item_id or item_id == chat.item)):
                self.identity_retry.pop(key, None)
                return chat
        except (OSError, TimeoutError, ValueError, RuntimeError):
            pass
        return None

    async def _merge(self, ws, record):
        chat = conversation(record, self.owner)
        if not chat or not chat.owned:
            return 0
        context = self.agent.context_manager
        single = _obj(_obj(record).get('singleChatUserConversation'))
        last = _message(self.agent, chat, single.get('lastMessage'))
        latest = context.inbox_watermark(chat.cid, chat.item, self.ref, chat.peer)
        if latest is None:
            return 0
        if latest['unknown'] and not context.confirm_inbox_item(chat.cid, chat.item, self.ref, chat.peer):
            return 0
        if not last or last['timestamp_ms'] <= latest['timestamp_ms']:
            return 0
        # Fill the missing tail only. History is never handed to the reply pipeline.
        page = _obj(await self._read(ws, HISTORY, [chat.wire_cid, False, FIRST, HISTORY_SIZE, False]))
        models = page.get('userMessageModels')
        if not isinstance(models, list) or len(models) > HISTORY_SIZE:
            return 0
        records = [r for raw in models if (r := _message(self.agent, chat, raw))]
        if not records or not self._ready(ws):
            return 0
        return context.merge_inbox_history(chat.cid, chat.item, self.ref, chat.peer, records)

    async def scan(self, ws):
        cursor = self.next_cursor
        result = _obj(await self._read(ws, NEWEST, [cursor, PAGE_SIZE]))
        rows = result.get('userConvs')
        if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
            raise ValueError('inbox response unavailable')
        imported = 0
        for record in rows:
            if not self._ready(ws):
                break
            imported += await self._merge(ws, record)
        next_cursor = result.get('nextCursor')
        if (str(result.get('hasMore')).lower() == 'true' and rows and _id(next_cursor)
                and 0 < int(next_cursor) < cursor):
            self.next_cursor = int(next_cursor)
        else:
            self.next_cursor = FIRST
        logger.info('会话补查完成 page_size={} imported={}', len(rows), imported)

    async def run(self, ws):
        # Give real-time pushes priority during startup. Reconnects cannot
        # trigger unbounded rescans, even if the socket repeatedly drops.
        await asyncio.sleep(6)
        first = True
        while self.agent.ws is ws:
            try:
                now = time.time()
                if self._ready(ws) and now - self.last_start >= 60:
                    db = trade_sync.database(self.agent)
                    interval = trade_sync.DEFAULT_MINUTES * 60
                    if db is not None:
                        with closing(db):
                            interval = trade_sync.interval_seconds(db)
                    if first or self.next_cursor != FIRST or now - self.last_start >= interval:
                        if first:
                            self.next_cursor = FIRST
                        self.last_start = now
                        first = False
                        await self.scan(ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning('会话补查暂不可用 error={}', type(exc).__name__)
                self.blocked_until = max(self.blocked_until, time.time() + 300)
            await asyncio.sleep(10)
