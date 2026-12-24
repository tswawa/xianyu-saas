"""Seller transactions. HTTP reads local snapshots, only the connected shop Worker talks to the platform."""
from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager, closing
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, field_validator

import records
import sync_schedule
from account_storage import AccountStorage, AccountStorageError


_UNSPECIFIED = object()


class Rating(BaseModel):
    level: Literal['positive', 'neutral', 'negative']
    text: StrictStr = Field(max_length=200)
    anonymous: StrictBool = False

    @field_validator('text')
    @classmethod
    def check_feedback_length(cls, text):
        # Match the seller's HTML textarea, including surrogate pairs.
        if len(text.encode('utf-16-le')) > 400:
            raise ValueError('评价内容最多 200 字，部分表情占两个字符')
        return text


class Preferences(Rating):
    auto_sync: StrictBool = True  # Accepted from old clients; cannot control reads.
    confirmed: StrictBool = False
    mode: Literal['off', 'completed', 'buyer_first']
    delay: int = Field(ge=0, le=10080, strict=True)
    revision: int = Field(ge=0, strict=True)


class SyncInterval(BaseModel):
    model_config = ConfigDict(extra='forbid')
    interval_minutes: int = Field(ge=sync_schedule.MIN_MINUTES, le=sync_schedule.MAX_MINUTES, strict=True)
    interval_revision: int = Field(ge=0, strict=True)


class AutoSync(BaseModel):
    model_config = ConfigDict(extra='forbid')
    auto_sync: StrictBool
    revision: int = Field(ge=0, strict=True)


class Template(Rating):
    name: StrictStr = Field(min_length=1, max_length=40)


class Submit(Rating):
    confirmed: StrictBool
    order_id: StrictStr = Field(pattern=r'^[0-9]{1,64}$')
    observed_at: float


def _identity(uid, key):
    try:
        return sync_schedule.verified_ref(AccountStorage(records.TENANTS_ROOT), uid, key)
    except (AccountStorageError, OSError):
        return None


@contextmanager
def _database(uid, key, *, write=False, expected=_UNSPECIFIED):
    """Use a different database for every verified seller, including a rebound account."""
    ref = _identity(uid, key)
    if not ref or (expected is not _UNSPECIFIED and expected != ref):
        if write:
            raise HTTPException(409, '请先连接当前店铺并同步商品')
        yield None
        return
    try:
        storage = AccountStorage(records.TENANTS_ROOT)
        with sync_schedule.connection(storage, uid, key, ref, write=write) as db:
            if db is None:
                yield None
                return
            with db:
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                yield db
    except (AccountStorageError, OSError, sqlite3.Error) as exc:
        raise HTTPException(503, '交易快照暂不可用，请稍后再试') from exc


def _settings(db):
    cadence = sync_schedule.schedule_settings(db)
    if db is None:
        return {'mode': 'off', 'text': '', 'anonymous': False, 'level': 'positive', 'delay': 30,
                'revision': 0, 'auto_sync': True, 'enabled_at': None, **cadence}
    row = dict(db.execute('SELECT * FROM preferences WHERE id=1').fetchone())
    # A disabled legacy setup is not consent to publish, even if it retained a mode.
    if (row['auto_sync'] != 1 or not row['enabled_at'] or not (row['text'] or '').strip()
            or row['mode'] not in ('completed', 'buyer_first')):
        row.update(mode='off', enabled_at=None)
    return {**row, 'anonymous': bool(row['anonymous']), 'auto_sync': True, **cadence}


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


# The order list may keep offering RATE after the seller endpoint refused it.
# Use the same decision for previously saved rows, filters, and manual submissions.
_RATING_STATE = """CASE WHEN t.seller_rating != 'rated' AND j.status='rejected' AND (
    j.reason IN ('rating_expired','already_rated') OR
    (j.reason='rating_not_allowed' AND (t.rating_permission IS NOT 'eligible'
        OR COALESCE(t.ratings_at,0)<=j.updated_at)))
    THEN 'ineligible' ELSE t.seller_rating END"""


