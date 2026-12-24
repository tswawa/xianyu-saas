#!/usr/bin/env python3
"""Offline contract: idle shop lane, durable cooldowns, and worker hints."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.cookiejar import Cookie
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
TEMP = tempfile.TemporaryDirectory(prefix="catalog-sync-")
os.environ.update(
    SAAS_DB=str(Path(TEMP.name) / "control.db"),
    SAAS_TENANTS_DIR=str(Path(TEMP.name) / "tenants"),
    SAAS_TESTING="0",  # Exercise the real persistent sync cooldown.
    SAAS_SHOP_SYNC_COOLDOWN_SECONDS="60",
)
sys.path.insert(0, str(ROOT / "backend"))

import shop_sync
import sync_schedule
from account_storage import AccountStorage
from db import DB
from job_consumer import CATALOG_POLL_SECONDS, JobConsumer
from login_credentials import export_snapshot
from shop_sync import ShopSyncError, account_ref, parse_cookie_header


def snapshot(header, title):
    _, cookies = parse_cookie_header(header)
    return {"version": 1, "account_ref": account_ref(cookies), "nickname": "测试店",
            "products": [{"id": cookies["unb"], "title": title}], "product_count": 1}


class CatalogContract(unittest.TestCase):
    def setUp(self):
        root = Path(TEMP.name) / self._testMethodName
        root.mkdir()
        self.enterContext(patch.object(shop_sync, "TENANTS_ROOT", str(root / "tenants")))
        self.enterContext(patch.object(shop_sync, "CIRCUIT_PATH", str(root / "circuit.json")))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("network forbidden")))
        self.clock = self.enterContext(patch("time.time", return_value=1_800_000_000.0))
        self.storage = AccountStorage(shop_sync.TENANTS_ROOT)
        self.db = DB(str(root / "control.db"))
        self.addCleanup(self.db.con.close)
        self.uid = self.db.create_user("catalog-owner", "password-123")
        self.calls, self.reserved = [], []
        self.paused = False
        self.on_request = None
        self.consumer = self.new_consumer()
        self.scan = self.consumer.catalog.run_due

    def new_consumer(self):
        def sync(header):
            self.calls.append(header)
            if self.on_request:
                self.on_request()
            return snapshot(header, "new")

        return JobConsumer(self.db, storage=self.storage, sync_func=sync,
                           reserve_sync_func=lambda *args: self.reserved.append(args),
                           maintenance_func=lambda: self.paused, poll_seconds=30)

    def shop(self, key="default", age=100, seller="101"):
        row = (self.db.ensure_default_shop_account(self.uid) if key == "default"
               else self.db.create_shop_account(self.uid, key))
        header = f"unb={seller}; _m_h5_tk=baseline_tail"
        self.storage.write_text(self.uid, key, "cookies.txt", header)
        data = snapshot(header, "old")
        shop_sync.save_snapshot(self.uid, data, key)
        shop_sync.save_sync_state(self.uid, "verified", account_ref_value=data["account_ref"], account_key=key)
        self.db.persist_worker_runtime(self.uid, row["id"], desired_state="running", state="running")
        return self.db.update_shop_account(self.uid, row["id"], status="ready", account_ref=data["account_ref"],
                                           last_sync_at=time.time() - age, last_verified_at=time.time() - age)

    def hint(self, row, **fields):
        payload = {"version": 1, "account_ref": row["account_ref"], "requested_at": time.time() - 0.5}
        return self.storage.write_text(self.uid, row["account_key"], "catalog_refresh.json", json.dumps(payload | fields))

    def test_hint_identity_coalescing_and_live_cookie(self):
        default = self.shop()
        second = self.shop("second", seller="202")
        for fields in ({"version": True}, {"version": 2}, {"item": "unexpected"},
                       {"account_ref": default["account_ref"]}, {"requested_at": second["last_sync_at"]},
                       {"requested_at": time.time() + 1}, {"requested_at": float("nan")}, {"requested_at": "123"}):
            self.hint(second, **fields)
            self.assertFalse(self.scan())
        for raw in ("{", "[1]", " " * 1000):
            self.storage.write_text(self.uid, "second", "catalog_refresh.json", raw)
            self.assertFalse(self.scan())
        baseline = self.storage.read_text(self.uid, "second", "cookies.txt")
        jar = [Cookie(0, name, value, None, False, ".goofish.com", True, True, "/", True,
                      False, None, True, None, None, {})
               for name, value in (("unb", "202"), ("_m_h5_tk", "renewed_tail"))]
        self.storage.write_text(self.uid, "second", "passport_cookies.lwp", export_snapshot(jar, baseline))
        path = self.hint(second)
        contents = path.read_bytes()
        self.assertEqual(self.consumer.run_once(), 0)
        self.assertFalse(self.calls)
        self.assertTrue(self.scan())
        self.assertEqual(self.reserved, [(self.uid, "second")])
        self.assertIn("renewed_tail", self.calls[0])
        self.assertEqual(self.storage.read_text(self.uid, "second", "cookies.txt"), baseline)
        self.assertEqual(shop_sync.load_verified_snapshot(self.uid, "default")["products"][0]["title"], "old")
        self.assertEqual(shop_sync.load_verified_snapshot(self.uid, "second")["products"][0]["title"], "new")
        self.clock.return_value += 61
        self.assertFalse(self.scan())  # same hint still on disk, even beyond cooldown
        self.assertEqual(path.read_bytes(), contents)
        self.assertEqual(self.db.con.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_periodic_settings_bootstrap_and_event_priority(self):
        first = self.shop(age=298)
        second = self.shop("second", age=299, seller="202")
        self.assertFalse(self.scan())
        for row in (first, second):
            with sync_schedule.connection(self.storage, self.uid, row["account_key"], row["account_ref"]) as store:
                self.assertEqual(sync_schedule.schedule_settings(store)["interval_minutes"], 5)
                self.assertEqual(store.execute("SELECT count(*) FROM rating_jobs").fetchone()[0], 0)
        with sync_schedule.connection(self.storage, self.uid, "second", second["account_ref"], write=True) as store:
            with store:
                store.execute("UPDATE sync_schedule SET interval_minutes=15,revision=1")
        self.clock.return_value += 1
        self.assertFalse(self.scan())  # saved 15-minute cadence takes precedence
        with sync_schedule.connection(self.storage, self.uid, "second", second["account_ref"], write=True) as store:
            with store:
                store.execute("UPDATE sync_schedule SET interval_minutes=5,revision=2")
        self.assertTrue(self.scan())  # settings take effect without restarting
        self.assertIn("unb=202", self.calls[-1])
        self.clock.return_value += 61
        self.hint(second)
        self.assertTrue(self.scan())  # urgent beats older periodic work
        self.assertIn("unb=202", self.calls[-1])
        self.assertTrue(self.scan())
        self.assertIn("unb=101", self.calls[-1])
        self.assertFalse(self.scan())

    def test_normal_token_refresh_is_not_a_failure_backoff(self):
        self.shop(age=901)
        auth = dict(phase='DEGRADED', code='network_error', failure_class='TRANSIENT', next_retry_at=time.time()+3600)
        self.storage.write_text(self.uid, 'default', 'auth_status.json', json.dumps(auth))
        self.assertFalse(self.scan())
        auth.update(phase='WS_REGISTERED', code='ok', failure_class='NONE')
        self.storage.write_text(self.uid, 'default', 'auth_status.json', json.dumps(auth))
        self.assertTrue(self.scan())
        self.assertEqual(len(self.calls), 1)

    def test_idle_cookie_failure_and_recovery_preserve_worker_login(self):
        row = self.shop(age=901)
        auth = json.dumps(dict(phase='WS_REGISTERED', code='ok', failure_class='NONE'))
        self.storage.write_text(self.uid, 'default', 'auth_status.json', auth)
        state = shop_sync.load_sync_state(self.uid)

        def expired():
            raise ShopSyncError('cookie_expired', 'expired')

        self.on_request = expired
        with patch('shop_sync_service.save_sync_state', wraps=shop_sync.save_sync_state) as save_state:
            self.assertTrue(self.scan())
            current = self.db.get_shop_account(self.uid, row['id'])
            self.assertEqual((current['status'], current['last_error_code'], current['last_sync_at']),
                             ('ready', '', row['last_sync_at']))
            self.on_request = None
            self.clock.return_value += 1799
            self.assertFalse(self.new_consumer().catalog.run_due())
            self.clock.return_value += 1
            self.assertTrue(self.scan())
            save_state.assert_not_called()
        current = self.db.get_shop_account(self.uid, row['id'])
        self.assertEqual(current['last_sync_at'], time.time())
        self.assertEqual(current['last_verified_at'], row['last_verified_at'])
        self.assertEqual(shop_sync.load_sync_state(self.uid), state)
        self.assertEqual(self.storage.read_text(self.uid, 'default', 'auth_status.json'), auth)

    def test_authority_and_generation(self):
        row = self.shop(age=901)
        aid = row["id"]
        self.paused = True
        self.assertFalse(self.scan())
        self.paused = False
        with patch("catalog_sync.has_permission", return_value=False):
            self.assertFalse(self.scan())
        with self.db.con:
            self.db.con.execute("UPDATE users SET disabled_at=? WHERE id=?", (time.time(), self.uid))
        self.assertFalse(self.scan())
        with self.db.con:
            self.db.con.execute("UPDATE users SET disabled_at=NULL WHERE id=?", (self.uid,))
        for desired, state in (("stopped", "running"), ("running", "waiting_login")):
            self.db.persist_worker_runtime(self.uid, aid, desired_state=desired, state=state)
            self.assertFalse(self.scan())
        self.db.persist_worker_runtime(self.uid, aid, desired_state="running", state="running")
        self.storage.write_text(self.uid, "default", "auth_status.json", '{"phase":"NEEDS_HUMAN"}')
        self.assertFalse(self.scan())
        self.storage.write_text(self.uid, "default", "auth_status.json", "{}")
        self.db.update_shop_account(self.uid, aid, account_ref="a" * 16)
        self.assertFalse(self.scan())
        self.db.update_shop_account(self.uid, aid, account_ref=row["account_ref"])
        original = self.storage.read_text(self.uid, "default", "shop_snapshot.json")
        self.storage.write_text(self.uid, "default", "shop_snapshot.json", "{}")
        self.assertFalse(self.scan())
        self.storage.write_text(self.uid, "default", "shop_snapshot.json", original)
        self.assertFalse(self.calls)
        self.on_request = lambda: self.db.disable_shop_account(self.uid, aid)
        self.scan()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.storage.read_text(self.uid, "default", "shop_snapshot.json"), original)
        self.assertFalse(self.db.get_shop_account(self.uid, aid)["enabled"])
        self.assertFalse(self.scan())

    def test_cooldowns_network_and_auth_backoff(self):
        row = self.shop()
        self.hint(row)
        key = f"{self.uid}:{row['id']}"
        self.db.arm_control_lease_cooldown("shop-sync:" + key, 60)
        self.assertFalse(self.scan())
        self.clock.return_value += 61
        self.db.acquire_control_lease("shop-connect:" + key, "qr", cooldown_seconds=0)
        self.assertFalse(self.scan())
        self.db.release_control_lease("shop-connect:" + key, "qr")
        circuit = Path(shop_sync.CIRCUIT_PATH)
        circuit.write_text(json.dumps({"until": time.time() + 600}), encoding="utf-8")
        self.assertFalse(self.scan())
        circuit.unlink()
        self.assertFalse(self.calls)
        before = self.storage.read_bytes(self.uid, "default", "shop_snapshot.json")
        with patch.object(sync_schedule, "ensure_trade_store", side_effect=OSError("private")) as init:
            self.scan = self.new_consumer().catalog.run_due
            def fail():
                raise ShopSyncError("network_error", "temporary")
            self.on_request = fail
            with self.assertLogs("catalog_sync", level="WARNING") as logs:
                self.assertTrue(self.scan())
                self.assertFalse(self.scan())
            self.assertNotIn("private", str(logs.output))
            init.assert_called_once_with(self.uid, "default", row["account_ref"])
        self.assertEqual(self.storage.read_bytes(self.uid, "default", "shop_snapshot.json"), before)
        self.assertEqual(shop_sync.load_sync_state(self.uid)["code"], "verified")
        current = self.db.get_shop_account(self.uid, row["id"])
        self.assertEqual((current["status"], current["last_sync_at"]), ("ready", row["last_sync_at"]))
        self.clock.return_value += 120
        self.hint(row)
        self.assertFalse(self.new_consumer().catalog.run_due())  # restart + new hint do not bypass backoff
        self.clock.return_value += 181
        self.on_request = None
        self.assertTrue(self.scan())
        self.clock.return_value += 2
        self.hint(row)
        self.assertFalse(self.scan())
        self.clock.return_value += 60
        def risk():
            raise ShopSyncError("verification_required", "challenge")
        self.on_request = risk
        self.assertTrue(self.scan())
        self.assertEqual(shop_sync.load_sync_state(self.uid)["code"], "verification_required")
        self.clock.return_value += 3600
        self.assertFalse(self.scan())
        self.assertEqual(len(self.calls), 3)
        self.assertIsNotNone(shop_sync.load_verified_snapshot(self.uid))

    def test_queue_priority_and_forever_startup(self):
        row = self.shop()
        self.hint(row)
        manual = self.db.enqueue_job(self.uid, "shop_sync", "manual", payload={"replace_cookie": False})
        self.assertFalse(self.scan())
        self.db.claim_job(manual["id"], "owner")
        self.assertFalse(self.scan())
        self.db.defer_job(manual["id"], "owner", 10)
        self.assertFalse(self.scan())
        self.assertFalse(self.calls)
        self.clock.return_value += 11
        second = self.shop("second", age=901, seller="202")
        self.assertTrue(3 <= CATALOG_POLL_SECONDS <= 5)
        thread = threading.Thread(target=self.consumer.run_forever, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while self.db.get_shop_account(self.uid, second["id"])["last_sync_at"] != time.time():
                self.assertLess(time.monotonic(), deadline, "idle lane did not catch up")
                time.sleep(0.02)
        finally:
            self.consumer.stop()
            thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.db.get_job(manual["id"])["status"], "completed")
        self.assertEqual([parse_cookie_header(h)[1]["unb"] for h in self.calls], ["101", "202"])
        self.assertEqual(self.db.con.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
        self.assertNotIn("app", sys.modules)
        self.assertNotIn("bot_manager", sys.modules)


if __name__ == "__main__":
    unittest.main()
