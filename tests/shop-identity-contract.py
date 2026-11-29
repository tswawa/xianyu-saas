"""Offline identity retention contract; all accounts and material are synthetic."""
from contextlib import ExitStack
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
import shop_sync_service as service
from shop_sync import ShopSyncError, account_ref


def cookie(identity):
    return f"unb={identity}; _m_h5_tk=offline-signature_tail"


def snapshot(identity):
    return {"version": 1, "account_ref": account_ref({"unb": identity}),
            "products": [{"id": "100001"}], "synced_at": "offline", "truncated": False}


class MemoryDB:
    def __init__(self):
        self.rows = {
            1: {"id": 1, "account_key": "default", "generation": 0, "enabled": 1,
                "account_ref": account_ref({"unb": "111111"}), "display_name": "First shop"},
            2: {"id": 2, "account_key": "second", "generation": 0, "enabled": 1,
                "account_ref": account_ref({"unb": "222222"}), "display_name": "Second shop"},
        }
    def get_shop_account(self, _uid, account_id=None, account_key=None):
        row = self.rows.get(account_id) if account_id else next((row for row in self.rows.values() if row["account_key"] == account_key), None)
        return copy.deepcopy(row)
    def list_shop_accounts(self, _uid, include_disabled=False):
        return [copy.deepcopy(row) for row in self.rows.values() if include_disabled or row["enabled"]]
    def reserve_shop_connection(self, *_args, **_kwargs):
        return {"code": "acquired"}
    def renew_control_lease(self, *_args, **_kwargs):
        return True
    def acquire_control_lease(self, *_args, **_kwargs):
        return "acquired"
    def release_control_lease(self, *_args, **_kwargs):
        pass
    def arm_control_lease_cooldown(self, *_args, **_kwargs):
        pass
    def account_is_current(self, _uid, identifier, generation):
        return bool(self.rows[identifier]["enabled"] and self.rows[identifier]["generation"] == generation)


