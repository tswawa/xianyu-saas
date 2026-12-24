"""Shop-scoped change notifications for the visible workbench.

Keep a single, bounded HTTP request open until local files change. All actual
business data still comes from the existing authenticated, scoped API reads.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
from collections import Counter

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from account_storage import AccountStorage, AccountStorageError

TOPICS = ('catalog', 'inbox', 'trades')
WAIT_SECONDS = 18
CHECK_SECONDS = 1


def _stamp(root, name):
    try:
        info = os.lstat(root / name)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, 'st_file_attributes', 0) & 0x400:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def _cursor(scope):
    uid, aid, key, generation, ref = scope
    try:
        storage = AccountStorage()
        root = storage.account_dir(uid, key)
        current = storage.root
        for part in root.relative_to(current).parts:
            current /= part
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                break
            if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                raise AccountStorageError('invalid shop path')
        def database(name):
            return _stamp(root, name), _stamp(root, name + '-wal')
        catalog = _stamp(root, 'shop_snapshot.json')
        inbox = database('chat_history.db')
        trades = database(f'trades-{ref}.db') if re.fullmatch('[0-9a-f]{16}', ref) else None
        return '.'.join(hashlib.sha256(repr((scope, topic, data)).encode()).hexdigest()[:24]
                        for topic, data in zip(TOPICS, (catalog, inbox, trades)))
    except (OSError, ValueError, AccountStorageError):
        raise HTTPException(503, '暂时无法查看店铺变化') from None


def router(ctx):
    routes = APIRouter(prefix='/api/bot')
    waiting = Counter()

    @routes.get('/live')
    async def live(request: Request, response: Response,
                   cursor: str = Query('', pattern=r'^(?:[0-9a-f]{24}\.[0-9a-f]{24}\.[0-9a-f]{24})?$'),
                   user=Depends(ctx.Auth.current_user), account=Depends(ctx.current_shop_account),
                   token=Depends(ctx.Auth.current_token)):
        ctx._require_permission(user, 'records.read')
        response.headers['Cache-Control'] = 'private, no-store'
        uid = int(user['id'])
        scope = (uid, account['id'], account['account_key'], account['generation'], str(account['account_ref'] or ''))
        if waiting[uid] >= 6 or sum(waiting.values()) >= 48:
            raise HTTPException(429, '实时连接较多，请稍后重试')
        waiting[uid] += 1
        try:
            loop = asyncio.get_running_loop()
            until = loop.time() + WAIT_SECONDS
            while True:
                latest = await asyncio.to_thread(_cursor, scope)
                remaining = until - loop.time()
                if latest != cursor or remaining <= 0:
                    break
                if await request.is_disconnected():
                    return Response(status_code=204)
                await asyncio.sleep(min(CHECK_SECONDS, remaining))
            if cursor:
                def still_current():
                    shop = ctx.db.get_shop_account(uid, account_id=scope[1])
                    owner = ctx.db.get_user_by_id(uid)
                    if not owner or owner['disabled_at'] is not None or ctx.db.get_token_user(token) != uid:
                        raise HTTPException(401, '登录已过期')
                    if (not shop or not shop['enabled'] or shop['account_key'] != scope[2]
                            or shop['generation'] != scope[3] or str(shop['account_ref'] or '') != scope[4]):
                        raise HTTPException(409, '店铺已变化')
                await asyncio.to_thread(still_current)
            changed = [k for k, a, b in zip(TOPICS, cursor.split('.'), latest.split('.')) if a != b] if cursor else []
            # Catalog membership can make a previously unverified chat visible.
            if 'catalog' in changed and 'inbox' not in changed:
                changed.append('inbox')
            return {'cursor': latest, 'changed': changed}
        finally:
            waiting[uid] -= 1
            if not waiting[uid]:
                del waiting[uid]

    return routes
