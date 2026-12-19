"""Temporary QQ receiver discovery for the single-process API. No settings writes or sends.

Tencent webhook and signature formats (including the unsigned op 13 example):
https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/interface-framework/event-emit.html
https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/interface-framework/sign.html
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import re
import secrets
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool


_PREFIX = '/api/bot/notifications/qq'
_TTL = 600
_MAX_SKEW = 300
_MAX_BINDINGS = 256
_MAX_PER_USER = 4
_EVENTS = {'group': 'GROUP_AT_MESSAGE_CREATE', 'user': 'C2C_MESSAGE_CREATE'}


@dataclass(repr=False)
class _Pending:
    app_id: str
    target: str
    code: str
    key: Ed25519PrivateKey


@dataclass(repr=False)
class _Binding:
    scope: tuple[int, int, str, int]
    expires_at: int
    pending: _Pending | None
    openid: str | None = None


def _current(db, scope):
    with db._lock:
        return db.con.execute('''SELECT 1 FROM shop_accounts a JOIN users u ON u.id=a.user_id
            WHERE u.id=? AND a.id=? AND a.account_key=? AND a.generation=?
            AND a.enabled=1 AND u.disabled_at IS NULL''', scope).fetchone() is not None


async def _read(request, limit):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > limit:
            raise HTTPException(413, '请求内容过大')
        raw.extend(chunk)
    return bytes(raw)


def _object(raw):
    # Parse privately so FastAPI validation errors never serialize credentials or chat.
    try:
        data = json.loads(raw.decode('utf-8'))
    except (ValueError, RecursionError):
        raise HTTPException(400, '请求格式无效') from None
    if not isinstance(data, dict):
        raise HTTPException(400, '请求格式无效')
    return data


def _pending(data):
    if (data.keys() != {'app_id', 'app_secret', 'target_type'}
            or not all(isinstance(v, str) for v in data.values())
            or not re.fullmatch(r'[0-9]{1,20}', data['app_id'])
            or not re.fullmatch(r'[!-~]{1,256}', data['app_secret'])
            or data['target_type'] not in _EVENTS):
        raise HTTPException(400, '请检查 QQ 机器人凭据和接收类型')
    seed = data['app_secret'].encode('ascii')
    while len(seed) < 32:
        seed *= 2
    key = Ed25519PrivateKey.from_private_bytes(seed[:32])
    code = ''.join(secrets.choice('ABCDEFGHJKLMNPQRSTUVWXYZ23456789') for _ in range(8))
    return _Pending(data['app_id'], data['target_type'], code, key)


def _fresh(stamp):
    return (isinstance(stamp, str) and re.fullmatch(r'[0-9]{10}', stamp)
            and abs(int(time.time()) - int(stamp)) <= _MAX_SKEW)


def _verify(key, headers, raw):
    stamps = headers.getlist('x-signature-timestamp')
    signatures = headers.getlist('x-signature-ed25519')
    if (len(stamps) != 1 or not _fresh(stamps[0]) or len(signatures) != 1
            or not re.fullmatch(r'[a-fA-F0-9]{128}', signatures[0])):
        raise HTTPException(401, '回调验证失败')
    try:
        key.public_key().verify(bytes.fromhex(signatures[0]), stamps[0].encode('ascii') + raw)
    except InvalidSignature:
        raise HTTPException(401, '回调验证失败') from None


def _challenge(key, data):
    # QQ may omit signature headers on URL verification. Only sign the token
    # alphabet, never arbitrary content or a serialized dispatch payload.
    token, stamp = data.get('plain_token'), data.get('event_ts')
    if (not _fresh(stamp) or not isinstance(token, str)
            or not re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', token)):
        raise HTTPException(400, '回调验证失败')
    return {'plain_token': token, 'signature': key.sign((stamp + token).encode('ascii')).hex()}


def _receiver(pending, event, data):
    content = data.get('content')
    if event != _EVENTS[pending.target] or not isinstance(content, str):
        return None
    if pending.target == 'group':
        # QQ removes the bot mention but its group event examples retain spaces.
        content = content.strip(' ')
    if (content != f'绑定 {pending.code}' or data.get('message_type', 0) != 0
            or data.get('attachments')):
        return None
    if pending.target == 'group':
        value = data.get('group_openid')
    else:
        author = data.get('author')
        value = author.get('user_openid') if isinstance(author, dict) else None
    if isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', value):
        return value
    return None


def router(ctx) -> APIRouter:
    routes = APIRouter(prefix=_PREFIX)
    # Only the API event loop touches these entries. Timers retain IDs only,
    # so a successful match releases the signing key immediately, even if idle.
    bindings: dict[str, _Binding] = {}

    def shop(response: Response, user=Depends(ctx.Auth.current_user), account=Depends(ctx.current_shop_account)):
        response.headers['Cache-Control'] = 'no-store'
        ctx._require_permission(user, 'shop.configure')
        return int(user['id']), int(account['id']), str(account['account_key']), int(account['generation'])

    async def live(binding_id, scope=None):
        binding = bindings.get(binding_id)
        if not binding or (scope is not None and binding.scope != scope):
            return None
        if not await run_in_threadpool(_current, ctx.db, binding.scope) or binding.expires_at <= time.time():
            bindings.pop(binding_id, None)
            return None
        return bindings.get(binding_id)

    @routes.post('/bind')
    async def bind(request: Request, scope=Depends(shop)):
        if request.headers.get('content-type', '').partition(';')[0].strip().lower() != 'application/json':
            raise HTTPException(400, '请提交 JSON 参数')
        pending = _pending(_object(await _read(request, 4096)))
        if not await run_in_threadpool(_current, ctx.db, scope):
            raise HTTPException(404, '店铺不存在或已停用')
        now = int(time.time())
        for bid, item in list(bindings.items()):
            if item.expires_at <= now:
                del bindings[bid]
        if (len(bindings) >= _MAX_BINDINGS
                or sum(b.scope[0] == scope[0] for b in bindings.values()) >= _MAX_PER_USER):
            raise HTTPException(429, '绑定请求过多，请稍后再试')
        binding_id = secrets.token_urlsafe(24)
        expires_at = now + _TTL
        bindings[binding_id] = _Binding(scope, expires_at, pending)
        asyncio.get_running_loop().call_later(_TTL, bindings.pop, binding_id, None)
        return {'binding_id': binding_id, 'code': pending.code, 'expires_at': expires_at,
                'callback_path': f'/xianyu-saas{_PREFIX}/callback/{binding_id}'}

    @routes.get('/bind/{binding_id}')
    async def status(binding_id: str, scope=Depends(shop)):
        binding = await live(binding_id, scope)
        if not binding:
            return {'status': 'expired'}
        if binding.pending is not None:
            return {'status': 'pending'}
        return {'status': 'ready', 'openid': binding.openid}

    @routes.post('/callback/{binding_id}/', include_in_schema=False)
    async def reject_trailing_slash(binding_id: str):
        # Avoid Starlette's automatic 307 forwarding of the webhook body.
        raise HTTPException(404)

    @routes.post('/callback/{binding_id}', include_in_schema=False)
    async def callback(binding_id: str, request: Request, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        if binding_id not in bindings or bindings[binding_id].pending is None:
            raise HTTPException(404)
        raw = await _read(request, 65536)
        binding = await live(binding_id)
        # No awaits from the final pending check through the single-use transition.
        if not binding or binding.pending is None:
            raise HTTPException(404)
        pending = binding.pending
        headers = request.headers
        if headers.getlist('x-bot-appid') != [pending.app_id]:
            raise HTTPException(401, '回调验证失败')
        signed = 'x-signature-ed25519' in headers or 'x-signature-timestamp' in headers
        if signed:
            _verify(pending.key, headers, raw)
        payload = _object(raw)
        op, data = payload.get('op'), payload.get('d')
        if type(op) is not int or not isinstance(data, dict):
            raise HTTPException(400, '请求格式无效')
        if op == 13:
            return _challenge(pending.key, data)
        if not signed or op != 0:
            raise HTTPException(401, '回调验证失败')
        openid = _receiver(pending, payload.get('t'), data)
        if openid:
            binding.openid = openid
            binding.pending = None
        return {'op': 12, 'd': 0}

    return routes