class ShopIdentityTests(unittest.TestCase):
    def setUp(self):
        self.db = MemoryDB()
        self.files = {}
        self.snapshots = {"default": snapshot("111111"), "second": snapshot("222222")}
        for key, identity in [("default", "111111"), ("second", "222222")]:
            for name, value in {
                "cookies.txt": cookie(identity), "passport_cookies.lwp": "",
                "mtop_cookies.json": "{}", "products_config.json": '{ "types": [{"delivery":"material","item_ids":["100001"],"payload":"private fixture"}] }\n',
                "ai_store.json": "private knowledge fixture", "redeem_codes.json": "private inventory fixture",
            }.items():
                self.files[(key, name)] = value
        self.writes = []
        self.pause = Mock()
        self.platform = Mock(side_effect=lambda header: snapshot(header.split(";", 1)[0].split("=", 1)[1]))
        self.stack = ExitStack()
        for name in ["check_sync_circuit", "note_sync", "save_sync_state"]:
            self.stack.enter_context(patch.object(service, name, lambda *_args, **_kwargs: None))
        self.stack.enter_context(patch.object(service, "save_snapshot", side_effect=lambda _uid, value, key: self.snapshots.__setitem__(key, value)))
        self.addCleanup(self.stack.close)

    def run_sync(self, identity, key="default", replace=True):
        account = next(row for row in self.db.rows.values() if row["account_key"] == key)
        def write(_uid, name, value, account_key):
            self.writes.append((account_key, name))
            self.files[(account_key, name)] = value
        return service.run_shop_sync_inner(db=self.db,
            read_secret=lambda _uid, name, account_key: self.files.get((account_key, name), ""),
            write_secret=write, load_verified_snapshot=lambda _uid, account_key: self.snapshots.get(account_key),
            sync_account_state=lambda _uid, _status, value=None, account=None: self.db.rows[account["id"]].update(account_ref=value["account_ref"]) if value else None,
            user_id=7, cookie_header=cookie(identity), replace_cookie=replace, account=copy.deepcopy(account),
            sync_func=self.platform, reserve_sync_func=lambda *_args: None,
            before_replace_persist=self.pause, credential_snapshot="new-private-state")

    def test_wrong_account_is_rejected_without_touching_any_file_or_worker(self):
        before = copy.deepcopy(self.files)
        original_snapshots = copy.deepcopy(self.snapshots)
        with self.assertRaises(ShopSyncError) as caught:
            self.run_sync("222222")
        self.assertEqual(caught.exception.code, "shop_identity_mismatch")
        self.assertEqual(self.files, before)
        self.assertEqual(self.snapshots, original_snapshots)
        self.assertEqual(self.writes, [])
        self.pause.assert_not_called()
        self.platform.assert_not_called()

    def test_rejected_wrong_scan_then_original_relogin_keeps_original_material(self):
        before = self.files[("default", "products_config.json")]
        with self.assertRaises(ShopSyncError):
            self.run_sync("222222")
        self.run_sync("111111")
        self.assertEqual(self.files[("default", "products_config.json")], before)
        self.assertNotIn(("default", "products_config.json"), self.writes)

    def test_same_identity_relogin_preserves_all_business_files(self):
        before = copy.deepcopy(self.files)
        self.run_sync("111111")
        for pair, value in before.items():
            if pair[1] not in {"cookies.txt", "passport_cookies.lwp", "mtop_cookies.json"}:
                self.assertEqual(self.files[pair], value)
        self.pause.assert_called_once()

    def test_unrelated_incomplete_shop_does_not_block_current_shop(self):
        self.db.rows[2]["account_ref"] = ""
        self.snapshots.pop("second")
        self.files[("second", "cookies.txt")] = "unparseable-other-cookie"
        before = self.files[("second", "products_config.json")]
        self.run_sync("111111")
        self.assertEqual(self.files[("second", "products_config.json")], before)

    def test_switching_between_two_existing_shops_preserves_each_material(self):
        before = copy.deepcopy(self.files)
        for key, identity in [("default", "111111"), ("second", "222222"), ("default", "111111")]:
            self.run_sync(identity, key)
        for pair, value in before.items():
            if pair[1] not in {"cookies.txt", "passport_cookies.lwp", "mtop_cookies.json"}:
                self.assertEqual(self.files[pair], value)

    def test_disconnected_shop_still_uses_durable_identity(self):
        self.files[("default", "cookies.txt")] = ""
        self.snapshots.pop("default")
        before = copy.deepcopy(self.files)
        with self.assertRaises(ShopSyncError):
            self.run_sync("333333")
        self.assertEqual(self.files, before)
        self.platform.assert_not_called()

    def test_snapshot_protects_legacy_shop_with_missing_db_identity(self):
        self.db.rows[1]["account_ref"] = ""
        self.files[("default", "cookies.txt")] = ""
        with self.assertRaises(ShopSyncError):
            self.run_sync("333333")
        self.assertEqual(self.writes, [])

    def test_saved_cookie_protects_shop_without_snapshot_or_db_identity(self):
        self.db.rows[1]["account_ref"] = ""
        self.snapshots.pop("default")
        with self.assertRaises(ShopSyncError):
            self.run_sync("333333")
        self.assertEqual(self.writes, [])

    def test_corrupt_identity_evidence_is_not_silently_rebound(self):
        self.db.rows[1]["account_ref"] = ""
        self.snapshots.pop("default")
        self.files[("default", "cookies.txt")] = "unparseable-saved-cookie"
        with self.assertRaises(ShopSyncError):
            self.run_sync("333333")
        self.assertEqual(self.writes, [])

    def test_conflicting_identity_evidence_is_not_silently_repaired(self):
        self.snapshots["default"] = snapshot("333333")
        with self.assertRaises(ShopSyncError):
            self.run_sync("111111")
        self.assertEqual(self.writes, [])

    def test_empty_shop_accepts_first_identity_without_erasing_prepared_material(self):
        self.db.rows[1]["account_ref"] = ""
        self.files[("default", "cookies.txt")] = ""
        self.snapshots.pop("default")
        material = self.files[("default", "products_config.json")]
        self.run_sync("333333")
        self.assertEqual(self.files[("default", "products_config.json")], material)

    def test_duplicate_identity_cannot_be_connected_to_second_directory(self):
        self.db.rows[2]["account_ref"] = ""
        self.files[("second", "cookies.txt")] = ""
        self.snapshots.pop("second")
        with self.assertRaises(ShopSyncError) as caught:
            self.run_sync("111111", "second")
        self.assertEqual(caught.exception.code, "shop_already_connected")
        self.assertEqual(self.writes, [])
        self.platform.assert_not_called()

    def test_identity_changed_during_platform_call_blocks_late_result(self):
        def race(header):
            self.db.rows[1]["account_ref"] = snapshot("333333")["account_ref"]
            return snapshot("111111")
        self.platform.side_effect = race
        with self.assertRaises(ShopSyncError):
            self.run_sync("111111")
        self.assertEqual(self.writes, [])
        self.pause.assert_not_called()

    def test_platform_identity_does_not_match_candidate(self):
        self.platform.side_effect = lambda _header: snapshot("333333")
        with self.assertRaises(ShopSyncError):
            self.run_sync("111111")
        self.assertEqual(self.writes, [])
        self.pause.assert_not_called()

    def test_background_refresh_cannot_overwrite_identity(self):
        self.platform.side_effect = lambda _header: snapshot("333333")
        before = copy.deepcopy(self.files)
        with self.assertRaises(ShopSyncError):
            self.run_sync("111111", replace=False)
        self.assertEqual(self.files, before)
        self.assertEqual(self.writes, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
