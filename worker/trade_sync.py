"""Low-priority, shop-local transaction mirror. Never invokes fulfillment."""
from __future__ import annotations

import asyncio
import hashlib
import re
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path

from loguru import logger

import seller_reader


METRIC_DAYS = {'metrics': 7, 'metrics1': 1, 'metrics30': 30}
STAMPS = {'orders': 'orders_at', 'ratings': 'ratings_at', 'refunds': 'refunds_at'}
FIELDS = {
    'orders': ('item_id', 'title', 'buyer_id', 'state', 'amount', 'quantity', 'created_at', 'completed_at'),
    'ratings': ('seller_rating', 'buyer_rated'),
    'refunds': ('refund', 'refund_amount'),
}
POLL_SECONDS = 8
DEFAULT_MINUTES = 5
RATING_FRESHNESS = 1800
PROTECTED_ERRORS = {'risk_control', 'session_expired', 'verification_required', 'account_restricted'}
PROTECTED_BACKOFF = 1800
METRIC_BACKOFF = 1800


def database(agent):
    seller = str(agent.myid)
    if not re.fullmatch('[0-9]{1,64}', seller):
        return None
    ref = hashlib.sha256(seller.encode()).hexdigest()[:16]
    root = Path(agent.state_dir)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
        raise OSError('invalid transaction directory')
    path = root / f'trades-{ref}.db'
    if not path.is_file():
        return None
    for candidate in (path, *(Path(str(path) + suffix) for suffix in ('-wal', '-shm', '-journal'))):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise OSError('invalid transaction file')
    db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=0.2)
    db.row_factory = sqlite3.Row
    if db.execute('PRAGMA user_version').fetchone()[0] != 1:
        db.close()
        return None
    return db


