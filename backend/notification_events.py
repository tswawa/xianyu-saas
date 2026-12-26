"""Read bounded shop signals. Opted-in buyer details are transient, SMTP-only."""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from contextlib import closing

import sync_schedule
from account_storage import AccountStorage, AccountStorageError


MESSAGES = {
    'stock_zero': '卡密可用库存为 0，请及时补充',
    'stock_low': '卡密库存偏低，剩余 {n} 份',
    'offline': '店铺连接或自动客服已离线',
    'auth': '店铺登录失效或需要安全验证',
    'delivery_failure': '有 {n} 笔发货异常，请核对订单',
    'buyer_message': '收到 {n} 条买家新消息，请在工作台查看',
    'needs_human': '有 {n} 个会话等待人工处理',
    'new_order': '收到 {n} 笔新订单',
    'order_paid': '有 {n} 笔订单已付款',
    'delivery_success': '有 {n} 笔订单已自动发货',
    'refund': '有 {n} 笔退款动态，请核对售后',
    'ai': 'AI 客服连接异常，请检查模型设置',
}
STREAMS = {'new_order', 'refund'}


def _fingerprint(*values):
    return hashlib.sha256(json.dumps(values, default=str).encode()).hexdigest()[:32]


def _runtime(ctx, scope, threshold):
    uid, sid, key = scope
    info = ctx.bot_status(uid, key)
    available = int(info['codes_available'])
    runtime = ctx.db.get_worker_runtime(uid, sid)
    stopped = runtime and runtime['desired_state'] == 'running' and not info['running']
    invalid = (info.get('needs_human') or info.get('reauthorization_required')
               or info.get('sync_status') in {'cookie_expired', 'cookie_invalid', 'cookie_incomplete',
                                              'risk_control', 'risk_cooldown', 'verification_required'})
    offline = stopped or (info.get('cookies_set') and not info.get('connected')
                          and info.get('sync_status') not in {'pending', 'sync_busy', 'account_restricted'})
    return {
        'stock_zero': int(available == 0),
        'stock_low': available if 0 < available <= threshold else 0,
        'auth': int(bool(invalid)), 'offline': int(bool(offline)),
    }


def _orders(records, scope, wanted):
    uid, _, key = scope
    # Reuse the read-only, sidecar-checked reader and the order page's review
    # semantics. Never select buyer, delivery payload or product fields.
    con = records._orders_connection(uid, key)
    if con is None:
        return {'delivery_failure': []}
    with closing(con):
        source = records._order_source_sql(con)
        if source is None:
            return {'delivery_failure': []}
        result = {}
        # Only legacy stores lack the platform ID. Modern new_order signals
        # come from seller orders, not from unverified payment reminders.
        if 'new_order' in wanted and 'platform_order_id' not in records._table_columns(con, 'delivery_events'):
            rows = con.execute(source + '''SELECT order_key,created_at FROM orders_source
                ORDER BY created_at DESC,order_key DESC LIMIT 200''')
            result['new_order'] = [(float(row[1]), _fingerprint(row[0])) for row in rows]
        if 'delivery_failure' in wanted:
            rows = con.execute(source + '''SELECT order_key FROM orders_source
                WHERE status_group IN ('manual','retry','exception')
                    OR (status='delivered' AND platform_shipped_at IS NULL AND last_error LIKE 'platform_ship:%')
                ORDER BY created_at DESC,order_key DESC LIMIT 200''')
            result['delivery_failure'] = [_fingerprint(row[0]) for row in rows]
        return result


_MEDIA = {'image': '图片', 'video': '视频', 'audio': '语音', 'file': '文件',
          'emoji': '表情', 'link': '链接', 'rich': '图文消息'}
# A buyer can quote a code, password or a private link. Keep these out of email.
_SENSITIVE = re.compile(r'(?:密码|口令|验证码|提取码|卡密|授权码|激活码|密钥|兑换码)\s*[:：=是]?\s*[a-z0-9_-]{4,}'
                        r'|(?:cookie|authorization|password|token|api[_ -]?key)\s*[:=]|\bBearer\s+\S+'
                        r'|\b[a-z0-9_-]{24,}\b', re.I)
_LINK_OR_CONTACT = re.compile(r'(?:[a-z][a-z0-9+.-]*://|www\.)\S+|[\w.%+-]+@[\w.-]+\.\w+|(?<!\d)1[3-9]\d{9}(?!\d)', re.I)
_MAIL_LIMIT = 10
_PREVIEW_CHARS = 500


