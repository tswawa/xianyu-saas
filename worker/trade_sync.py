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
SYNC_INTERVAL = 900
PROTECTED_ERRORS = {'risk_control', 'session_expired', 'verification_required', 'account_restricted'}
PROTECTED_BACKOFF = 1800
METRIC_BACKOFF = 1800


def database(agent):
    ref = hashlib.sha256(str(agent.myid).encode()).hexdigest()[:16]
    root = Path(agent.state_dir)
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
    facts = {**(dict(old) if old else {}), **changes}
    signals = {facts.get('order_permission'), facts.get('rating_permission')} - {None}
    if facts.get('seller_rating') == 'rated' or 'rated' in signals:
        changes['seller_rating'] = 'rated'
    elif 'ineligible' in signals:
        changes['seller_rating'] = 'ineligible'
    elif (signals == {'eligible'} and facts.get('state') == 'completed' and facts.get('refund') == 'none'
          and (source == 'ratings' or facts.get('ratings_at'))):
        changes['seller_rating'] = 'eligible'
    else:
        changes['seller_rating'] = 'unknown'
    changes[STAMPS[source]] = now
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


def schedule(db, now):
    with db:
        db.execute('BEGIN IMMEDIATE')
        prefs = db.execute('SELECT * FROM preferences WHERE id=1').fetchone()
        if prefs['auto_sync']:
            # Traffic is best-effort on explicit /sync. Never keep retrying the analytics endpoint on a timer.
            db.execute("""UPDATE streams SET requested=?,status='queued',automatic=1
                        WHERE source IN ('orders','ratings','refunds') AND requested=0 AND retry_at<=?
                        AND COALESCE(last_success,0)<=? AND status NOT IN ('unsupported','forbidden')""",
                       (now,now,now-SYNC_INTERVAL))
        if prefs['mode'] != 'off' and prefs['enabled_at'] and prefs['auto_sync']:
            db.execute('''INSERT OR IGNORE INTO rating_jobs
                (order_id,origin,status,text,level,anonymous,revision,created_at,due_at,updated_at)
                SELECT order_id,'auto','pending',?,?,?,?,?,completed_at+?,? FROM trades
                WHERE state='completed' AND seller_rating='eligible' AND refund='none'
                AND completed_at>=? AND completed_at<=? AND orders_at>=? AND ratings_at>=?
                AND (?!='buyer_first' OR buyer_rated=1)
                AND NOT EXISTS(SELECT 1 FROM rating_jobs j WHERE j.order_id=trades.order_id)
                ORDER BY completed_at LIMIT 50''',
                (prefs['text'],prefs['level'],prefs['anonymous'],prefs['revision'],now,prefs['delay']*60,now,
                 prefs['enabled_at'],now,now-1800,now-1800,prefs['mode']))


async def execute_rating(agent, db, job):
    oid = job['order_id']
    # Independent, fresh seller-side checks. Reject missing or ambiguous facts.
    target = await agent._call_xianyu_api(seller_reader.read_rating_target, agent.xianyu, oid, fatal_auth=False)
    with db:
        db.execute('BEGIN IMMEDIATE')
        prefs = db.execute('SELECT * FROM preferences').fetchone()
        stored = db.execute('SELECT * FROM trades WHERE order_id=?', (oid,)).fetchone()
        now = time.time()
        valid = (stored and target and target.get('order_id') == oid and target.get('state') == 'completed'
                 and stored['state'] == 'completed' and stored['seller_rating'] == 'eligible'
                 and stored['refund'] == 'none' and target.get('refund') == 'none'
                 and target.get('seller_rating') == 'eligible'
                 and stored['item_id'] and stored['buyer_id']
                 and all(stored[k] == target.get(k) for k in ('item_id','buyer_id')))
        if job['origin'] == 'auto':
            valid = (valid and prefs['auto_sync'] and prefs['enabled_at']
                     and prefs['revision'] == job['revision'] and prefs['mode'] != 'off'
                     and target.get('completed_at') and target['completed_at'] == stored['completed_at']
                     and prefs['enabled_at'] <= target['completed_at'] <= now - prefs['delay'] * 60
                     and (prefs['mode'] != 'buyer_first' or target.get('buyer_rated') is True))
        if not valid:
            db.execute("UPDATE rating_jobs SET status='skipped',reason='not_eligible',updated_at=? WHERE order_id=? AND status='pending' AND created_at=?",
                       (now,oid,job['created_at']))
            return
        # Persist the claim before submitting. A crash must never cause an automatic replay.
        if not db.execute("UPDATE rating_jobs SET status='unknown',reason='unconfirmed',updated_at=? WHERE order_id=? AND status='pending' AND created_at=?",
                          (now,oid,job['created_at'])).rowcount:
            return
    try:
        result = await agent._call_xianyu_api(seller_reader.submit_rating, agent.xianyu, oid, job['level'],
                                               job['text'], bool(job['anonymous']), fatal_auth=False)
    except NotImplementedError:
        result = 'rejected'
    with db:
        if result == 'confirmed':
            db.execute("UPDATE trades SET seller_rating='rated',ratings_at=?,observed_at=? WHERE order_id=?", (now,now,oid))
        if result in ('confirmed','rejected'):
            db.execute("UPDATE rating_jobs SET status=?,reason='',updated_at=? WHERE order_id=?", (result,now,oid))
        else:
            db.execute("UPDATE streams SET requested=?,automatic=0 WHERE source='ratings'", (now,))


async def tick(agent, db):
    now = time.time()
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
            backoff = max(backoff, METRIC_BACKOFF)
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