def save_fact(db, source, row, now):
    oid = row.get('order_id')
    if not isinstance(oid, str) or not re.fullmatch('[0-9]{1,64}', oid):
        raise ValueError('invalid order')
    old = db.execute('SELECT * FROM trades WHERE order_id=?', (oid,)).fetchone()
    if old and (old[STAMPS[source]] or 0) > now:
        return
    for key in ('buyer_id', 'item_id'):
        if old and old[key] and row.get(key) and old[key] != row[key]:
            raise ValueError('order conflict')
    changes = {k: row[k] for k in FIELDS[source] if row.get(k) is not None}
    if source == 'orders':
        # A Worker may start just before the consumer upgrades an existing v1 store.
        if row.get('paid_at') and (('paid_at' in old.keys()) if old else
                db.execute("SELECT 1 FROM pragma_table_info('trades') WHERE name='paid_at'").fetchone()):
            changes['paid_at'] = row['paid_at']
        # Incomplete source rows must not retain stale positive authorization.
        changes['order_permission'] = row.get('order_permission')
        changes.setdefault('state', 'unknown')
        if row.get('refund') in {'active', 'refunded'} and (not old or old['refund'] != 'refunded'):
            changes['refund'] = row['refund']
        elif row.get('refund') == 'none' and (not old or old['refund'] not in {'active','refunded'}):
            changes['refund'] = 'none'
        elif old and old['refund'] == 'none':
            changes['refund'] = 'unknown'
        if 'refund' in changes and (not old or changes['refund'] != old['refund']):
            changes['refund_changed_at'] = now
    else:
        for key in ('item_id', 'title', 'buyer_id', 'created_at', 'completed_at'):
            if row.get(key) and (not old or not old[key]):
                changes[key] = row[key]
        if source == 'ratings':
            if (not old or not old['orders_at']) and row.get('state'):
                changes['state'] = row['state']
            changes['rating_permission'] = None if row.get('permission_missing') else row.get('seller_rating', 'unknown')
            changes['buyer_rated'] = row.get('buyer_rated') if type(row.get('buyer_rated')) is bool else None
        if source == 'refunds':
            changes.setdefault('refund', 'unknown')
            if old and old['refund'] == 'refunded' and changes['refund'] != 'refunded':
                return
            if not old or changes['refund'] != old['refund']:
                changes['refund_changed_at'] = now
            if changes['refund'] != 'refunded':
                changes['refund_amount'] = None
    if source in ('orders', 'ratings') and row.get('level_selectable') is False:
        changes['order_permission' if source == 'orders' else 'rating_permission'] = 'ineligible'
    facts = {**(dict(old) if old else {}), **changes}
    signals = {facts.get('order_permission'), facts.get('rating_permission')} - {None}
    if (old and old['seller_rating'] == 'rated') or facts.get('seller_rating') == 'rated' or 'rated' in signals:
        changes['seller_rating'] = 'rated'
    elif 'ineligible' in signals:
        changes['seller_rating'] = 'ineligible'
    elif (signals == {'eligible'} and facts.get('state') == 'completed' and facts.get('refund') == 'none'
          and (source == 'ratings' or facts.get('ratings_at'))):
        changes['seller_rating'] = 'eligible'
    else:
        changes['seller_rating'] = 'unknown'
    changes[STAMPS[source]] = now
    # Only explicit, newer permission on the ratings list can reverse a
    # refusal. A generic RATE button on the order list is insufficient.
    if changes['seller_rating'] != 'rated':
        refusal = db.execute("""SELECT reason, updated_at FROM rating_jobs
            WHERE order_id=? AND status='rejected'""", (oid,)).fetchone()
        if refusal:
            fresh_permission = (facts.get('rating_permission') == 'eligible'
                                and (changes.get('ratings_at', facts.get('ratings_at')) or 0) > refusal['updated_at'])
            if refusal['reason'] in ('rating_expired', 'already_rated') or (
                    refusal['reason'] == 'rating_not_allowed' and not fresh_permission):
                changes['seller_rating'] = 'ineligible'
    changes['observed_at'] = max(now, old['observed_at'] if old else now)
    db.execute('INSERT OR IGNORE INTO trades(order_id,observed_at) VALUES(?,?)', (oid, now))
    columns = ','.join(k + '=?' for k in changes)
    db.execute(f'UPDATE trades SET {columns} WHERE order_id=?', (*changes.values(), oid))
    if changes.get('seller_rating') == 'rated':
        db.execute("UPDATE rating_jobs SET status='confirmed',reason='',updated_at=? WHERE order_id=? AND status!='confirmed'", (now,oid))


def save_page(db, source, batch, now, *, requested=None):
    with db:
        db.execute('BEGIN IMMEDIATE')
        stream = db.execute('SELECT * FROM streams WHERE source=?', (source,)).fetchone()
        if requested is not None and stream['requested'] != requested:
            return  # Cancelled while the platform was responding.
        if source in METRIC_DAYS:
            db.execute('INSERT OR REPLACE INTO traffic(days,views,exposures,observed_at) VALUES(?,?,?,?)',
                       (METRIC_DAYS[source], batch['views'], batch['exposures'], now))
            batch = {'items': [], 'next_page': False}
        rows = batch['items']
        if not isinstance(rows, list) or type(batch.get('next_page')) is not bool:
            raise ValueError('invalid transaction page')
        for row in rows:
            save_fact(db, source, row, now)
        more = batch['next_page']
        if more and (not rows or stream['page'] >= 10000):
            raise ValueError('invalid transaction cursor')
        cycle = stream['cycle'] if stream['page'] > 1 else now
        db.execute('''UPDATE streams SET status=?,message='',last_success=?,page=?,seen=?,total=?,
                      requested=?,retry_at=?,cycle=? WHERE source=?''', (
            'partial' if more else 'ok',now,stream['page'] + 1 if more else 1,
            (stream['seen'] if stream['page'] > 1 else 0) + len(rows),batch.get('total_count'),
            now if more else 0, now + (POLL_SECONDS if more else 60),cycle,source))