def _message_preview(row):
    # ID comes only from the platform sender field, never from message text.
    sender = str(row['user_id'] or '').removesuffix('@goofish')
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', sender):
        sender = '未取得'
    if row['content_type'] != 'text':
        text = '[' + _MEDIA.get(row['content_type'], '非文字消息') + ']'
    else:
        value = row['content'] if isinstance(row['content'], str) else ''
        # Keep each buyer's message on a single line, including pasted headers.
        text = ' '.join(''.join(ch for ch in value if ch.isprintable() or ch.isspace()).split())
        if _SENSITIVE.search(text):
            text = '[可能包含敏感信息，请在工作台查看]'
        else:
            text = _LINK_OR_CONTACT.sub('[已隐藏]', text) or '[空消息]'
            if len(value) > _PREVIEW_CHARS:
                text = text[:_PREVIEW_CHARS] + '…（完整内容请在工作台查看）'
    return f'买家 ID：{sender}\n消息：{text}'


def buyer_message_notice(records, scope, shop, tracker, now, *, mail_since=None):
    """Count live buyer messages independently of unread state and reply outcome.

    Only opaque deduplication tokens and local row cursors enter notification
    state. Keep unresolved rows separate so a newer chat cannot hide them.
    """
    uid, _, key = scope
    ref = shop['account_ref']
    if not ref:
        return []
    if tracker.get('seller') != ref:
        tracker.clear()
        tracker.update(seller=ref, since=now)
        return []
    cursor = tracker.get('cursor', 0)
    pending = tracker.get('waiting', [])
    try:
        db = records._orders_connection(uid, key, 'chat_history.db')
        if db is None:
            return []
        with closing(db):
            db.execute('BEGIN')
            columns = records._table_columns(db, 'messages')
            if not {'notice_at','notice_account'}.issubset(columns):
                return []  # Old Worker / migration not complete yet.
            # Decide ownership and deduplication before reading any private fields.
            query = '''SELECT m.id, m.notice_at, m.item_id, m.platform_ref, m.source_id,
                              s.scope, s.account_ref, s.item_id AS scope_item
                       FROM messages AS m LEFT JOIN customer_conversation_scope AS s ON s.chat_id=m.chat_id
                       WHERE m.role='user' AND m.notice_account=? AND m.notice_at>=? AND m.notice_at<=?'''
            args = (ref, tracker['since'], now)
            rows = db.execute(query + ' AND m.id>? ORDER BY m.id LIMIT 200', (*args, cursor)).fetchall()
            if pending:
                marks = ','.join('?' for _ in pending)
                rows.extend(db.execute(query + f' AND m.id IN ({marks})', (*args, *pending)).fetchall())
            if not rows and not pending:
                return []
            if sync_schedule.verified_ref(AccountStorage(records.TENANTS_ROOT), uid, key) != ref:
                return []
            listed = set()
            if any(row['scope'] == 'unknown' for row in rows):
                snapshot = records.load_verified_snapshot(uid, key)
                if snapshot and snapshot.get('account_ref') == ref:
                    listed = {str(item.get('id')) for item in snapshot['products'] if isinstance(item, dict)}
            if not {'user_id', 'content', 'content_type'}.issubset(columns):
                mail_since = None
            return _buyer_batch(db, rows, listed, tracker, ref, now, mail_since)
    except (sqlite3.Error, OSError, ValueError, AccountStorageError, records.OrdersUnavailableError):
        return []  # Retry on the next local poll; do not advance on read failure.


def _buyer_batch(db, rows, listed, tracker, ref, now, mail_since):
    cursor = tracker.get('cursor', 0)
    recent = dict.fromkeys(tracker.get('recent', []))
    waiting, count, preview_ids = [], 0, []
    for row in rows:
        cursor = max(cursor, row['id'])
        if row['scope'] == 'foreign' or row['account_ref'] not in (None, ref):
            continue
        confirmed = row['scope'] == 'owned' or (row['scope'] == 'unknown' and row['item_id'] in listed)
        if not row['item_id'] or not confirmed or row['scope_item'] != row['item_id']:
            if now - row['notice_at'] <= 300:
                waiting.append(row['id'])
            continue
        token = _fingerprint(ref, row['platform_ref'] or row['source_id'] or row['id'])
        if token not in recent:
            recent[token] = None
            count += 1
            if mail_since is not None and row['notice_at'] >= mail_since:
                preview_ids.append(row['id'])
    detail = ''
    if preview_ids:
        # The same SQLite snapshot prevents a row changing between authorization
        # and projection. Never read media_json or include a remote attachment.
        ids = sorted(preview_ids)[:_MAIL_LIMIT]
        marks = ','.join('?' for _ in ids)
        selected = db.execute(f'''SELECT user_id, content_type,
            CASE WHEN content_type='text' THEN substr(content,1,?) END AS content
            FROM messages WHERE id IN ({marks}) AND role='user' AND notice_account=?
            AND notice_at>=? ORDER BY id''', (_PREVIEW_CHARS + 1, *ids, ref, mail_since))
        lines = [_message_preview(item) for item in selected]
        if count > len(lines):
            lines.append(f'另有 {count - len(lines)} 条消息，请在工作台查看。')
        detail = '\n\n'.join(lines)
    tracker.update(cursor=cursor, waiting=waiting[:200], recent=list(recent)[-512:])
    if not count:
        return []
    event = {'kind': 'buyer_message', 'message': MESSAGES['buyer_message'].format(n=count)}
    if detail:
        event['mail_detail'] = detail
    return [event]


