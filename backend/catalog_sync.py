"""Idle work for the durable shop_sync lane. No queue history per timer tick.

The verified account's last_sync_at is the watermark for both timers and
worker hints. Shop ownership and retry deadlines survive consumer restarts.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import time

import sync_schedule
from access import has_permission
from account_storage import _ensure_no_symlink_components
from shop_sync import (
    PERSISTED_SYNC_CODES, SYNC_COOLDOWN_SECONDS, SYNC_MAX_SECONDS, ShopSyncError,
    account_ref, load_sync_state, parse_cookie_header,
)
from shop_sync_service import ShopConnectionCoordinator, ShopSyncPersistenceError


POLL_SECONDS = 4.0
EVENT_COOLDOWN = max(60, SYNC_COOLDOWN_SECONDS)
FAILURE_BACKOFF = 300
AUTH_BACKOFF = 1800
_LOG = logging.getLogger(__name__)

_RUNNING = """
    SELECT a.*, u.expires_at, w.generation AS worker_generation,
           COALESCE(c.cooldown_until, 0) AS catalog_until
    FROM worker_runtimes w
    JOIN shop_accounts a ON a.user_id = w.user_id AND a.id = w.account_id
    JOIN users u ON u.id = a.user_id
    LEFT JOIN control_leases c ON c.resource_key = 'catalog-sync:' || a.user_id || ':' || a.id
    WHERE w.desired_state = 'running' AND w.state = 'running'
      AND u.disabled_at IS NULL AND a.enabled = 1 AND a.platform = 'xianyu'
      AND a.status = 'ready' AND a.last_error_code = ''
