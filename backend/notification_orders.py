"""Read-only commercial signals. No network calls, buyer fields or fulfillment payloads."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import math
import re
import sqlite3

import sync_schedule
from account_storage import AccountStorage, AccountStorageError


FAST_EVENTS = {'new_order', 'order_paid', 'delivery_success'}
_PAGE = 200
_ZONE = timezone(timedelta(hours=8))
_METHODS = {'redeem': '卡密', 'material': '固定资料', 'pan': '网盘资料', 'api': '接口发货', 'image': '图片'}
_PRIVATE = re.compile(r'@|://|www\.|\d{7}|[a-zA-Z0-9_-]{24}|卡密[:：]|密码|授权码|验证码|[\x00-\x1f\x7f]', re.I)


def _label(value, size):
    if not isinstance(value, str) or _PRIVATE.search(value) or not value.isprintable():
        return ''
    return value.strip()[:size]


def _detail(row, titles, kind):
    parts = []
    product = _label(row['title'], 64) or _label(titles.get(row['item_id']), 64)
    if product:
        parts.append(f'商品：{product}')
    amount = row['amount']
    if isinstance(amount, str) and re.fullmatch(r'\d{1,12}(?:\.\d{1,2})?', amount, re.ASCII):
        parts.append(f'订单金额：¥{amount}')
    if kind == 'delivery_success' and row['method'] in _METHODS:
        parts.append('发货方式：' + _METHODS[row['method']])
    stamp = datetime.fromtimestamp(row['stamp'], _ZONE).strftime('%Y-%m-%d %H:%M:%S')
    parts.append(f'时间：{stamp}（北京时间）')
    return ' · '.join(parts)


def _page(db, query, tracker, source, now, catch_up):
    # Page by event time and rowid so bursts (even identical timestamps) can
    # drain over several checks. Keep independent cursors for the two stores.
    start, pos = tracker.get(source, (tracker['since'], 0))
    rows = db.execute(query + ''' AND stamp >= ? AND stamp <= ? AND (stamp > ? OR seq > ?)
                         ORDER BY stamp, seq LIMIT ?''', (start, now, start, pos, _PAGE)).fetchall()
    if rows:
        tracker[source] = [rows[-1]['stamp'], rows[-1]['seq']]
    elif catch_up and source in tracker:
        # Seller pages arrive newest first. A later page or delayed push may
        # contain an older event. Revisit a bounded tail on the slower pass.
        seen = tracker.get('recent', {})
        lower = max(tracker['since'], start - 86400)
        if len(seen) >= 2048:
            lower = max(lower, min(seen.values()) + 0.001)
        rows = db.execute(query + ''' AND stamp >= ? AND stamp <= ?
                           ORDER BY stamp DESC, seq DESC LIMIT ?''', (lower, start, _PAGE)).fetchall()
    return rows


def _platform(scope, ref, storage, state, now, details, catch_up):
    uid, _, key = scope
    if not ref or not {'new_order', 'order_paid'}.intersection(state):
        return {}
    out = {}
    with sync_schedule.connection(storage, uid, key, ref, timeout=0.3) as db:
        if db is None:
            return out
        fields = 'item_id, title, amount' if details else 'NULL AS item_id, NULL AS title, NULL AS amount'
        for kind, clock in (('new_order','created_at'), ('order_paid','paid_at')):
            if kind not in state:
                continue
            if kind == 'order_paid' and not db.execute("SELECT 1 FROM pragma_table_info('trades') WHERE name='paid_at'").fetchone():
                continue
            query = f'''SELECT rowid AS seq, order_id AS oid, {clock} AS stamp, {fields}, NULL AS method
                        FROM trades WHERE orders_at IS NOT NULL AND {clock} IS NOT NULL'''
            if kind == 'order_paid':
                query += " AND state IN ('awaiting_shipment','shipped','completed')"
            out[kind] = _page(db, query, state[kind], 'platform', now, catch_up)
    return out


def _delivery(records, scope, state, now, catch_up):
    if not {'order_paid','delivery_success'}.intersection(state):
        return {}
    db = records._orders_connection(scope[0], scope[2])
    if db is None:
        return {}
    with closing(db):
        columns = {row['name'] for row in db.execute('PRAGMA table_info(delivery_events)')}
        if not {'platform_order_id','verified_at','platform_status','paid_amount','status'}.issubset(columns):
            return {}
        out = {}
        proof = "platform_order_id IS NOT NULL AND verified_at IS NOT NULL AND platform_status='2' AND paid_amount IS NOT NULL"
        if 'order_paid' in state and {'notice_item_id','event_at'}.issubset(columns):
            # Only set for a verified live push. A sweep has no original payment time.
            out['order_paid'] = _page(db, f'''SELECT rowid AS seq,platform_order_id AS oid,event_at AS stamp,
                notice_item_id AS item_id, NULL AS title, paid_amount AS amount, NULL AS method
                FROM delivery_events WHERE notice_item_id IS NOT NULL AND status!='expired' AND {proof}''',
                state['order_paid'], 'delivery', now, catch_up)
        if 'delivery_success' in state and {'platform_shipped_at','delivered_at','delivery_type','item_id'}.issubset(columns):
            out['delivery_success'] = _page(db, f'''SELECT rowid AS seq,platform_order_id AS oid,platform_shipped_at AS stamp,
                item_id, NULL AS title, paid_amount AS amount, delivery_type AS method
                FROM delivery_events WHERE status='delivered' AND delivered_at IS NOT NULL AND platform_shipped_at IS NOT NULL
                AND platform_shipped_at >= delivered_at AND {proof}''', state['delivery_success'], 'delivery', now, catch_up)
        return out


def activity(ctx, scope, shop, state, now, details, messages, *, catch_up):
    """Return one notice per type per batch, with optional in-memory SMTP details."""
    if not FAST_EVENTS.intersection(state):
        return []
    uid, _, key = scope
    ref = shop['account_ref']
    storage = AccountStorage(ctx.records.TENANTS_ROOT)
    if not ref:
        return []
    for kind in FAST_EVENTS.intersection(state):
        tracker = state[kind]
        if tracker.get('seller') != ref:
            # A prior version tracked delivery rows as new orders. Start the
            # new source now on upgrade or rebind; never backfill old sales.
            tracker.clear()
            tracker['since'] = now
        tracker['seller'] = ref
    groups = {}
    for read in (lambda: _platform(scope, ref, storage, state, now, details, catch_up),
                 lambda: _delivery(ctx.records, scope, state, now, catch_up)):
        # Keep the cursor of a failed source intact. One temporarily locked DB
        # must not make another store's event disappear.
        checkpoint = {k: dict(state[k]) for k in FAST_EVENTS.intersection(state)}
        try:
            for kind, rows in read().items():
                if rows:
                    groups.setdefault(kind, []).extend(rows)
        except (OSError, sqlite3.Error, ValueError, AccountStorageError, ctx.records.OrdersUnavailableError):
            state.update(checkpoint)
    if not groups:
        return []
    # Check before publishing any event, not on every idle three-second poll.
    # The caller discards uncommitted cursors if the identity check fails.
    if sync_schedule.verified_ref(storage, uid, key) != ref:
        raise AccountStorageError('unverified notification source')
    titles = {}
    if details:
        snapshot = ctx.records.load_verified_snapshot(uid, key)
        if snapshot and snapshot.get('account_ref') == ref:
            titles = {str(p.get('id')): p.get('title') for p in snapshot.get('products', []) if isinstance(p, dict)}
    events = []
    for kind, rows in groups.items():
        tracker = state[kind]
        # The same paid order can arrive via IM and the seller mirror in either
        # order. Keep only non-reversible, shop-scoped deduplication tokens.
        seen = tracker.get('recent', {})
        fresh = {}
        for row in rows:
            oid, stamp = row['oid'], row['stamp']
            if (not isinstance(oid, str) or not re.fullmatch(r'[1-9][0-9]{0,63}', oid)
                    or type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp <= 0):
                continue
            token = hashlib.sha256(f'{ref}:{kind}:{oid}'.encode()).hexdigest()[:32]
            if token not in seen:
                fresh[token] = row
            seen[token] = max(stamp, seen.get(token, 0))
        tracker['recent'] = dict(sorted(seen.items(), key=lambda pair: pair[1])[-2048:])
        if not fresh:
            continue
        event = {'kind': kind, 'message': messages[kind].format(n=len(fresh))}
        if details:
            lines = [_detail(row, titles, kind) for row in list(fresh.values())[:10]]
            if len(fresh) > 10:
                lines.append(f'另有 {len(fresh) - 10} 笔，请在工作台查看。')
            event['mail_detail'] = '\n'.join(lines)
        events.append(event)
    return events


def mail_events(events, name):
    label = _label(name, 40)
    first = next((i for i, event in enumerate(events) if event.get('mail_detail')), None)
    if not label or first is None:
        return events
    out = [dict(event) for event in events]
    out[first]['mail_detail'] = '店铺：' + label + '\n' + out[first]['mail_detail']
    return out