def interval_seconds(db):
    # The standalone Worker can encounter v1 databases before JobConsumer's first pass.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_schedule'").fetchone():
        row = db.execute('SELECT interval_minutes,revision FROM sync_schedule WHERE id=1').fetchone()
        # A saved 15-minute interval has a positive revision. Before the
        # consumer migrates an untouched store, use the new default here too.
        if row and (row[0], row[1]) != (15, 0) and type(row[0]) is int and 5 <= row[0] <= 1440:
            return row[0] * 60
    return DEFAULT_MINUTES * 60


def rating_enabled(prefs):
    # The legacy bit is an additional consent guard, never a switch for reads.
    return (prefs['auto_sync'] == 1 and bool(prefs['enabled_at']) and prefs['mode'] in ('completed', 'buyer_first')
            and bool((prefs['text'] or '').strip()))


def schedule(db, now):
    # A partial page also advances last_success. Resume its cursor after
    # retry_at; the shop interval gates only the start of a new cycle.
    due = """WHERE requested=0 AND retry_at<=? AND (page>1 OR last_success IS NULL OR last_success<=?)
                    AND status NOT IN ('unsupported','forbidden') AND (
                        source IN ('orders','ratings','refunds') OR
                        (source IN ('metrics','metrics1','metrics30') AND NOT EXISTS (
                            SELECT 1 FROM streams m WHERE m.source IN ('metrics','metrics1','metrics30')
                            AND m.status IN ('unsupported','forbidden'))))"""
    eligible = '''FROM trades
                WHERE state='completed' AND seller_rating='eligible' AND refund='none'
                AND completed_at>=? AND completed_at<=? AND orders_at>=? AND ratings_at>=?
                AND (?!='buyer_first' OR buyer_rated=1)
                AND NOT EXISTS(SELECT 1 FROM rating_jobs j WHERE j.order_id=trades.order_id)
                '''

    def rating_args(prefs):
        return (prefs['enabled_at'], now, now-RATING_FRESHNESS, now-RATING_FRESHNESS, prefs['mode'])

    # Idle polls should not take the shop's writer lock. Recheck the interval
    # and rating consent under that lock before actually queuing work.
    streams_due = db.execute('SELECT 1 FROM streams ' + due, (now, now-interval_seconds(db))).fetchone()
    if not streams_due:
        prefs = db.execute('SELECT * FROM preferences WHERE id=1').fetchone()
        if not rating_enabled(prefs) or not db.execute('SELECT 1 ' + eligible + ' LIMIT 1', rating_args(prefs)).fetchone():
            return
    with db:
        db.execute('BEGIN IMMEDIATE')
        if streams_due:
            db.execute("UPDATE streams SET requested=?,status='queued',automatic=1 " + due,
                       (now, now, now-interval_seconds(db)))
        prefs = db.execute('SELECT * FROM preferences WHERE id=1').fetchone()
        if rating_enabled(prefs):
            db.execute('''INSERT OR IGNORE INTO rating_jobs
                (order_id,origin,status,text,level,anonymous,revision,created_at,due_at,updated_at)
                SELECT order_id,'auto','pending',?,?,?,?,?,completed_at+?,? ''' + eligible + ' ORDER BY completed_at LIMIT 50',
                (prefs['text'],prefs['level'],prefs['anonymous'],prefs['revision'],now,prefs['delay']*60,now,
                 *rating_args(prefs)))


