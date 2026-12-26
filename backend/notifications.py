"""Shop-scoped notification settings, bounded history and in-process dispatcher."""
from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

import notification_channels as channels
from notification_events import MESSAGES, advance, buyer_message_notice, collect
from notification_orders import FAST_EVENTS, activity, mail_events
from account_storage import AccountStorageError


_PRIORITY = FAST_EVENTS | {'buyer_message'}


class Channel(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    enabled: bool
    clear: bool = False
    config: dict[str, str] | None = None


class Settings(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    revision: int = Field(ge=0)
    enabled: bool
    browser: bool = False  # Accept older clients' payloads, but never schedule desktop delivery.
    mail_details: bool = False
    mail_buyer_details: bool = False
    threshold: int = Field(default=5, ge=1, le=100000)
    cooldown_minutes: int = Field(default=5, ge=1, le=1440)
    events: dict[str, bool]
    channels: dict[str, Channel] = Field(default_factory=dict)


class TestRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    revision: int = Field(ge=1)
    channel: str


def _parse(model, body):
    try:
        return model.model_validate(body)
    except ValidationError:
        # Never serialize validation input, including invalid tokens or addresses.
        raise HTTPException(400, '通知参数无效，请检查开关和取值范围') from None


def _cipher(ctx):
    key, _ = ctx.ai_service._master_keys()
    return AESGCM(hmac.digest(key, b'shop-notifications/v1', 'sha256'))


def _aad(scope, name):
    return json.dumps([*scope, name]).encode()


def _seal(ctx, scope, name, config):
    nonce = secrets.token_bytes(12)
    try:
        sealed = _cipher(ctx).encrypt(nonce, json.dumps(config).encode(), _aad(scope, name))
    except Exception:
        raise HTTPException(503, '通知凭据无法加密，请检查服务端主密钥配置') from None
    return base64.b64encode(nonce + sealed).decode('ascii')


def _open(ctx, scope, name, blob):
    data = base64.b64decode(blob, validate=True)
    return json.loads(_cipher(ctx).decrypt(data[:12], data[12:], _aad(scope, name)))


def _init(db):
    with db._lock, db.con:
        db.con.execute('''CREATE TABLE IF NOT EXISTS notification_settings (
            user_id INTEGER NOT NULL, account_id INTEGER NOT NULL, revision INTEGER NOT NULL,
            enabled INTEGER NOT NULL, options TEXT NOT NULL, credentials TEXT NOT NULL,
            state TEXT NOT NULL, PRIMARY KEY(user_id,account_id))''')
        db.con.execute('''CREATE TABLE IF NOT EXISTS notification_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, account_id INTEGER NOT NULL,
            created_at REAL NOT NULL, kind TEXT NOT NULL, message TEXT NOT NULL,
            browser INTEGER NOT NULL, results TEXT NOT NULL)''')
        db.con.execute('''CREATE INDEX IF NOT EXISTS idx_notification_shop
            ON notification_events(user_id,account_id,id)''')


def _snapshot(db, scope):
    # Called under the control DB lock. Recheck ownership and disabling both
    # when claiming events and immediately before each external attempt.
    row = db.con.execute('''SELECT n.*,a.account_ref AS seller_ref FROM shop_accounts a JOIN users u ON u.id=a.user_id
        LEFT JOIN notification_settings n ON n.user_id=u.id AND n.account_id=a.id
        WHERE u.id=? AND a.id=? AND a.account_key=? AND a.enabled=1 AND u.disabled_at IS NULL''', scope).fetchone()
    if row is None:
        raise HTTPException(404, '店铺不存在或已停用')
    options = json.loads(row['options'] or '{}')
    credentials = json.loads(row['credentials'] or '{}')
    # A retired email channel is never reused. A newly bound seller must
    # explicitly configure its own recipients, even in a reused shop slot.
    if 'smtp_ref' not in options or options['smtp_ref'] != row['seller_ref']:
        credentials.pop('smtp', None)
    public = {
        'revision': row['revision'] or 0, 'enabled': bool(row['enabled']),
        'threshold': options.get('threshold', 5), 'cooldown_minutes': options.get('cooldown_minutes', 5),
        'browser': False,
        'mail_details': 'smtp' in credentials and options.get('mail_details') is True,
        'mail_buyer_details': 'smtp' in credentials and options.get('mail_buyer_details') is True,
        'events': {k: k in options.get('events', []) for k in MESSAGES},
        'channels': {k: {'enabled': k in credentials and k in options.get('channels', []), 'configured': k in credentials}
                     for k in channels.CHANNELS},
    }
    return public, credentials, row['state'] or '{}'


def _revision(public, expected):
    if public['revision'] != expected:
        raise HTTPException(409, '通知设置已更新，请重新加载后再试')


def _save(ctx, scope, body):
    db = ctx.db
    if body.events.keys() - MESSAGES.keys() or body.channels.keys() - set(channels.CHANNELS):
        raise HTTPException(400, '未知通知类型或渠道')
    with db._lock, db.con:
        current, credentials, raw = _snapshot(db, scope)
        _revision(current, body.revision)
        active = {k for k, v in current['channels'].items() if v['enabled']}
        for name, change in body.channels.items():
            if change.clear:
                if change.enabled or change.config is not None:
                    raise HTTPException(400, '清除配置前请关闭对应渠道')
                credentials.pop(name, None)
            elif change.config is not None:
                try:
                    channels.validate(name, change.config)
                except ValueError:
                    raise HTTPException(400, '渠道参数无效，请检查地址、凭据及必填项') from None
                credentials[name] = _seal(ctx, scope, name, change.config)
            if change.enabled:
                if name not in credentials:
                    raise HTTPException(400, '请先填写已启用渠道的完整配置')
                active.add(name)
            else:
                active.discard(name)
        if 'smtp' not in body.channels and 'mail_details' not in body.model_fields_set:
            # An open tab from the two-channel UI does not know these events.
            for key in ('order_paid', 'delivery_success'):
                body.events.setdefault(key, current['events'][key])
        # The first SMTP client did not have a buyer-message checkbox.
        body.events.setdefault('buyer_message', current['events']['buyer_message'])
        events = sorted(k for k, enabled in body.events.items() if enabled)
        # Retired channel ciphertext stays untouched, even when rewriting the active options.
        options = dict(events=events, channels=sorted(active),
                       threshold=body.threshold, cooldown_minutes=body.cooldown_minutes)
        ref = db.get_shop_account(scope[0], account_id=scope[1])['account_ref']
        mail = body.channels.get('smtp')
        replaced = mail is not None and mail.config is not None
        if 'smtp' in credentials:
            options['smtp_ref'] = ref
            options['mail_details'] = (body.mail_details if 'mail_details' in body.model_fields_set
                                       else current['mail_details'] and not replaced)
            # An older page may save unrelated settings. Do not transfer the
            # previous recipients' consent when that page replaces the channel.
            include_buyer = (body.mail_buyer_details if 'mail_buyer_details' in body.model_fields_set
                             else current['mail_buyer_details'] and not replaced)
            options['mail_buyer_details'] = (include_buyer and 'smtp' in active and 'buyer_message' in events)
        prior = json.loads(raw)
        now = time.time()
        state = {k: prior.get(k, {'since': now}) for k in events} if body.enabled else {}
        for kind in _PRIORITY.intersection(state):
            if kind not in prior:
                state[kind]['seller'] = ref
        if 'buyer_message' in state:
            tracker = state['buyer_message']
            if not options.get('mail_buyer_details'):
                tracker.pop('mail_since', None)
            elif replaced or not current['mail_buyer_details'] or 'mail_since' not in tracker:
                # Pending messages received before opt-in remain count-only.
                tracker['mail_since'] = now
        db.con.execute('''INSERT INTO notification_settings
            (user_id,account_id,revision,enabled,options,credentials,state) VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(user_id,account_id) DO UPDATE SET revision=excluded.revision,enabled=excluded.enabled,
            options=excluded.options,credentials=excluded.credentials,state=excluded.state''',
            (*scope[:2], body.revision + 1, body.enabled, json.dumps(options), json.dumps(credentials), json.dumps(state)))
        return _snapshot(db, scope)[0]


def _record(db, scope, events, targets, now):
    results = json.dumps(dict.fromkeys(targets, 'pending'))
    ids = []
    for event in events:
        cursor = db.con.execute('''INSERT INTO notification_events
            (user_id,account_id,created_at,kind,message,browser,results) VALUES (?,?,?,?,?,?,?)''',
            (*scope[:2], now, event['kind'], event['message'], 0, results))
        ids.append(cursor.lastrowid)
    db.con.execute('''DELETE FROM notification_events WHERE user_id=? AND account_id=? AND id <= (
        SELECT id FROM notification_events WHERE user_id=? AND account_id=? ORDER BY id DESC LIMIT 1 OFFSET 200)''',
        (*scope[:2], *scope[:2]))
    return ids


def _history(db, scope, after):
    with db._lock:
        _snapshot(db, scope)  # Check ownership even for a retired browser cursor.
        latest = db.con.execute('''SELECT COALESCE(MAX(id),0) FROM notification_events
            WHERE user_id=? AND account_id=?''', scope[:2]).fetchone()[0]
        # Preserve the cursor contract without publishing even old desktop events.
        items = []
        if after is None:
            rows = db.con.execute('''SELECT id,created_at,kind,message,results FROM notification_events
                WHERE user_id=? AND account_id=? ORDER BY id DESC LIMIT 200''', scope[:2])
            for row in rows:
                item = dict(row)
                item['browser'] = False
                stored = json.loads(item['results'])
                item['results'] = {k: stored[k] for k in channels.CHANNELS if k in stored}
                if time.time() - item['created_at'] > 180:
                    item['results'] = {k: 'unknown' if v == 'pending' else v for k, v in item['results'].items()}
                if '_reasons' in stored:
                    item['reasons'] = {k: v for k, v in stored['_reasons'].items() if k in item['results']}
                items.append(item)
        return {'cursor': latest, 'browser': False, 'items': items}


class _Cancelled(Exception):
    pass


def _identity(shop):
    return (shop['generation'], shop['account_ref']) if shop else None


def _deliver(ctx, scope, revision, targets, events, ids, halted, *, identity=None):
    db = ctx.db
    results = dict.fromkeys(targets, 'pending')
    reasons = {}
    for name in targets:
        def check_current(name=name):
            # Recheck before every outbound operation, including SMTP AUTH/DATA.
            with db._lock:
                current, credentials, _ = _snapshot(db, scope)
                if identity is not None and _identity(db.get_shop_account(scope[0], account_id=scope[1])) != identity:
                    raise _Cancelled
            if (halted() or current['revision'] != revision or not current['enabled']
                    or not current['channels'].get(name, {}).get('enabled')):
                raise _Cancelled
            return credentials[name]

        try:
            config = _open(ctx, scope, name, check_current())
            outgoing = events if name == 'smtp' else [
                {'kind': e['kind'], 'message': e['message']} for e in events]
            success = channels.send(ctx.ai_service, name, config, outgoing, before_send=check_current, reasons=reasons)
            results[name] = 'sent' if success else 'failed'
            if reasons.get(name) == 'smtp_unknown':
                results[name] = 'unknown'
        except (_Cancelled, HTTPException):
            results[name] = 'cancelled'
        except Exception:
            results[name] = 'failed'
            reasons[name] = 'unavailable'
        # Keep old status strings and add only fixed reason codes, without a schema change.
        stored = json.dumps({**results, '_reasons': reasons} if reasons else results)
        with db._lock, db.con:
            db.con.executemany('''UPDATE notification_events SET results=? WHERE user_id=? AND account_id=? AND id=?''',
                               [(stored, *scope[:2], event_id) for event_id in ids])
    return results, reasons


def _test(ctx, scope, body):
    db = ctx.db
    events = [{'kind': 'test', 'message': '这是一条渠道测试通知'}]
    with db._lock, db.con:
        settings = _snapshot(db, scope)[0]
        _revision(settings, body.revision)
        if not settings['enabled'] or not settings['channels'].get(body.channel, {}).get('enabled'):
            raise HTTPException(400, '请先保存并启用该渠道和店铺通知')
        now = time.time()
        if db.con.execute('''SELECT 1 FROM notification_events WHERE user_id=? AND account_id=?
                AND kind='test' AND created_at>? LIMIT 1''', (*scope[:2], now - 30)).fetchone():
            raise HTTPException(429, '测试过于频繁，请在 30 秒后重试')
        identity = _identity(db.get_shop_account(scope[0], account_id=scope[1]))
        ids = _record(db, scope, events, [body.channel], now)
    results, reasons = _deliver(ctx, scope, body.revision, [body.channel], events, ids, ctx.maintenance_active,
                                identity=identity)
    status = results[body.channel]
    if status == 'sent':
        return {'ok': True}
    return {'ok': False, 'reason': reasons.get(body.channel, status)}


def router(ctx) -> APIRouter:
    _init(ctx.db)
    routes = APIRouter(prefix='/api/bot/notifications')

    def shop(response: Response, user=Depends(ctx.Auth.current_user), account=Depends(ctx.current_shop_account)):
        response.headers['Cache-Control'] = 'no-store'
        ctx._require_permission(user, 'shop.configure')
        return int(user['id']), int(account['id']), str(account['account_key'])

    @routes.get('')
    def get_notifications(scope=Depends(shop)):
        with ctx.db._lock:
            return _snapshot(ctx.db, scope)[0]

    @routes.post('')
    def save_notifications(body: Any = Body(...), scope=Depends(shop)):
        return _save(ctx, scope, _parse(Settings, body))

    @routes.get('/events')
    def events(after: int | None = Query(None, ge=-1, lt=2**63), scope=Depends(shop)):
        return _history(ctx.db, scope, after)

    @routes.post('/test')
    def test_notification(body: Any = Body(...), scope=Depends(shop)):
        return _test(ctx, scope, _parse(TestRequest, body))

    return routes


def _poll_shop(ctx, scope, halted, *, fast=False):
    db = ctx.db
    with db._lock:
        settings, _, raw = _snapshot(db, scope)
        shop = db.get_shop_account(scope[0], account_id=scope[1])
    if not settings['enabled'] or not shop:
        return
    state = json.loads(raw)
    if fast and not _PRIORITY.intersection(state):
        return
    details = settings['mail_details'] and settings['channels']['smtp']['enabled']
    now = time.time()
    try:
        events = activity(ctx, scope, shop, state, now, details, MESSAGES, catch_up=not fast)
    except (AccountStorageError, OSError):
        # A missing login or snapshot must not suppress login/offline alerts.
        events = []
        state = json.loads(raw)
    if 'buyer_message' in state:
        tracker = state['buyer_message']
        include_buyer = settings['mail_buyer_details'] and settings['channels']['smtp']['enabled']
        events.extend(buyer_message_notice(ctx.records, scope, shop, tracker, now,
                                           mail_since=tracker.get('mail_since') if include_buyer else None))
    if not fast:
        values = collect(ctx, scope, set(state), settings['threshold'])
        events.extend(advance(state, values, settings['cooldown_minutes'] * 60, now))
    if halted() or (not events and state == json.loads(raw)):
        return
    targets = [k for k, v in settings['channels'].items() if v['enabled']]
    with db._lock, db.con:
        current, _, existing = _snapshot(db, scope)
        if (current['revision'] != settings['revision'] or existing != raw
                or _identity(db.get_shop_account(scope[0], account_id=scope[1])) != _identity(shop)):
            return
        # Persist claims and history together before I/O. Never retry an
        # ambiguous send (for instance a timeout after a successful POST).
        claimed = db.con.execute('''UPDATE notification_settings SET state=? WHERE user_id=? AND account_id=?
            AND enabled=1 AND revision=? AND state=?''', (json.dumps(state), *scope[:2], settings['revision'], raw))
        if not claimed.rowcount:
            return
        if not events:
            return
        ids = _record(db, scope, events, targets, now)
    if details:
        events = mail_events(events, shop['display_name'])
    _deliver(ctx, scope, settings['revision'], targets, events, ids, halted, identity=_identity(shop))


def _check(ctx, scope, halted, fast):
    try:
        if not halted():
            _poll_shop(ctx, scope, halted, fast=fast)
    except HTTPException:
        pass  # disabled or removed between reads
    except Exception:
        logging.getLogger(__name__).warning('店铺通知检查失败')


def _tick(ctx, halted, *, executor=None, inflight=None, full_at=None, first_full=0):
    with ctx.db._lock:
        scopes = ctx.db.con.execute('''SELECT a.user_id,a.id,a.account_key FROM notification_settings n
            JOIN shop_accounts a ON n.user_id=a.user_id AND n.account_id=a.id JOIN users u ON u.id=a.user_id
            WHERE n.enabled=1 AND a.enabled=1 AND u.disabled_at IS NULL''').fetchall()
    if full_at is not None:
        for stale in full_at.keys() - {tuple(row) for row in scopes}:
            del full_at[stale]
    for row in scopes:
        if halted():
            return
        scope = tuple(row)
        if executor is None:
            _check(ctx, scope, halted, False)
        elif scope not in inflight:
            # At most one queued or active check per shop. A slow send must
            # not skip the next full check of stock, login and error alerts.
            now = time.monotonic()
            fast = now < full_at.get(scope, first_full)
            if not fast:
                full_at[scope] = now + 30
            inflight[scope] = executor.submit(_check, ctx, scope, halted, fast)


_lock = threading.Lock()
_thread = None
_stop = threading.Event()


def start(ctx):
    global _thread, _stop
    if os.environ.get('SAAS_TESTING') == '1':
        return
    with _lock:
        if _thread and _thread.is_alive():
            return
        _init(ctx.db)
        # An older in-flight transport must stay cancelled across a restart.
        _stop = stopped = threading.Event()

        def halted():
            return stopped.is_set() or ctx.maintenance_active()

        def run():
            executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix='notify')
            inflight = {}
            full_at = {}
            # Let Workers restore their login before checking offline alerts.
            # Live message and order checks still run from the first tick.
            first_full = time.monotonic() + 45
            try:
                while not stopped.wait(3):
                    try:
                        if not halted():
                            inflight = {k: task for k, task in inflight.items() if not task.done()}
                            _tick(ctx, halted, executor=executor, inflight=inflight, full_at=full_at,
                                  first_full=first_full)
                    except Exception:
                        logging.getLogger(__name__).warning('通知轮询暂时不可用')
            finally:
                executor.shutdown(wait=False, cancel_futures=True)

        _thread = threading.Thread(target=run, name='shop-notifications', daemon=True)
        _thread.start()


def stop():
    with _lock:
        _stop.set()
        if _thread and _thread is not threading.current_thread():
            _thread.join(timeout=2)
