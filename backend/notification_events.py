"""Read bounded shop-local signals. Only counts and fixed phrases can leave here."""
from __future__ import annotations

import hashlib
import json
import math
from contextlib import closing


MESSAGES = {
    'stock_zero': '卡密可用库存为 0，请及时补充',
    'stock_low': '卡密库存偏低，剩余 {n} 份',
    'offline': '店铺连接或自动客服已离线',
    'auth': '店铺登录失效或需要安全验证',
    'delivery_failure': '有 {n} 笔发货异常，请核对订单',
    'needs_human': '有 {n} 个会话等待人工处理',
    'new_order': '收到 {n} 笔新订单',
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
        return {'new_order': [], 'delivery_failure': []}
    with closing(con):
        source = records._order_source_sql(con)
        if source is None:
            return {'new_order': [], 'delivery_failure': []}
        result = {}
        if 'new_order' in wanted:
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
