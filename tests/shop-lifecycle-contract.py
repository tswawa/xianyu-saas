"""Offline contracts for durable runtime accumulation and successful reauthorization counts."""
import copy
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from db import DB
from login_credentials import export_snapshot
from shop_lifecycle import LifecycleChanged, LifecycleRecorder, ShopLifecycle, authorization_identity
from shop_resources import ShopResources
from shop_sync import account_ref
from runtime_settings import RuntimeSettings


def cookie(marker="a", identity="123456"):
    return f"unb={identity}; _m_h5_tk=offline-{marker}_token; cookie2=offline"


def snapshot(header, at):
    return export_snapshot([], header, at)


class LifecycleContracts(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="shop-lifecycle-")
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "control.db"
        self.db = DB(str(self.path))
        self.addCleanup(self.db.con.close)
        with self.db._lock, self.db.con:
            for uid in [1, 2]:
                self.db.con.execute("INSERT INTO users(id,username,password_hash,created_at) VALUES (?,?,?,?)", (uid, "owner-" + str(uid), "offline", 1))
        self.account = self.db.ensure_default_shop_account(1)
        self.other = self.db.ensure_default_shop_account(2)
        self.db.update_shop_account(1, self.account["id"], account_ref=account_ref({"unb": "123456"}), status="ready")
        self.account = self.db.get_shop_account(1, account_id=self.account["id"])
        self.now = 10000.0
        self.store = ShopLifecycle(self.db, clock=lambda: self.now)
        self.key = hashlib.sha256(b"offline-process-a").hexdigest()
        self.key_b = hashlib.sha256(b"offline-process-b").hexdigest()

    def view(self, account=None, uid=1, **kwargs):
        return self.store.projection(uid, account or self.account, **kwargs)

    def test_same_process_uses_maximum_and_late_samples_do_not_double_count(self):
        for uptime in [100, 100, 105, 99, 110]:
            self.store.observe_runtime(1, self.account, self.key, uptime)
        self.assertEqual(self.view()["cumulative_uptime_seconds"], 110)
        self.store.observe_runtime(1, self.account, self.key_b, 5)
        self.store.observe_runtime(1, self.account, self.key, 109)
        self.assertEqual(self.view()["cumulative_uptime_seconds"], 115)

    def test_current_process_interpolates_only_confirmed_os_uptime(self):
        self.store.observe_runtime(1, self.account, self.key, 100)
        self.assertEqual(self.view(process_key=self.key, uptime=123)["cumulative_uptime_seconds"], 123)
        self.assertEqual(self.view(process_key=self.key_b, uptime=4)["cumulative_uptime_seconds"], 104)
        self.assertEqual(self.view()["cumulative_uptime_seconds"], 100)

    def test_stopped_time_is_not_counted_and_total_survives_db_restart(self):
        self.store.observe_runtime(1, self.account, self.key, 100)
        self.now += 86400
        self.assertEqual(self.view()["cumulative_uptime_seconds"], 100)
        reopened = DB(str(self.path))
        self.addCleanup(reopened.con.close)
        store = ShopLifecycle(reopened, clock=lambda: self.now)
        store.observe_runtime(1, self.account, self.key_b, 2)
        self.assertEqual(store.projection(1, self.account)["cumulative_uptime_seconds"], 102)

    def test_projection_is_read_only_and_never_exposes_process_or_credentials(self):
        self.store.observe_runtime(1, self.account, self.key, 100)
        self.store.observe_authorization(1, self.account, cookie(), snapshot(cookie(), 100))
        before = self.db.con.total_changes
        result = self.view(process_key=self.key, uptime=101)
        self.assertEqual(self.db.con.total_changes, before)
        self.assertNotIn(self.key, json.dumps(result))
        self.assertNotIn("fingerprint", json.dumps(result))
        self.assertNotIn("account_ref", json.dumps(result))
        self.assertNotIn("offline", json.dumps(result))

    def test_invalid_runtime_values_do_not_create_rows(self):
        for value in [-1, True, float("nan"), float("inf"), "2"]:
            with self.assertRaises(ValueError):
                self.store.observe_runtime(1, self.account, self.key, value)
        self.assertIsNone(self.view()["cumulative_uptime_seconds"])

    def test_generation_scope_and_disabled_account_are_fenced(self):
        with self.assertRaises(LifecycleChanged):
            self.store.observe_runtime(2, self.account, self.key, 100)
        self.db.update_shop_account(1, self.account["id"], enabled=False)
        with self.assertRaises(LifecycleChanged):
            self.store.observe_runtime(1, self.account, self.key, 100)
        self.db.update_shop_account(1, self.account["id"], enabled=True)
        with self.db._lock, self.db.con:
            self.db.con.execute("UPDATE shop_accounts SET generation=generation+1 WHERE id=?", (self.account["id"],))
        with self.assertRaises(LifecycleChanged):
            self.view()

    def test_two_connections_observing_same_process_are_idempotent(self):
        second = DB(str(self.path))
        self.addCleanup(second.con.close)
        peer = ShopLifecycle(second, clock=lambda: self.now)
        barrier = threading.Barrier(2)
        errors = []
        def record(store, number):
            try:
                barrier.wait(5)
                store.observe_runtime(1, self.account, self.key, number)
            except Exception as error:
                errors.append(type(error).__name__)
        threads = [threading.Thread(target=record, args=(store, number)) for store, number in [(self.store, 100), (peer, 102)]]
        for thread in threads: thread.start()
        for thread in threads: thread.join(10)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(self.view()["cumulative_uptime_seconds"], 102)

    def test_legacy_authorization_is_unknown_history_not_fabricated_first_login(self):
        self.store.observe_authorization(1, self.account, cookie(), snapshot(cookie(), 100))
        result = self.view()
        self.assertEqual(result["reauthorization_count"], 0)
        self.assertFalse(result["authorization_history_complete"])
        self.assertEqual(result["authorized_at"], 100)
        self.assertEqual(result["authorization_age_seconds"], 9900)

    def test_automatic_renewal_keeps_same_generation_and_counter(self):
        header = cookie()
        jar = snapshot(header, 100)
        self.store.observe_authorization(1, self.account, header, jar)
        self.now += 500
        self.store.observe_authorization(1, self.account, header, jar + "# renewed-cookie-values-changed\n")
        self.assertEqual(self.view()["reauthorization_count"], 0)
        self.assertEqual(self.view()["authorized_at"], 100)

    def test_successful_reauthorization_same_cookies_new_authorized_time_counts_once(self):
        header = cookie()
        old, new = snapshot(header, 100), snapshot(header, 200)
        self.store.observe_authorization(1, self.account, header, old)
        for _ in range(3):
            self.store.authorization_committed(1, self.account, header, new, header, old)
        result = self.view()
        self.assertEqual(result["reauthorization_count"], 1)
        self.assertEqual(result["authorized_at"], 200)
        self.assertEqual(result["authorization_age_seconds"], 9800)

    def test_identical_manual_cookie_save_without_new_authorization_does_not_count(self):
        self.store.observe_authorization(1, self.account, cookie(), snapshot(cookie(), 100))
        self.store.authorization_committed(1, self.account, cookie(), "", cookie(), snapshot(cookie(), 100))
        self.store.observe_authorization(1, self.account, cookie(), "")
        self.assertEqual(self.view()["reauthorization_count"], 0)
        self.assertEqual(self.view()["authorized_at"], 100)

    def test_first_new_shop_login_is_not_a_reauthorization(self):
        original = self.other
        self.db.update_shop_account(2, original["id"], account_ref=account_ref({"unb": "123456"}), status="ready")
        self.store.authorization_committed(2, original, cookie(), snapshot(cookie(), 100))
        result = self.view(self.db.get_shop_account(2, account_id=original["id"]), uid=2)
        self.assertEqual(result["reauthorization_count"], 0)
        self.assertTrue(result["authorization_history_complete"])

    def test_first_reauthorization_after_upgrade_seeds_only_known_previous_generation(self):
        self.store.authorization_committed(1, self.account, cookie("b"), snapshot(cookie("b"), 200), cookie(), snapshot(cookie(), 100))
        self.assertEqual(self.view()["reauthorization_count"], 1)
        self.assertFalse(self.view()["authorization_history_complete"])

    def test_disconnected_saved_shop_still_counts_successful_reauthorization(self):
        self.store.authorization_committed(1, self.account, cookie(), snapshot(cookie(), 200))
        self.assertEqual(self.view()["reauthorization_count"], 1)
        self.assertIs(self.view()["authorization_history_complete"], False)

    def test_failed_scan_or_failed_persistence_has_no_authorization_event(self):
        self.store.observe_authorization(1, self.account, cookie(), snapshot(cookie(), 100))
        before = self.view()
        self.now += 5
        self.assertEqual(self.view()["reauthorization_count"], before["reauthorization_count"])
        self.assertEqual(self.view()["authorized_at"], 100)

    def test_mixed_snapshot_and_different_seller_are_rejected(self):
        with self.assertRaises(ValueError):
            self.store.authorization_committed(1, self.account, cookie("b"), snapshot(cookie(), 100))
        wrong = cookie(identity="999999")
        with self.assertRaises(LifecycleChanged):
            self.store.authorization_committed(1, self.account, wrong, snapshot(wrong, 200))
        self.assertIsNone(self.view()["reauthorization_count"])

    def test_corrupt_old_cookie_or_snapshot_does_not_block_recording_valid_new_login(self):
        self.store.authorization_committed(1, self.account, cookie("b"), snapshot(cookie("b"), 200), "old-corrupt-cookie", "old-corrupt-snapshot")
        self.assertEqual(self.view()["reauthorization_count"], 1)
        self.assertFalse(self.view()["authorization_history_complete"])

    def test_recovery_from_saved_new_authorization_does_not_double_count(self):
        self.store.observe_authorization(1, self.account, cookie(), snapshot(cookie(), 100))
        self.store.observe_authorization(1, self.account, cookie("b"), snapshot(cookie("b"), 200))
        self.store.authorization_committed(1, self.account, cookie("b"), snapshot(cookie("b"), 200), cookie(), snapshot(cookie(), 100))
        self.assertEqual(self.view()["reauthorization_count"], 1)

    def test_database_failure_rolls_back_count_and_keeps_previous_authorization(self):
        self.store.observe_authorization(1, self.account, cookie(), snapshot(cookie(), 100))
        with self.db.con:
            self.db.con.execute("CREATE TRIGGER reject_lifecycle_auth BEFORE INSERT ON shop_authorization_history BEGIN SELECT RAISE(ABORT,'offline'); END")
        with self.assertRaises(sqlite3.Error):
            self.store.authorization_committed(1, self.account, cookie("b"), snapshot(cookie("b"), 200), cookie(), snapshot(cookie(), 100))
        self.assertEqual(self.view()["reauthorization_count"], 0)
        self.assertEqual(self.view()["authorized_at"], 100)

    def test_runtime_and_authorization_scopes_are_independent(self):
        self.store.observe_runtime(1, self.account, self.key, 100)
        self.store.observe_authorization(1, self.account, cookie(), snapshot(cookie(), 100))
        self.store.authorization_committed(1, self.account, cookie("b"), snapshot(cookie("b"), 200), cookie(), snapshot(cookie(), 100))
        self.store.observe_runtime(1, self.account, self.key_b, 3)
        self.assertEqual(self.view()["cumulative_uptime_seconds"], 103)
        self.assertEqual(self.view()["reauthorization_count"], 1)
        self.assertIsNone(self.view(self.other, uid=2)["cumulative_uptime_seconds"])

    def recorder(self):
        self.process = {"pid": 123, "generation": 1, "identity_token": 5, "state": "running", "mode": "rules"}
        class Reader:
            value = {"identity": "500", "cpu_seconds": 1, "rss_bytes": 1, "vms_bytes": 2, "uptime_seconds": 50, "memory_limit_bytes": 400 * 1024 * 1024}
            def identity(inner, pid): return inner.value["identity"]
            def read(inner, pid): return dict(inner.value)
        self.reader = Reader()
        self.files = {"cookies.txt": cookie(), "passport_cookies.lwp": snapshot(cookie(), 100)}
        return LifecycleRecorder(self.store, lambda uid, key: dict(self.process) if uid == 1 else {"pid": None}, lambda uid, pid, key: uid == 1,
            lambda uid, name, key: self.files.get(name, "") if uid == 1 else "", reader=self.reader, boot_id="offline-boot")

    def test_recorder_operates_without_browser_and_skips_active_login(self):
        recorder = self.recorder()
        recorder.run_once()
        self.assertEqual(self.view()["cumulative_uptime_seconds"], 50)
        self.assertEqual(self.view()["reauthorization_count"], 0)
        lease_key = f"shop-connect:1:{self.account['id']}"
        self.db.acquire_control_lease(lease_key, "offline-login", lease_seconds=90, cooldown_seconds=0, now=self.now)
        self.files.update({"cookies.txt": cookie("b"), "passport_cookies.lwp": snapshot(cookie("b"), 200)})
        recorder.run_once()
        self.assertEqual(self.view()["reauthorization_count"], 0)
        self.db.release_control_lease(lease_key, "offline-login", now=self.now)
        recorder.run_once()
        self.assertEqual(self.view()["reauthorization_count"], 1)

    def test_resources_combine_persisted_total_and_current_process_without_writes(self):
        recorder = self.recorder()
        recorder.run_once()
        self.reader.value["uptime_seconds"] = 65
        resource = ShopResources(self.db, RuntimeSettings(self.db), lambda uid, key: dict(self.process), lambda *_: True,
            reader=self.reader, lifecycle=recorder.public_projection)
        before = self.db.con.total_changes
        row = resource.page(1)["accounts"][0]
        self.assertEqual(row["cumulative_uptime_seconds"], 65)
        self.assertEqual(row["uptime_seconds"], 65)
        self.assertEqual(self.db.con.total_changes, before)
        self.process = {"pid": None, "generation": 2, "state": "stopped"}
        row = resource.page(1)["accounts"][0]
        self.assertEqual(row["cumulative_uptime_seconds"], 50)
        self.assertEqual(row["uptime_seconds"], 0)

    def test_pid_reuse_different_boot_and_account_change_cannot_reuse_lifetime(self):
        recorder = self.recorder()
        recorder.run_once()
        self.process["generation"] += 1
        self.reader.value.update(identity="600", uptime_seconds=3)
        recorder.checkpoint(1, "default")
        self.assertEqual(self.view()["cumulative_uptime_seconds"], 53)
        recorder.boot_id = "another-boot"
        self.reader.value.update(uptime_seconds=2)
        recorder.checkpoint(1, "default")
        self.assertEqual(self.view()["cumulative_uptime_seconds"], 55)


if __name__ == "__main__":
    unittest.main(verbosity=2)
