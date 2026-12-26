"""Shop-wide read cadence and the seller-bound SQLite store shared with the Worker."""
from __future__ import annotations

import re
import sqlite3
import stat
from contextlib import closing, contextmanager

import shop_sync
from account_storage import AccountStorage, AccountStorageError, _ensure_no_symlink_components


DEFAULT_MINUTES = 5
MIN_MINUTES = 5
MAX_MINUTES = 1440

# Revision zero identifies the untouched default in older stores.
# Never rewrite preferences.auto_sync: it is part of the legacy rating consent.
SCHEDULE_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS sync_schedule (
 id INTEGER PRIMARY KEY CHECK(id=1),
 interval_minutes INTEGER NOT NULL CHECK(typeof(interval_minutes)='integer' AND interval_minutes BETWEEN 5 AND 1440),
 revision INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO sync_schedule(id,interval_minutes) VALUES(1,{DEFAULT_MINUTES});
"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
 order_id TEXT PRIMARY KEY, item_id TEXT, title TEXT, buyer_id TEXT,
 state TEXT NOT NULL DEFAULT 'unknown', amount TEXT, quantity INTEGER,
 created_at REAL, paid_at REAL, completed_at REAL, orders_at REAL,
 seller_rating TEXT NOT NULL DEFAULT 'unknown', buyer_rated INTEGER, ratings_at REAL,
 order_permission TEXT, rating_permission TEXT,
 refund TEXT NOT NULL DEFAULT 'unknown', refund_amount TEXT, refunds_at REAL, refund_changed_at REAL,
 observed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS trade_created ON trades(created_at);
CREATE INDEX IF NOT EXISTS trade_paid ON trades(paid_at);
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
""" + SCHEDULE_SCHEMA


def _file(storage, uid, key, name):
    path = storage.account_dir(uid, key) / name
    _ensure_no_symlink_components(path, storage.root)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise AccountStorageError('unsafe shop file')
    return path


def verified_ref(storage, uid, key):
    # load_verified_snapshot checks the current cookie, not just a saved account row.
    if storage.root != AccountStorage(shop_sync.TENANTS_ROOT).root:
        return None
    for name in ('cookies.txt', shop_sync.SNAPSHOT_NAME):
        if _file(storage, uid, key, name) is None:
            return None
    snapshot = shop_sync.load_verified_snapshot(uid, key)
    return snapshot['account_ref'] if snapshot else None


def _has_schedule(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_schedule'").fetchone() is not None


@contextmanager
def connection(storage, uid, key, ref, *, write=False, timeout=2):
    """Callers must supply the verified seller ref. Never create a file on a read."""
    if not isinstance(ref, str) or not re.fullmatch('[0-9a-f]{16}', ref):
        raise AccountStorageError('invalid shop identity')
    name = f'trades-{ref}.db'
    path = _file(storage, uid, key, name)
    if path is None and not write:
        yield None
        return
    for suffix in ('-wal', '-shm', '-journal'):
        _file(storage, uid, key, name + suffix)
    if path is None:
        try:
            storage.create_text(uid, key, name, '')
        except FileExistsError:
            pass
        path = _file(storage, uid, key, name)
        if path is None:
            raise AccountStorageError('missing shop store')
    uri = path.as_uri() + ('?mode=rw' if write else '?mode=ro')
    with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as db:
        db.row_factory = sqlite3.Row
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if write and version == 0:
            db.executescript('BEGIN IMMEDIATE;\n' + SCHEMA + '\nCOMMIT;')
        elif version != 1:
            raise AccountStorageError('unsupported shop store')
        elif write and not _has_schedule(db):
            db.executescript('BEGIN IMMEDIATE;\n' + SCHEDULE_SCHEMA + '\nCOMMIT;')
        elif write and db.execute('SELECT 1 FROM sync_schedule WHERE id=1 AND revision=0 AND interval_minutes=15').fetchone():
            # Only bootstrap/writes migrate the old default. Recheck under the
            # write lock so a concurrent manual save always wins.
            with db:
                db.execute('UPDATE sync_schedule SET interval_minutes=? WHERE id=1 AND revision=0 AND interval_minutes=15',
                           (DEFAULT_MINUTES,))
        if write and not db.execute("SELECT 1 FROM pragma_table_info('trades') WHERE name='paid_at'").fetchone():
            # Upgrade a v1 store on its next regular bootstrap. Never derive
            # a payment timestamp from the time of the sync itself.
            with db:
                db.execute('BEGIN IMMEDIATE')
                if not db.execute("SELECT 1 FROM pragma_table_info('trades') WHERE name='paid_at'").fetchone():
                    db.execute('ALTER TABLE trades ADD COLUMN paid_at REAL')
                    db.execute('CREATE INDEX IF NOT EXISTS trade_created ON trades(created_at)')
                    db.execute('CREATE INDEX IF NOT EXISTS trade_paid ON trades(paid_at)')
        if not write:
            db.execute('PRAGMA query_only=ON')
        yield db


def schedule_settings(db):
    if db is not None and _has_schedule(db):
        row = db.execute('SELECT interval_minutes,revision FROM sync_schedule WHERE id=1').fetchone()
        if row and (row[0], row[1]) != (15, 0) and type(row[0]) is int and MIN_MINUTES <= row[0] <= MAX_MINUTES:
            return {'interval_minutes': row[0], 'interval_revision': row[1]}
    return {'interval_minutes': DEFAULT_MINUTES, 'interval_revision': 0}


def interval_minutes(storage, uid, key, account_ref) -> int:
    """Read the current shop's interval without making any directories or migrations."""
    try:
        with connection(storage, uid, key, account_ref, timeout=0.2) as db:
            return schedule_settings(db)['interval_minutes']
    except (AccountStorageError, OSError, sqlite3.Error):
        return DEFAULT_MINUTES


def ensure_trade_store(uid, key, account_ref) -> bool:
    """JobConsumer bootstrap for running shops, including those never visited in the UI."""
    storage = AccountStorage(shop_sync.TENANTS_ROOT)
    if not account_ref or verified_ref(storage, uid, key) != account_ref:
        return False
    with connection(storage, uid, key, account_ref, write=True):
        return True