async def execute_rating(agent, db, job):
    oid = job['order_id']
    # Never catch up old pending writes on restart. A deliberate delay is measured
    # from the due time, not from creation; every submission still needs a live pair.
    expires = max(job['created_at'], job['due_at']) + RATING_FRESHNESS
    target = None
    if time.time() <= expires:
        target = await agent._call_xianyu_api(seller_reader.read_rating_target, agent.xianyu, oid, fatal_auth=False)
    with db:
        db.execute('BEGIN IMMEDIATE')
        prefs = db.execute('SELECT * FROM preferences').fetchone()
        stored = db.execute('SELECT * FROM trades WHERE order_id=?', (oid,)).fetchone()
        now = time.time()
        valid = (job['origin'] in ('manual', 'auto') and now <= expires
                 and stored and target and target.get('order_id') == oid and target.get('state') == 'completed'
                 and stored['state'] == 'completed' and stored['seller_rating'] == 'eligible'
                 and stored['refund'] == 'none' and target.get('refund') == 'none'
                 and target.get('seller_rating') == 'eligible' and target.get('level_selectable') is True
                 and stored['item_id'] and stored['buyer_id']
                 and all(stored[k] == target.get(k) for k in ('item_id','buyer_id')))
        if job['origin'] == 'auto':
            valid = (valid and rating_enabled(prefs) and job['created_at'] >= prefs['enabled_at']
                     and prefs['revision'] == job['revision']
                     and target.get('completed_at') and target['completed_at'] == stored['completed_at']
                     and prefs['enabled_at'] <= target['completed_at'] <= now - prefs['delay'] * 60
                     and (prefs['mode'] != 'buyer_first' or target.get('buyer_rated') is True))
        if not valid:
            reason = 'level_unavailable' if target and target.get('level_selectable') is False else 'not_eligible'
            db.execute("UPDATE rating_jobs SET status='skipped',reason=?,updated_at=? WHERE order_id=? AND status='pending' AND created_at=?",
                       (reason,now,oid,job['created_at']))
            return
        # Persist the claim before submitting. A crash must never cause an automatic replay.
        if not db.execute("UPDATE rating_jobs SET status='unknown',reason='unconfirmed',updated_at=? WHERE order_id=? AND status='pending' AND created_at=?",
                          (now,oid,job['created_at'])).rowcount:
            return
    try:
        result = await agent._call_xianyu_api(seller_reader.submit_rating, agent.xianyu, oid, job['level'],
                                               job['text'], bool(job['anonymous']), fatal_auth=False)
    except NotImplementedError:
        result = seller_reader.RatingResult('rejected', 'rating_not_allowed')
    with db:
        now = time.time()
        if result.status in ('confirmed','rejected'):
            updated = db.execute("""UPDATE rating_jobs SET status=?,reason=?,updated_at=?
                WHERE order_id=? AND status='unknown' AND created_at=?""",
                (result.status, result.reason, now, oid, job['created_at']))
            if not updated.rowcount:
                return
            if result.status == 'confirmed':
                db.execute("UPDATE trades SET seller_rating='rated',ratings_at=?,observed_at=? WHERE order_id=?", (now,now,oid))
                return
            if result.reason in ('rating_expired', 'already_rated', 'rating_not_allowed'):
                db.execute("UPDATE trades SET seller_rating='ineligible',observed_at=? WHERE order_id=? AND seller_rating!='rated'", (now,oid))
        # Unknown or refused: recheck only by reading, honoring the existing cooldown.
        db.execute("UPDATE streams SET requested=?,automatic=0 WHERE source='ratings' AND requested=0", (now,))


