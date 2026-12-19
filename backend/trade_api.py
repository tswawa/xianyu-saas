"""Seller transactions. HTTP reads local snapshots, only the connected shop Worker talks to the platform."""
from __future__ import annotations

import re
import sqlite3
import time
from contextlib import contextmanager, closing
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

import records
from account_storage import AccountStorage
from shop_sync import load_verified_snapshot


SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
 order_id TEXT PRIMARY KEY, item_id TEXT, title TEXT, buyer_id TEXT,
 state TEXT NOT NULL DEFAULT 'unknown', amount TEXT, quantity INTEGER,
 created_at REAL, completed_at REAL, orders_at REAL,
 seller_rating TEXT NOT NULL DEFAULT 'unknown', buyer_rated INTEGER, ratings_at REAL,
 order_permission TEXT, rating_permission TEXT,
 refund TEXT NOT NULL DEFAULT 'unknown', refund_amount TEXT, refunds_at REAL, refund_changed_at REAL,
 observed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS trade_completed ON trades(completed_at,order_id);
CREATE INDEX IF NOT EXISTS trade_ratings ON trades(seller_rating,completed_at);
CREATE INDEX IF NOT EXISTS trade_refunds ON trades(refund,refunds_at);
CREATE TABLE IF NOT EXISTS streams (
 source TEXT PRIMARY KEY, status TEXT DEFAULT 'never', last_success REAL, requested REAL DEFAULT 0,
 retry_at REAL DEFAULT 0, page INTEGER DEFAULT 1, total INTEGER, message TEXT DEFAULT '',
 seen INTEGER DEFAULT 0, cycle REAL DEFAULT 0, automatic INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO streams(source) VALUES ('orders'),('ratings'),('refunds'),('metrics'),('metrics1'),('metrics30');
CREATE TABLE IF NOT EXISTS traffic (
 days INTEGER PRIMARY KEY, views INTEGER NOT NULL, exposures INTEGER NOT NULL, observed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS preferences (
 id INTEGER PRIMARY KEY CHECK(id=1), auto_sync INTEGER DEFAULT 0, mode TEXT DEFAULT 'off',
 text TEXT DEFAULT '', level TEXT DEFAULT 'positive', anonymous INTEGER DEFAULT 0,
 delay INTEGER DEFAULT 30, enabled_at REAL, revision INTEGER DEFAULT 0
);
INSERT OR IGNORE INTO preferences(id) VALUES(1);
CREATE TABLE IF NOT EXISTS rating_templates (
 name TEXT PRIMARY KEY, text TEXT NOT NULL, level TEXT NOT NULL, anonymous INTEGER NOT NULL,
 updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS rating_jobs (
 order_id TEXT PRIMARY KEY, origin TEXT NOT NULL, status TEXT NOT NULL, reason TEXT DEFAULT '',
 text TEXT NOT NULL, level TEXT NOT NULL, anonymous INTEGER NOT NULL, revision INTEGER NOT NULL,
 created_at REAL NOT NULL, due_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS rating_due ON rating_jobs(status,due_at);
PRAGMA user_version=1;
"""


class Rating(BaseModel):
    level: Literal['positive', 'neutral', 'negative']
    text: StrictStr = Field(max_length=200)
    anonymous: StrictBool = False


class Preferences(Rating):
    auto_sync: StrictBool
    mode: Literal['off', 'completed', 'buyer_first']
    delay: int = Field(ge=0, le=10080, strict=True)
    revision: int = Field(ge=0, strict=True)


class AutoSync(BaseModel):
    model_config = ConfigDict(extra='forbid')
    auto_sync: StrictBool
    revision: int = Field(ge=0, strict=True)


class Template(Rating):
    name: StrictStr = Field(min_length=1, max_length=40)


class Submit(Rating):
    confirmed: Literal[True]
    order_id: StrictStr = Field(pattern=r'^[0-9]{1,64}$')
    observed_at: float


def _identity(uid, key):
    snapshot = load_verified_snapshot(uid, key)
    ref = snapshot.get('account_ref') if snapshot else None
    if isinstance(ref, str) and re.fullmatch('[0-9a-f]{16}', ref):
        return ref
    return None


@contextmanager
def _database(uid, key, *, write=False, expected=None):
    """Use a different database for every verified seller, including a rebound account."""
    ref = _identity(uid, key)
    if not ref or (expected and expected != ref):
        if write:
            raise HTTPException(409, '请先连接当前店铺并同步商品')
        yield None
        return
    name = f'trades-{ref}.db'
    try:
        path = records._orders_file(uid, key, name)
        if path is None and not write:
            yield None
            return
        if path is None:
            storage = AccountStorage(records.TENANTS_ROOT)
            try:
                storage.create_text(uid, key, name, '')
            except FileExistsError:
                pass
            path = records._orders_file(uid, key, name)
        if not path or path.stat().st_nlink != 1:
            raise records.OrdersUnavailableError()
        for suffix in ('-wal', '-shm', '-journal'):
            records._orders_file(uid, key, name + suffix)
        with closing(sqlite3.connect(path.as_uri() + ('?mode=rw' if write else '?mode=ro'), uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if write and version == 0:
                db.executescript('BEGIN IMMEDIATE;\n' + SCHEMA + '\nCOMMIT;')
            elif version != 1:
                raise records.OrdersUnavailableError()
            if not write:
                db.execute('PRAGMA query_only=ON')
            with db:
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                yield db
    except (records.OrdersUnavailableError, OSError, sqlite3.Error) as exc:
        raise HTTPException(503, '交易快照暂不可用，请稍后再试') from exc


def _settings(db):
    if db is None:
        return {'mode': 'off', 'text': '', 'anonymous': False, 'level': 'positive', 'delay': 30,
                'revision': 0, 'auto_sync': False, 'enabled_at': None}
    row = dict(db.execute('SELECT * FROM preferences WHERE id=1').fetchone())
    for name in ('auto_sync', 'anonymous'):
        row[name] = bool(row[name])
    return row


def _cancel_periodic_sync(db):
    # Manual requests and rating checks are independent of the periodic setting.
    db.execute("""UPDATE streams SET requested=0, automatic=0, page=1, seen=0,
        status=CASE WHEN last_success IS NULL THEN 'never' ELSE 'stale' END
        WHERE automatic=1 AND requested>0""")


def _templates(db):
    if db is None:
        return []
    return [dict(row, anonymous=bool(row['anonymous'])) for row in db.execute(
        'SELECT name,text,level,anonymous FROM rating_templates ORDER BY updated_at DESC')]


def _sources(db):
    if db is None:
        return {}
    result = {}
    for r in db.execute('SELECT * FROM streams'):
        row = dict(r)
        if row['status'] == 'ok' and time.time() - row['last_success'] > 1800:
            row['status'] = 'stale'
        result[row['source']] = row
    return result


def refund_events(user_id, account_key):
    with _database(user_id, account_key) as db:
        return [] if db is None else [dict(r) for r in db.execute(
            "SELECT order_id,refund AS state,refund_changed_at AS updated_at FROM trades "
            "WHERE refund IN ('active','refunded') ORDER BY refund_changed_at DESC LIMIT 100")]


def _deliveries(uid, key, ids):
    if not ids:
        return {}
    try:
        con = records._orders_connection(uid, key)
        if con is None:
            return {}
        with closing(con):
            source = records._order_source_sql(con)
            if not source:
                return {}
            marks = ','.join('?' for _ in ids)
            return {row['platform_order_id']: dict(row) for row in con.execute(
                source + 'SELECT platform_order_id,status,delivered_at,platform_shipped_at FROM orders_source '
                f'WHERE platform_order_id IN ({marks})', ids)}
    except (sqlite3.Error, records.OrdersUnavailableError, OSError):
        return {}


def _read_list(db, view, state, q, page, size, start, end):
    filters, params = [], []
    if view == 'ratings':
        filters.append("(t.ratings_at IS NOT NULL OR t.state='completed' OR j.order_id IS NOT NULL)")
    if view == 'refunds':
        filters.append("t.refund IN ('active','refunded','withdrawn')")
    if state != 'all':
        field, choices = {
            'orders': ('t.state', ('awaiting_payment','awaiting_shipment','shipped','completed','closed','unknown')),
            'ratings': ('t.seller_rating', ('eligible','rated','ineligible','unknown')),
            'refunds': ('t.refund', ('active','refunded','withdrawn')),
        }[view]
        if state not in choices:
            raise HTTPException(400, '无效的筛选状态')
        filters.append(field + '=?')
        params.append(state)
    if q.strip():
        filters.append('(t.order_id=? OR t.item_id=? OR instr(t.title,?)>0)')
        params.extend([q.strip()] * 3)
    if start and end and start >= end:
        raise HTTPException(400, '结束时间应晚于开始时间')
    for value, op in ((start, '>='), (end, '<')):
        if value:
            filters.append(f't.created_at {op} ?')
            params.append(value)
    if db is None:
        return [], 0
    source = ' FROM trades t LEFT JOIN rating_jobs j USING(order_id)'
    if filters:
        source += ' WHERE ' + ' AND '.join(filters)
    total = db.execute('SELECT COUNT(*)' + source, params).fetchone()[0]
    results = db.execute('SELECT t.*,j.status AS task_status,j.reason AS task_reason,j.due_at,j.updated_at AS task_updated_at' + source +
                         ' ORDER BY COALESCE(t.created_at,t.completed_at,0) DESC, t.order_id DESC LIMIT ? OFFSET ?',
                         params + [size, (page - 1) * size])
    items = []
    for row in results:
        item = dict(row)
        if item['buyer_rated'] is not None:
            item['buyer_rated'] = bool(item['buyer_rated'])
        items.append(item)
    return items, total


def _summary(db, since, until, days):
    stats = {'count': 0, 'quantity': 0, 'revenue': '0.00', 'missing_amount': 0, 'refunds': 0,
             'active_refunds': 0, 'refunded_amount': '0.00', 'unknown_refund_amounts': 0,
             'products': [], 'exposures': None, 'views': None, 'last_success': None, 'undated': 0}
    if db is None:
        return stats
    sources = _sources(db)
    stats['last_success'] = sources['orders']['last_success']
    stats['coverage'] = sources['orders']['status']
    metric_source = 'metrics' if days == 7 else f'metrics{days}'
    stats['traffic_status'] = sources[metric_source]['status']
    traffic = db.execute('SELECT * FROM traffic WHERE days=?', (days,)).fetchone()
    if traffic and stats['traffic_status'] == 'ok':
        stats.update(views=traffic['views'], exposures=traffic['exposures'])
    totals = {}
    revenue = Decimal(0)
    refunds = Decimal(0)
    for row in db.execute('SELECT item_id,title,state,quantity,amount,completed_at,refund,refund_amount FROM trades '
                          'WHERE completed_at>=? AND completed_at<?', (since, until)):
        if row['refund'] == 'active':
            stats['active_refunds'] += 1
        elif row['refund'] == 'refunded':
            stats['refunds'] += 1
            if row['refund_amount'] is not None:
                refunds += Decimal(row['refund_amount'])
            else:
                stats['unknown_refund_amounts'] += 1
        if row['state'] != 'completed':
            continue
        stats['count'] += 1
        stats['quantity'] += row['quantity'] or 0
        if row['amount'] is None:
            stats['missing_amount'] += 1
        amount = Decimal(row['amount'] or '0')
        revenue += amount
        k = row['item_id'] or ''
        group = totals.setdefault(k, {'title': row['title'] or k or '未识别商品', 'quantity': 0, 'revenue': Decimal(0)})
        group['quantity'] += row['quantity'] or 0
        group['revenue'] += amount
    stats['undated'] = db.execute("SELECT COUNT(*) FROM trades WHERE state='completed' AND completed_at IS NULL").fetchone()[0]
    stats['revenue'] = format(revenue, '.2f')
    stats['refunded_amount'] = format(refunds, '.2f')
    for group in sorted(totals.values(), key=lambda x: (x['quantity'], x['revenue']), reverse=True)[:10]:
        stats['products'].append({**group, 'revenue': format(group['revenue'], '.2f')})
    return stats


def router(ctx):
    routes = APIRouter(prefix='/api/bot/trades')
    auth = Depends(ctx.Auth.current_user)
    shop = Depends(ctx.current_shop_account)

    @routes.get('')
    def get_trades(view: Literal['orders','ratings','refunds']='orders', state: str='all',
                   q: str=Query('', max_length=128), page: int=Query(1, ge=1, le=100000),
                   size: int=Query(20, ge=1, le=100), start: int=Query(0, ge=0, le=253402300799),
                   end: int=Query(0, ge=0, le=253402300799), user=auth, account=shop):
        ctx._require_permission(user, 'records.read')
        uid, key = user['id'], account['account_key']
        with _database(uid, key, expected=account['account_ref']) as db:
            items, total = _read_list(db, view, state, q, page, size, start, end)
            result = {'items': items, 'total': total, 'page': page, 'size': size,
                      'sources': _sources(db), 'settings': _settings(db), 'templates': _templates(db)}
        delivery = _deliveries(uid, key, [row['order_id'] for row in items])
        for row in items:
            row['delivery'] = delivery.get(row['order_id'])
        result['running'] = ctx.worker_manager.is_running(uid, key)
        return result

    @routes.get('/analytics')
    def analytics(days: int=7, user=auth, account=shop):
        ctx._require_permission(user, 'analytics.read')
        if days not in (1,7,30):
            raise HTTPException(400, '请选择今天、近 7 天或近 30 天')
        now = datetime.now(timezone(timedelta(hours=8)))
        since = (now.replace(hour=0,minute=0,second=0,microsecond=0) - timedelta(days=days-1)).timestamp()
        rows = []
        for target in ctx.db.list_shop_accounts(user['id']):
            try:
                with _database(user['id'], target['account_key'], expected=target['account_ref']) as db:
                    summary = _summary(db, since, now.timestamp(), days)
            except HTTPException:
                summary = {'coverage': 'unavailable'}
            rows.append({'key': target['account_key'], 'name': target['display_name'] or target['account_key'], **summary})
        return {'shops': rows, 'days': days, 'since': since}

    @routes.post('/sync')
    def sync(user=auth, account=shop):
        ctx._require_permission(user, 'shop.configure')
        uid, key = user['id'], account['account_key']
        if not ctx.worker_manager.is_running(uid, key):
            raise HTTPException(409, '请先在店铺管理中启动此店铺')
        now = time.time()
        with _database(uid, key, write=True, expected=account['account_ref']) as db:
            db.execute("UPDATE streams SET requested=?,status='queued',message='',automatic=0 WHERE requested=0 AND retry_at<=?", (now,now))
            return {'sources': _sources(db)}

    @routes.put('/auto-sync')
    def auto_sync(body: AutoSync, user=auth, account=shop):
        ctx._require_permission(user, 'shop.configure')
        with _database(user['id'], account['account_key'], write=True, expected=account['account_ref']) as db:
            # BEGIN IMMEDIATE keeps this check and update atomic with rating settings and scheduling.
            prefs = _settings(db)
            if body.revision != prefs['revision']:
                raise HTTPException(409, '设置已变化，请刷新后重新操作')
            if body.auto_sync == prefs['auto_sync']:
                return prefs  # Keep the revision of already queued ratings valid.
            if prefs['mode'] != 'off':
                raise HTTPException(409, '请先在评价管理中关闭自动评价，再更改自动同步')
            db.execute('UPDATE preferences SET auto_sync=?,revision=revision+1 WHERE id=1', (body.auto_sync,))
            if not body.auto_sync:
                _cancel_periodic_sync(db)
            return _settings(db)

    @routes.put('/settings')
    def settings(body: Preferences, user=auth, account=shop):
        ctx._require_permission(user, 'shop.configure')
        if body.mode != 'off' and (not body.text.strip() or not body.auto_sync):
            raise HTTPException(400, '自动评价需要启用定时同步并填写评价内容')
        with _database(user['id'], account['account_key'], write=True, expected=account['account_ref']) as db:
            now = time.time()
            changed = db.execute('''UPDATE preferences SET mode=?,text=?,level=?,anonymous=?,delay=?,auto_sync=?,
                enabled_at=CASE WHEN ?='off' THEN NULL WHEN mode='off' THEN ? ELSE enabled_at END,
                revision=revision+1 WHERE id=1 AND revision=?''', (body.mode,body.text.strip(),body.level,
                body.anonymous,body.delay,body.auto_sync,body.mode,now,body.revision))
            if not changed.rowcount:
                raise HTTPException(409, '设置已变化，请刷新后重新操作')
            db.execute("DELETE FROM rating_jobs WHERE origin='auto' AND status='pending'")
            if not body.auto_sync:
                _cancel_periodic_sync(db)
            return _settings(db)

    @routes.post('/templates')
    def add_template(body: Template, user=auth, account=shop):
        ctx._require_permission(user, 'shop.configure')
        name = body.name.strip()
        if not name or not name.isprintable() or not body.text.strip():
            raise HTTPException(400, '请填写模板名称与评价正文')
        with _database(user['id'], account['account_key'], write=True, expected=account['account_ref']) as db:
            if db.execute('SELECT COUNT(*) FROM rating_templates').fetchone()[0] >= 50:
                raise HTTPException(409, '本店最多保存 50 个模板')
            if not db.execute('INSERT OR IGNORE INTO rating_templates VALUES(?,?,?,?,?)',
                              (name, body.text.strip(), body.level, body.anonymous, time.time())).rowcount:
                raise HTTPException(409, '模板重名，请换个名称')
            return {'templates': _templates(db)}

    @routes.delete('/templates')
    def remove_template(name: str=Query(min_length=1,max_length=40), user=auth, account=shop):
        ctx._require_permission(user, 'shop.configure')
        with _database(user['id'], account['account_key'], write=True, expected=account['account_ref']) as db:
            db.execute('DELETE FROM rating_templates WHERE name=?', (name,))
            return {'templates': _templates(db)}

    @routes.post('/rating')
    def submit(body: Submit, user=auth, account=shop):
        ctx._require_permission(user, 'shop.configure')
        if not body.confirmed or not body.text.strip():
            raise HTTPException(400, '请填写并确认对本次交易的评价')
        if not ctx.worker_manager.is_running(user['id'], account['account_key']):
            raise HTTPException(409, '店铺未运行')
        now = time.time()
        with _database(user['id'], account['account_key'], write=True, expected=account['account_ref']) as db:
            row = db.execute('SELECT * FROM trades WHERE order_id=?', (body.order_id,)).fetchone()
            if (not row or row['observed_at'] != body.observed_at or row['state'] != 'completed'
                    or not row['item_id'] or not row['buyer_id']
                    or row['seller_rating'] != 'eligible' or row['refund'] != 'none'
                    or min(row['orders_at'] or 0, row['ratings_at'] or 0) < now - 1800):
                raise HTTPException(409, '请先同步订单，核实成交状态、评价资格及售后情况')
            try:
                db.execute("DELETE FROM rating_jobs WHERE order_id=? AND status IN ('skipped','rejected') AND updated_at<?",
                           (body.order_id, min(row['orders_at'], row['ratings_at'])))
                db.execute('''INSERT INTO rating_jobs(order_id,origin,status,text,level,anonymous,revision,created_at,due_at,updated_at)
                    VALUES(?,'manual','pending',?,?,?,0,?,?,?)''',
                    (body.order_id,body.text.strip(),body.level,body.anonymous,now,now,now))
            except sqlite3.IntegrityError:
                raise HTTPException(409, '已有评价任务，请核对结果后再处理') from None
        return {'queued': True}

    return routes
