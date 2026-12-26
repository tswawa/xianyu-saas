"""Read-only, single-shop projections for the operations assistant."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re

from fastapi import HTTPException

import advanced_delivery
import notification_events
import records
import shop_storage
import shop_sync
import trade_api
from fulfillment_config import item_ids


CST = timezone(timedelta(hours=8))
VIEWS = {
    'orders': ('平台订单', ('all', 'awaiting_payment', 'awaiting_shipment', 'shipped', 'completed', 'closed', 'unknown')),
    'ratings': ('评价', ('all', 'eligible', 'rated', 'ineligible', 'unknown')),
    'refunds': ('退款', ('all', 'active', 'refunded', 'withdrawn')),
}
TRADE_NAMES = {f'{view}_list': view for view in VIEWS}
TRADE_NAMES.update(business_summary='orders', trade_settings_get='ratings')


def _time(stamp):
    return datetime.fromtimestamp(stamp, CST).isoformat(timespec='seconds') if stamp else None


def _source(stream):
    return {'status': stream.get('status', 'never'), 'last_success': _time(stream.get('last_success')),
            'seen': stream.get('seen'), 'total': stream.get('total')}


def _trade_snapshot(run, name, args, now):
    uid, key = run['user_id'], run['account_key']
    view = TRADE_NAMES[name]
    with trade_api._database(uid, key, expected=run['account_ref']) as db:
        sources = trade_api._sources(db)
        stream = _source(sources.get(view, {}))
        if name == 'trade_settings_get':
            prefs = trade_api._settings(db)
            data = {k: prefs[k] for k in ('auto_sync', 'mode', 'enabled_at', 'delay', 'anonymous', 'level')}
            data['enabled_at'] = _time(data['enabled_at'])
            data['interval_minutes'] = prefs['interval_minutes']
            data['streams'] = {k: _source(sources.get(k, {})) for k in VIEWS}
            data['jobs'] = {} if db is None else dict(db.execute('SELECT status, count(*) FROM rating_jobs GROUP BY status'))
            return data, '已查看本店同步进度和自动评价设置'
        if not stream['last_success']:
            return {'source': stream, 'available': False}, f'{VIEWS[view][0]}尚无成功同步记录'
        if name == 'business_summary':
            days = args.get('days', 7)
            end = datetime.fromtimestamp(now, CST)
            start = end.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
            data = trade_api._summary(db, start.timestamp(), now, days)
            for product in data['products']:
                product['title'] = product['title'][:100]
            data.update(days=days, since=start.isoformat(), source=stream, available=True, untrusted_data=True)
            return data, f'已统计本店近 {days} 天的成交数据'
        state = args.get('state', 'all')
        rows, total = trade_api._read_list(db, view, state, args.get('query', ''), args.get('page', 1), 20, 0, 0)
        items = []
        for row in rows:
            # Buyer identifiers, full order IDs, reviews and task text are private.
            item = {k: row[k] for k in ('item_id', 'state', 'amount', 'quantity', 'seller_rating', 'buyer_rated',
                                         'refund', 'refund_amount', 'task_status')}
            item.update(order_suffix=str(row['order_id'])[-4:], title=str(row['title'] or '')[:100],
                        created_at=_time(row['created_at']), completed_at=_time(row['completed_at']))
            items.append(item)
        page = args.get('page', 1)
        return {'source': stream, 'available': True, 'state': state, 'total': total, 'items': items,
                'page': page, 'has_more': page * 20 < total, 'untrusted_data': True}, f'本店{VIEWS[view][0]}匹配 {total} 条'


def _notification_status(db, run):
    scope = run['user_id'], run['shop_account_id']
    with db._lock:
        # No credential blobs, receiver addresses, or message bodies enter model context.
        settings = db.con.execute('''SELECT enabled,options FROM notification_settings
            WHERE user_id=? AND account_id=?''', scope).fetchone()
        rows = db.con.execute('''SELECT kind,created_at,results FROM notification_events
            WHERE user_id=? AND account_id=? ORDER BY id DESC LIMIT 10''', scope).fetchall()
    options = json.loads(settings['options']) if settings else {}
    channels = ('qq', 'wecom', 'smtp')
    enabled_channels = set(options.get('channels', []))
    if options.get('smtp_ref') != run['account_ref']:
        enabled_channels.discard('smtp')
    history = []
    for row in rows:
        results = json.loads(row['results'])
        outcomes = {k: results[k] for k in channels if results.get(k) in ('sent', 'failed', 'pending', 'cancelled', 'unknown')}
        if row['kind'] in notification_events.MESSAGES or row['kind'] == 'test':
            history.append({'kind': row['kind'], 'time': _time(row['created_at']), 'channels': outcomes})
    return {'enabled': bool(settings and settings['enabled']),
            'channels': {k: k in enabled_channels for k in channels},
            'events': [k for k in notification_events.MESSAGES if k in options.get('events', [])],
            'recent': history}, '已检查本店通知开关和最近 10 条记录'


def _product_actions(db, run):
    with db._lock:
        rows = db.con.execute('''SELECT item_id,action,before_value,target,state,confirmed_at FROM product_actions
            WHERE user_id=? AND account_id=? AND generation=? AND account_ref=? AND mode='web'
            AND confirmed_at IS NOT NULL ORDER BY confirmed_at DESC LIMIT 20''',
            (run['user_id'], run['shop_account_id'], run['generation'], run['account_ref'])).fetchall()
    history = [{**dict(r), 'confirmed_at': _time(r['confirmed_at'])} for r in rows]
    return {'recent': history}, f'已查到本店最近 {len(history)} 条商品操作记录'


def _delivery_audit(tools, run):
    snapshot, products = tools._products(run)
    document = tools.fulfillment.read_products(run['user_id'], run['account_key'])
    independent = advanced_delivery.statuses(document, set(products))
    states = {}
    for binding in document['types']:
        for oid in item_ids(binding):
            states[oid] = 'conflict' if oid in states else 'enabled' if binding.get('enabled', True) else 'paused'
    for oid, profile in independent.items():
        states[oid] = 'conflict' if not profile['configured'] else 'enabled' if profile['enabled'] else 'paused'
    counts = Counter()
    issues = []
    for oid, product in products.items():
        state = states.get(oid, 'unconfigured')
        counts[state] += 1
        if state != 'enabled' and len(issues) < 30:
            issues.append({'item_id': oid, 'title': str(product.get('title') or '')[:100], 'status': state})
    return {'counts': dict(counts), 'issues': issues, 'issue_list_truncated': len(products) - counts['enabled'] > len(issues),
            'snapshot_truncated': bool(snapshot.get('truncated')), 'untrusted_data': True}, f'已检查 {len(products)} 件商品的发货绑定'


def read(tools, run, name, args):
    uid, key = run['user_id'], run['account_key']
    if name in TRADE_NAMES or name == 'inbox_summary':
        # These readers locate shop data via process settings. Do not resolve an
        # operation against another root, even if its numeric user ID matches.
        root = Path(tools.storage.root).resolve()
        if any(Path(mod.TENANTS_ROOT).resolve() != root for mod in (records, shop_sync)):
            raise ValueError('different store')
        if not re.fullmatch('[0-9a-f]{16}', run['account_ref']) or trade_api._identity(uid, key) != run['account_ref']:
            raise HTTPException(409, '店铺身份未验证')
    if name in TRADE_NAMES:
        return _trade_snapshot(run, name, args, tools.clock())
    if name == 'notification_status':
        return _notification_status(tools.db, run)
    if name == 'product_actions_list':
        return _product_actions(tools.db, run)
    if name == 'inbox_summary':
        return {**records.conversation_unread_totals(uid, key), 'limit': 1000}, '已统计本店未读与待人工会话'
    if name == 'delivery_audit':
        return _delivery_audit(tools, run)
    if name == 'storage_usage':
        with tools.db._lock:
            runtime = tools.db.con.execute('SELECT state,pid FROM worker_runtimes WHERE user_id=? AND account_id=?',
                                           (uid, run['shop_account_id'])).fetchone()
        running = bool(runtime and (runtime['state'] != 'stopped' or runtime['pid']))
        usage, _ = shop_storage.snapshot(tools.storage.account_dir(uid, key), tenants_root=tools.storage.root, running=running)
        return {k: usage[k] for k in ('sizes', 'total_bytes', 'limited', 'cleanup_bytes', 'cleanup_count', 'protected_count')}, '已统计本店存储占用和可清理的归档'
    raise ValueError('unknown workbench tool')