def _handoffs(records, scope):
    uid, _, key = scope
    con = records._orders_connection(uid, key, 'chat_history.db')
    if con is None:
        return []
    with closing(con):
        if not records._table_exists(con, 'conversation_flags'):
            return []
        visible, args = records._customer_conversation_filter(con, uid, key)
        rows = con.execute(f'''SELECT flags.chat_id FROM conversation_flags flags
            WHERE flags.needs_human=1 AND EXISTS (
                SELECT 1 FROM messages WHERE messages.chat_id=flags.chat_id AND {visible})
            ORDER BY flags.chat_id LIMIT 200''', args)
        return [_fingerprint(row[0]) for row in rows]


def _refunds(records, scope):
    from trade_api import refund_events
    rows = refund_events(scope[0], scope[2])
    result = []
    for row in rows:
        stamp = records._message_time_value(row.get('updated_at'))
        if stamp > 10**12:
            stamp /= 1000
        if row.get('order_id') and stamp > 0:
            result.append((stamp, _fingerprint(row['order_id'], row.get('state'), stamp)))
    return sorted(result, reverse=True)[:200]


def _ai(ctx, scope):
    uid, sid, _ = scope
    # The existing route is a local readiness check, with no model request.
    info = ctx.get_ai_status(ctx.db.get_user_by_id(uid), ctx.db.get_shop_account(uid, account_id=sid))
    return int(bool(info.get('current_error_code') or (info.get('enabled') and not info.get('connection_available'))))


def collect(ctx, scope, wanted, threshold):
    """A temporarily unreadable source must not reset its incident or cursor."""
    values = {}
    sources = [
        ({'stock_zero', 'stock_low', 'offline', 'auth'}, lambda: _runtime(ctx, scope, threshold)),
        ({'delivery_failure', 'new_order'}, lambda: _orders(ctx.records, scope, wanted)),
        ({'needs_human'}, lambda: {'needs_human': _handoffs(ctx.records, scope)}),
        ({'refund'}, lambda: {'refund': _refunds(ctx.records, scope)}),
        ({'ai'}, lambda: {'ai': _ai(ctx, scope)}),
    ]
    for kinds, read in sources:
        if kinds & wanted:
            try:
                values.update(read())
            except Exception:
                # Neither database exceptions nor provider diagnostics are public.
                continue
    return {kind: value for kind, value in values.items() if kind in wanted}


def advance(state, values, cooldown, now):
    """Coalesce new arrivals during cooldown. Persistent conditions rearm on recovery."""
    events = []
    for kind, value in values.items():
        tracker = state[kind]
        if kind in STREAMS:
            since = tracker['since']
            seen = set(tracker.get('seen', []))
            fresh = {(stamp, token) for stamp, token in value if math.isfinite(stamp)
                     and since <= stamp <= now + 60 and token not in seen}
            if fresh:
                high = max(stamp for stamp, _ in fresh)
                at_high = {token for stamp, token in fresh if stamp == high}
                if high == since:
                    at_high |= seen
                tracker.update(since=high, seen=sorted(at_high), pending=tracker.get('pending', 0) + len(fresh))
            count = tracker.get('pending', 0)
        else:
            if isinstance(value, list):
                # Detect replacement of one pending case by another at equal count.
                changed = bool(set(value) - set(tracker.get('active', [])))
                tracker['active'] = sorted(value)
                count = len(value)
            else:
                count = value
                changed = count > 0 and not tracker.get('active')
                tracker['active'] = count > 0
            if changed or not count:
                tracker['pending'] = bool(count)
        if tracker.get('pending') and now - tracker.get('last', -cooldown) >= cooldown:
            tracker.update(last=now, pending=0)
            events.append({'kind': kind, 'message': MESSAGES[kind].format(n=count)})
    return events