async def tick(agent, db):
    now = time.time()
    hint = getattr(agent, '_order_refresh_requested', None)
    if isinstance(hint, (int, float)) and hint > 0:
        # A payment hint only accelerates the usual seller read. Never jump
        # over an active page, the stream cooldown, or a permission refusal.
        stream = db.execute("SELECT * FROM streams WHERE source='orders'").fetchone()
        if (stream['last_success'] or 0) >= hint or now - hint > 300:
            agent._order_refresh_requested = None
        elif (not stream['requested'] and stream['retry_at'] <= now and stream['page'] == 1
              and stream['status'] not in ('unsupported','forbidden')):
            with db:
                db.execute("""UPDATE streams SET requested=?,status='queued',automatic=1 WHERE source='orders'
                    AND requested=0 AND retry_at<=? AND page=1 AND status NOT IN ('unsupported','forbidden')""", (now,now))
            agent._order_refresh_requested = None
    schedule(db, now)
    # Older analytics requests must not get ahead of transaction pages. Keep round-robin within trades.
    stream = db.execute('''SELECT * FROM streams WHERE requested>0 AND retry_at<=?
                           ORDER BY source IN ('orders','ratings','refunds') DESC, requested,
                           CASE source WHEN 'orders' THEN 0 WHEN 'ratings' THEN 1
                           WHEN 'refunds' THEN 2 ELSE 3 END, source LIMIT 1''', (now,)).fetchone()
    job = db.execute("SELECT * FROM rating_jobs WHERE status='pending' AND due_at<=? ORDER BY due_at LIMIT 1", (now,)).fetchone()
    if job and (not stream or not getattr(agent, '_trade_last_rating', False)):
        agent._trade_last_rating = True
        try:
            await execute_rating(agent, db, job)
        except Exception:
            # Persisted unknown means the write may have reached the platform. Only recheck by reading.
            with db:
                db.execute("UPDATE rating_jobs SET status='skipped',reason='check_failed',updated_at=? WHERE order_id=? AND status='pending' AND created_at=?",
                           (now,job['order_id'],job['created_at']))
                db.execute("UPDATE streams SET requested=?,automatic=0 WHERE source='ratings' AND requested=0", (now,))
            raise
        return
    if not stream:
        return
    agent._trade_last_rating = False
    name = stream['source']
    try:
        reader = seller_reader.read_metrics if name in METRIC_DAYS else getattr(seller_reader, 'read_' + name)
        args = (METRIC_DAYS[name],) if name in METRIC_DAYS else (stream['page'], 30)
        batch = await agent._call_xianyu_api(reader, agent.xianyu, *args, fatal_auth=False)
        save_page(db, name, batch, now, requested=stream['requested'])
    except Exception as exc:
        code = getattr(exc, 'code', '')
        status = 'unsupported' if isinstance(exc, NotImplementedError) else 'unavailable'
        if code in {'forbidden','permission_denied','account_restricted'}:
            status = 'forbidden'
        protected = code in PROTECTED_ERRORS
        backoff = PROTECTED_BACKOFF if protected else 180
        if name in METRIC_DAYS:
            backoff = max(backoff, METRIC_BACKOFF, interval_seconds(db))
        retry_at = time.time() + backoff
        with db:
            failed = db.execute('UPDATE streams SET requested=0,status=?,retry_at=?,message=? WHERE source=? AND requested=?',
                                (status,retry_at,'读取失败' if status == 'unavailable' else '',name,stream['requested']))
            if failed.rowcount and name in METRIC_DAYS:
                # All three periods use one endpoint. End queued siblings and cool down the whole group,
                # keeping successful results and respecting any longer cooldown already in effect.
                db.execute("""UPDATE streams SET retry_at=MAX(retry_at,?),requested=0,
                    status=CASE WHEN requested>0 THEN ? ELSE status END
                    WHERE source IN ('metrics','metrics1','metrics30')""", (retry_at,status))
        if name in METRIC_DAYS and not protected:
            logger.warning('流量读取暂停，交易同步继续 error={}', type(exc).__name__)
            return
        raise


async def run(agent):
    while True:
        await asyncio.sleep(POLL_SECONDS)
        if not agent.connection_ready.is_set() or agent.authentication_failure_code or agent.token_circuit_open:
            continue
        try:
            db = database(agent)
            if db is not None:
                with closing(db):
                    await tick(agent, db)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            protected = getattr(exc, 'code', '') in PROTECTED_ERRORS
            logger.warning('交易同步暂停，本轮未完成 error={}', type(exc).__name__)
            await asyncio.sleep(PROTECTED_BACKOFF if protected else 45)