"""


def _small_json(storage, uid, key, name, limit):
    # Do not create account directories or read unbounded worker input.
    path = storage.account_dir(uid, key) / name
    _ensure_no_symlink_components(path, storage.root)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
        raise ValueError("invalid worker state")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    value = json.loads(raw.decode("utf-8")) if raw else {}
    if not isinstance(value, dict) or len(raw) > limit:
        raise ValueError("invalid worker state")
    return value


def _requested(storage, row, last, now):
    try:
        hint = _small_json(storage, row["user_id"], row["account_key"], "catalog_refresh.json", 512)
    except (OSError, ValueError, RecursionError):
        return False
    return (set(hint) == {"version", "account_ref", "requested_at"}
            and type(hint["version"]) is int and hint["version"] == 1
            and hint["account_ref"] == row["account_ref"]
            and type(hint["requested_at"]) in (int, float)
            and last < hint["requested_at"] <= now)


def _authorized(row):
    return (row is not None and isinstance(row["account_ref"], str)
            and re.fullmatch(r"[0-9a-f]{16}", row["account_ref"])
            and has_permission(row, "shop.configure"))


class CatalogSyncScheduler:
    def __init__(self, db, storage, load_snapshot, sync_saved, paused):
        self.db = db
        self.storage = storage
        self.load_snapshot = load_snapshot
        self.sync_saved = sync_saved
        self.paused = paused
        self.coordinator = ShopConnectionCoordinator(db)
        self._trade_checks = {}

    def _current(self, row):
        with self.db._lock:
            current = self.db.con.execute(_RUNNING + " AND a.id = ?", (row["id"],)).fetchone()
        if (self.paused() or not _authorized(current) or any(
            current[field] != row[field] for field in
            ("user_id", "account_key", "generation", "account_ref", "worker_generation")
        )):
            raise ShopSyncPersistenceError("店铺自动同步已暂停")
        return current

    def _verified(self, row):
        uid, key, ref = row["user_id"], row["account_key"], row["account_ref"]
        snapshot = self.load_snapshot(uid, key)
        if not snapshot or snapshot.get("account_ref") != ref:
            return False
        state = load_sync_state(uid, key)
        if state and (state["code"] != "verified" or state["account_ref"] not in ("", ref)):
            return False
        # Importing bot_manager would start its process reaper in the consumer.
        auth = _small_json(self.storage, uid, key, "auth_status.json", 4096)
        failure = auth.get("failure") or {}
        if not isinstance(failure, dict):
            return False
        code = failure.get("code") or auth.get("code")
        # Healthy Workers record the next normal token refresh here too.
        retrying = (auth.get('phase') == 'DEGRADED' or code not in (None, 'ok')
                    or (failure.get('class') or auth.get('failure_class')) not in (None, 'NONE'))
        return not (auth.get("needs_human") or auth.get("reauthorization_required")
                    or auth.get("phase") == "NEEDS_HUMAN" or code in PERSISTED_SYNC_CODES
                    or code == "session_expired"
                    or (retrying and float(failure.get("next_retry_at") or auth.get("next_retry_at") or 0) > time.time()))

    def _pending(self, row):
        # Also yield to a manual job arriving during the scan. A delayed
        # retry suppresses only its own shop, including the legacy default.
        with self.db._lock:
            return self.db.con.execute("""
                SELECT 1 FROM jobs WHERE status IN ('queued','running','retry') AND (
                    (kind = 'shop_sync' AND (status = 'running' OR available_at <= ?))
                    OR (user_id = ? AND account_id IN (?, ?)
                        AND (kind = 'shop_sync' OR (kind = 'shop_sync_replace' AND status != 'retry')))
                ) LIMIT 1
            """, (time.time(), row["user_id"], row["id"], 0 if row["account_key"] == "default" else row["id"])).fetchone()

    def _attempt(self, row):
        uid, key = row["user_id"], row["account_key"]
        try:
            lease = self.coordinator.acquire(
                uid, key, f"catalog:{os.getpid()}:{time.time_ns()}", SYNC_MAX_SECONDS + 120,
            )
        except (ShopSyncError, ShopSyncPersistenceError):
            # A QR login, shared risk circuit or existing sync owns priority.
            return False
        try:
            current = self._current(row)
            if (current["last_sync_at"] != row["last_sync_at"] or current["catalog_until"] > time.time()
                    or not self._verified(row) or self._pending(row)):
                return False
            header, cookies = parse_cookie_header(self.storage.read_text(uid, key, "cookies.txt"))
            if account_ref(cookies) != row["account_ref"]:
                return False
            delay = self._refresh(current, header, lease)
            # Publish the automatic-only throttle before releasing ownership.
            self.db.arm_control_lease_cooldown(f"catalog-sync:{uid}:{row['id']}", delay)
            return True
        except (OSError, RuntimeError, ValueError, TypeError, OverflowError):
            return False
        finally:
            self.coordinator.release(lease)

    def _refresh(self, row, header, lease):
        try:
            self.sync_saved(row, header, connection_lease=lease, refresh_guard=lambda: self._current(row))
            return EVENT_COOLDOWN
        except ShopSyncError as error:
            if error.code in {"sync_busy", "sync_cooldown", "risk_cooldown"}:
                return error.retry_after or SYNC_COOLDOWN_SECONDS
            delay = AUTH_BACKOFF if error.code in PERSISTED_SYNC_CODES else FAILURE_BACKOFF
            return max(delay, error.retry_after or 0)
        except (OSError, RuntimeError, ValueError, TypeError, OverflowError):
            return FAILURE_BACKOFF

    def run_due(self) -> bool:
        """Scan live shops, prioritizing hints; hand back the lane after one attempt."""
        if self.paused():
            return False
        with self.db._lock:
            rows = self.db.con.execute(_RUNNING + " ORDER BY a.last_sync_at, a.id").fetchall()
        now = time.time()
        self._trade_checks = {scope: until for scope, until in self._trade_checks.items() if until > now}
        urgent, periodic = [], []
        for row in rows:
            if self.paused():
                return False
            if not _authorized(row):
                continue
            uid, key, ref = row["user_id"], row["account_key"], row["account_ref"]
            try:
                scope = (uid, row["id"], row["generation"], ref)
                if scope not in self._trade_checks:
                    if not self._verified(row):
                        continue
                    self._current(row)
                    self._trade_checks[scope] = now + 60
                    try:
                        sync_schedule.ensure_trade_store(uid, key, ref)
                    except Exception:
                        _LOG.warning("catalog_sync: trade_store_unavailable")
                minutes = sync_schedule.interval_minutes(self.storage, uid, key, ref)
                if row["catalog_until"] > now:
                    continue
                last = float(row["last_sync_at"] or row["last_verified_at"] or 0)
                if _requested(self.storage, row, last, now):
                    urgent.append(row)
                elif now - last >= minutes * 60:
                    periodic.append(row)
            except (OSError, RuntimeError, ValueError, TypeError, OverflowError):
                continue
        for row in urgent + periodic:
            if self.paused():
                break
            if self._attempt(row):
                return True
        return False
