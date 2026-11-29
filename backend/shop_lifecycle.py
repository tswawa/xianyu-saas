"""Persist confirmed Worker time and successful authorization generations per shop.

Resource reads remain read-only. A low-frequency local recorder and the
supervisor's stop hook checkpoint process lifetimes independently of the UI.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

from login_credentials import baseline_digest
from shop_resources import ProcReader
from shop_sync import account_ref, parse_cookie_header, ShopSyncError


class LifecycleChanged(ValueError):
    pass


def authorization_identity(header, snapshot, now):
    if not header:
        return None
    _, values = parse_cookie_header(header)
    baseline = baseline_digest(header)
    previous_snapshot = (snapshot or "")
    marker = re.search(r"^# baseline-sha256=([a-f0-9]{64})$", previous_snapshot, re.MULTILINE)
    issued = re.search(r"^# authorized-at=([0-9.]+)$", previous_snapshot, re.MULTILINE)
    if previous_snapshot and (marker is None or marker.group(1) != baseline or issued is None):
        raise ValueError("authorization snapshot does not match baseline")
    authorized_at = float(issued.group(1)) if issued else None
    if authorized_at is not None and (not math.isfinite(authorized_at) or not 0 < authorized_at <= now + 60):
        raise ValueError("invalid authorization timestamp")
    fingerprint = hashlib.sha256(json.dumps([baseline, authorized_at], separators=(",", ":")).encode()).hexdigest()
    return {"fingerprint": fingerprint, "authorized_at": authorized_at, "account_ref": account_ref(values)}


class ShopLifecycle:
    def __init__(self, db, *, clock=time.time):
        self.db, self.clock = db, clock
        with self._transaction():
            self.db.con.execute("""CREATE TABLE IF NOT EXISTS shop_runtime_lifetimes (
                user_id INTEGER NOT NULL, account_id INTEGER NOT NULL, process_key TEXT NOT NULL,
                max_uptime REAL NOT NULL, first_observed_at REAL NOT NULL, last_observed_at REAL NOT NULL,
                PRIMARY KEY(user_id,account_id,process_key))""")
            self.db.con.execute("""CREATE TABLE IF NOT EXISTS shop_authorization_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, account_id INTEGER NOT NULL,
                account_ref TEXT NOT NULL, fingerprint TEXT NOT NULL, authorized_at REAL,
                historical INTEGER NOT NULL DEFAULT 0, recorded_at REAL NOT NULL,
                UNIQUE(user_id,account_id,fingerprint))""")
            self.db.con.execute("CREATE INDEX IF NOT EXISTS shop_auth_scope ON shop_authorization_history(user_id,account_id,id)")

    @contextmanager
    def _transaction(self):
        with self.db._lock:
            nested = self.db.con.in_transaction
            marker = "lifecycle_" + uuid.uuid4().hex
            self.db.con.execute("SAVEPOINT " + marker if nested else "BEGIN IMMEDIATE")
            try:
                yield
                self.db.con.execute("RELEASE SAVEPOINT " + marker) if nested else self.db.con.commit()
            except BaseException:
                if nested:
                    self.db.con.execute("ROLLBACK TO SAVEPOINT " + marker)
                    self.db.con.execute("RELEASE SAVEPOINT " + marker)
                else:
                    self.db.con.rollback()
                raise

    def _current(self, uid, account, *, ref=None):
        row = self.db.con.execute("SELECT * FROM shop_accounts WHERE user_id=? AND id=?", (int(uid), int(account["id"]))).fetchone()
        if (row is None or not row["enabled"] or row["account_key"] != account["account_key"]
                or int(row["generation"]) != int(account["generation"]) or (ref is not None and row["account_ref"] != ref)):
            raise LifecycleChanged("shop changed")
        return row

    def observe_runtime(self, uid, account, process_key, uptime):
        if not isinstance(process_key, str) or not re.fullmatch(r"[a-f0-9]{64}", process_key):
            raise ValueError("invalid process lifetime identity")
        if isinstance(uptime, bool) or not isinstance(uptime, (int, float)) or not math.isfinite(uptime) or not 0 <= uptime <= 10**10:
            raise ValueError("invalid process lifetime")
        now = self.clock()
        with self._transaction():
            self._current(uid, account)
            self.db.con.execute("""INSERT INTO shop_runtime_lifetimes
                (user_id,account_id,process_key,max_uptime,first_observed_at,last_observed_at) VALUES (?,?,?,?,?,?)
                ON CONFLICT(user_id,account_id,process_key) DO UPDATE SET
                max_uptime=MAX(shop_runtime_lifetimes.max_uptime,excluded.max_uptime),
                last_observed_at=MAX(shop_runtime_lifetimes.last_observed_at,excluded.last_observed_at)""",
                (int(uid), int(account["id"]), process_key, float(uptime), now, now))

    def _insert_authorization(self, uid, account, identity, historical):
        if identity["account_ref"] != account["account_ref"]:
            raise LifecycleChanged("authorization belongs to another shop")
        self.db.con.execute("""INSERT OR IGNORE INTO shop_authorization_history
            (user_id,account_id,account_ref,fingerprint,authorized_at,historical,recorded_at) VALUES (?,?,?,?,?,?,?)""",
            (int(uid), int(account["id"]), identity["account_ref"], identity["fingerprint"], identity["authorized_at"], int(historical), self.clock()))

    def _unchanged_unstamped_authorization(self, uid, account, identity, header):
        if identity["authorized_at"] is not None:
            return False
        latest = self.db.con.execute("SELECT fingerprint,authorized_at FROM shop_authorization_history WHERE user_id=? AND account_id=? ORDER BY id DESC LIMIT 1", (int(uid), int(account["id"]))).fetchone()
        if latest is None:
            return False
        candidate = hashlib.sha256(json.dumps([baseline_digest(header), latest["authorized_at"]], separators=(",", ":")).encode()).hexdigest()
        return candidate == latest["fingerprint"]

    def authorization_committed(self, uid, account, header, snapshot, previous_header="", previous_snapshot=""):
        """Called only after successful verified credential persistence, never on scans/renewal."""
        now = self.clock()
        current = authorization_identity(header, snapshot, now)
        if current is None:
            raise ValueError("missing committed authorization")
        prior = None
        if previous_header:
            try:
                prior = authorization_identity(previous_header, previous_snapshot, now)
            except (ValueError, ShopSyncError):
                try:
                    prior = authorization_identity(previous_header, "", now)
                except ShopSyncError:
                    prior = None
        with self._transaction():
            row = self._current(uid, account, ref=current["account_ref"])
            exists = self.db.con.execute("SELECT 1 FROM shop_authorization_history WHERE user_id=? AND account_id=?", (int(uid), int(account["id"]))).fetchone()
            if not exists and (prior is not None or account["account_ref"]):
                # Seed only the known pre-upgrade authorization. Older scans are
                # unknown, not silently relabelled as the shop's first login.
                if prior is None:
                    prior = {"fingerprint": hashlib.sha256(("legacy:" + current["account_ref"]).encode()).hexdigest(),
                             "authorized_at": None, "account_ref": current["account_ref"]}
                self._insert_authorization(uid, row, prior, True)
            if not self._unchanged_unstamped_authorization(uid, row, current, header):
                self._insert_authorization(uid, row, current, False)

    def observe_authorization(self, uid, account, header, snapshot):
        """Seed legacy state or recover an interrupted post-persistence checkpoint."""
        identity = authorization_identity(header, snapshot, self.clock())
        if identity is None:
            return
        with self._transaction():
            row = self._current(uid, account, ref=identity["account_ref"])
            existing = self.db.con.execute("SELECT COUNT(*) FROM shop_authorization_history WHERE user_id=? AND account_id=?", (int(uid), int(account["id"]))).fetchone()[0]
            if not self._unchanged_unstamped_authorization(uid, row, identity, header):
                self._insert_authorization(uid, row, identity, not existing)

    def projection(self, uid, account, *, process_key=None, uptime=None):
        """A safe, read-only projection; no identifiers or credential fingerprints leave here."""
        with self.db._lock:
            current = self.db.con.execute("SELECT account_key,generation FROM shop_accounts WHERE user_id=? AND id=?", (int(uid), int(account["id"]))).fetchone()
            if current is None or current["account_key"] != account["account_key"] or current["generation"] != account["generation"]:
                raise LifecycleChanged("shop changed")
            total = self.db.con.execute("SELECT COALESCE(SUM(max_uptime),0),MIN(first_observed_at),COUNT(*) FROM shop_runtime_lifetimes WHERE user_id=? AND account_id=?", (int(uid), int(account["id"]))).fetchone()
            known = self.db.con.execute("SELECT max_uptime FROM shop_runtime_lifetimes WHERE user_id=? AND account_id=? AND process_key=?", (int(uid), int(account["id"]), process_key)).fetchone() if process_key else None
            auth = self.db.con.execute("SELECT COUNT(*),MAX(historical),MIN(recorded_at) FROM shop_authorization_history WHERE user_id=? AND account_id=?", (int(uid), int(account["id"]))).fetchone()
            latest = self.db.con.execute("SELECT authorized_at FROM shop_authorization_history WHERE user_id=? AND account_id=? ORDER BY id DESC LIMIT 1", (int(uid), int(account["id"]))).fetchone()
        seconds = float(total[0])
        if process_key is not None and uptime is not None and math.isfinite(uptime) and uptime >= 0:
            seconds += max(0.0, uptime - (float(known[0]) if known else 0.0))
        started = latest[0] if latest else None
        return {"cumulative_uptime_seconds": round(seconds, 1) if total[2] or process_key else None,
                "runtime_tracked_since": total[1], "reauthorization_count": max(0, auth[0] - 1) if auth[0] else None,
                "authorization_history_complete": bool(auth[0] and not auth[1]), "authorization_tracked_since": auth[2],
                "authorized_at": started, "authorization_age_seconds": max(0.0, self.clock() - started) if started else None}


class LifecycleRecorder:
    INTERVAL = 30.0

    def __init__(self, store, process_snapshot, identity_validator, read_secret, *, reader=None, boot_id=None):
        self.store, self.db = store, store.db
        self.process_snapshot, self.identity_validator, self.read_secret = process_snapshot, identity_validator, read_secret
        self.reader = reader or ProcReader()
        self.boot_id = boot_id
        self._stop = threading.Event()
        self._thread = None

    def process_key(self, pid, identity):
        if self.boot_id is None and os.name == "nt":
            # Windows process identities already include absolute creation time.
            self.boot_id = "windows"
        if self.boot_id is None:
            value = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            if not re.fullmatch(r"[a-f0-9-]{36}", value):
                raise ValueError("invalid boot identity")
            self.boot_id = value
        return hashlib.sha256(f"{self.boot_id}:{pid}:{identity}".encode()).hexdigest()

    def checkpoint(self, uid, key):
        try:
            account = self.db.get_shop_account(uid, account_key=key)
            if account is None or not account["enabled"]:
                return
            first = self.process_snapshot(uid, key)
            pid = first.get("pid")
            if type(pid) is not int or pid <= 0 or not self.identity_validator(uid, pid, key):
                return
            identity = self.reader.identity(pid)
            sample = self.reader.read(pid)
            second = self.process_snapshot(uid, key)
            if (first != second or sample["identity"] != identity or self.reader.identity(pid) != identity
                    or not self.identity_validator(uid, pid, key)):
                return
            self.store.observe_runtime(uid, account, self.process_key(pid, identity), sample["uptime_seconds"])
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
            # Metrics cannot prevent a credential swap, shutdown or access revocation.
            return

    def public_projection(self, uid, account, resource, sample):
        token = self.process_key(sample["pid"], sample["identity"]) if sample else None
        return self.store.projection(uid, account, process_key=token, uptime=resource.get("uptime_seconds") if sample else None)

    def run_once(self):
        with self.db._lock:
            rows = self.db.con.execute("SELECT * FROM shop_accounts WHERE enabled=1 ORDER BY user_id,id").fetchall()
        for account in rows:
            if self._stop.is_set():
                break
            uid, key = int(account["user_id"]), str(account["account_key"])
            try:
                lease_key = f"shop-connect:{uid}:{int(account['id'])}"
                lease = self.db.get_control_lease(lease_key)
                if not lease or float(lease["lease_until"] or 0) <= self.store.clock():
                    header = self.read_secret(uid, "cookies.txt", key)
                    snapshot = self.read_secret(uid, "passport_cookies.lwp", key)
                    lease = self.db.get_control_lease(lease_key)
                    if ((not lease or float(lease["lease_until"] or 0) <= self.store.clock())
                            and header == self.read_secret(uid, "cookies.txt", key)
                            and snapshot == self.read_secret(uid, "passport_cookies.lwp", key)):
                        self.store.observe_authorization(uid, account, header, snapshot)
            except (OSError, ValueError, TypeError, ShopSyncError, sqlite3.Error):
                pass
            self.checkpoint(uid, key)

    def _run(self):
        while not self._stop.wait(self.INTERVAL):
            try:
                self.run_once()
            except (OSError, ValueError, sqlite3.Error):
                pass

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self.run_once()
        self._thread = threading.Thread(target=self._run, daemon=True, name="shop-lifecycle-recorder")
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