def _read_list(db, view, state, q, page, size, start, end):
    filters, params = [], []
    if view == 'ratings':
        filters.append("(t.ratings_at IS NOT NULL OR t.state='completed' OR j.order_id IS NOT NULL)")
    if view == 'refunds':
        filters.append("t.refund IN ('active','refunded','withdrawn')")
    if state != 'all':
        field, choices = {
            'orders': ('t.state', ('awaiting_payment','awaiting_shipment','shipped','completed','closed','unknown')),
            'ratings': (_RATING_STATE, ('eligible','rated','ineligible','unknown')),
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
    results = db.execute(f'SELECT t.*, {_RATING_STATE} AS rating_state, j.origin AS task_origin,j.status AS task_status,j.reason AS task_reason,j.due_at,j.updated_at AS task_updated_at' + source +
                         ' ORDER BY COALESCE(t.created_at,t.completed_at,0) DESC, t.order_id DESC LIMIT ? OFFSET ?',
                         params + [size, (page - 1) * size])
    items = []
    for row in results:
        item = dict(row)
        item['seller_rating'] = item.pop('rating_state')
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

    @routes.put('/sync-interval')
    def sync_interval(body: SyncInterval, user=auth, account=shop):
        ctx._require_permission(user, 'shop.configure')
        with _database(user['id'], account['account_key'], write=True, expected=account['account_ref']) as db:
            current = sync_schedule.schedule_settings(db)
            if body.interval_revision != current['interval_revision']:
                raise HTTPException(409, '同步时间已变化，请刷新后重新设置')
            if body.interval_minutes != current['interval_minutes']:
                db.execute('UPDATE sync_schedule SET interval_minutes=?,revision=revision+1 WHERE id=1',
                           (body.interval_minutes,))
            return sync_schedule.schedule_settings(db)

    @routes.put('/auto-sync')
    def auto_sync(body: AutoSync, user=auth, account=shop):
        ctx._require_permission(user, 'shop.configure')
        if not body.auto_sync:
            raise HTTPException(409, '本店自动同步常驻，请调整同步时间')
        with _database(user['id'], account['account_key'], write=True, expected=account['account_ref']) as db:
            prefs = _settings(db)
            if body.revision != prefs['revision']:
                raise HTTPException(409, '设置已变化，请刷新后重新操作')
            return prefs

    @routes.put('/settings')
    def settings(body: Preferences, user=auth, account=shop):
        ctx._require_permission(user, 'shop.configure')
        enabled = body.mode != 'off'
        if enabled and (not body.text.strip() or not body.confirmed or not body.auto_sync):
            raise HTTPException(400, '请填写评价内容并确认启用自动评价')
        with _database(user['id'], account['account_key'], write=True, expected=account['account_ref']) as db:
            prefs = _settings(db)
            if body.revision != prefs['revision']:
                raise HTTPException(409, '设置已变化，请刷新后重新操作')
            now = time.time()
            enabled_at = (prefs['enabled_at'] or now) if enabled else None
            db.execute('''UPDATE preferences SET mode=?,text=?,level=?,anonymous=?,delay=?,auto_sync=?,
                enabled_at=?,revision=revision+1 WHERE id=1''', (body.mode,body.text.strip(),body.level,
                body.anonymous,body.delay,enabled,enabled_at))
            # Preserve the order-id fence: a later read must not resurrect a cancelled task.
            db.execute("""UPDATE rating_jobs SET status='skipped',reason='settings_changed',updated_at=?
                          WHERE origin='auto' AND status='pending'""", (now,))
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
        if not body.confirmed:
            raise HTTPException(422, '请确认对本次交易的评价')
        if not body.text.strip():
            raise HTTPException(400, '请填写评价内容')
        if not ctx.worker_manager.is_running(user['id'], account['account_key']):
            raise HTTPException(409, '店铺未运行')
        now = time.time()
        with _database(user['id'], account['account_key'], write=True, expected=account['account_ref']) as db:
            row = db.execute(f'''SELECT t.*, {_RATING_STATE} AS rating_state, j.reason AS task_reason
                FROM trades t LEFT JOIN rating_jobs j USING(order_id) WHERE t.order_id=?''', (body.order_id,)).fetchone()
            if row and row['rating_state'] == 'ineligible' and row['task_reason'] == 'rating_not_allowed':
                raise HTTPException(409, '闲鱼暂不允许评价这笔订单')
            if (not row or row['observed_at'] != body.observed_at or row['state'] != 'completed'
                    or not row['item_id'] or not row['buyer_id']
                    or row['rating_state'] != 'eligible' or row['refund'] != 'none'
                    or min(row['orders_at'] or 0, row['ratings_at'] or 0) < now - 1800):
                raise HTTPException(409, '请先同步订单，核实成交状态、评价资格及售后情况')
            try:
                db.execute("""DELETE FROM rating_jobs WHERE order_id=? AND status IN ('skipped','rejected')
                           AND reason NOT IN ('rating_expired','already_rated') AND updated_at<?""",
                           (body.order_id, min(row['orders_at'], row['ratings_at'])))
                db.execute('''INSERT INTO rating_jobs(order_id,origin,status,text,level,anonymous,revision,created_at,due_at,updated_at)
                    VALUES(?,'manual','pending',?,?,?,0,?,?,?)''',
                    (body.order_id,body.text.strip(),body.level,body.anonymous,now,now,now))
            except sqlite3.IntegrityError:
                raise HTTPException(409, '已有评价任务，请核对结果后再处理') from None
        return {'queued': True}

    return routes
