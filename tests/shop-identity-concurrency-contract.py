"""Independent SQLite connections cannot bind the same seller to two shop directories."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUN = Path(tempfile.mkdtemp(prefix="shop-identity-concurrency-"))
os.environ.update({"SAAS_DB": str(RUN / "control.db"), "SAAS_TENANTS_DIR": str(RUN / "tenants"), "SAAS_TESTING": "1"})
sys.path.insert(0, str(ROOT / "backend"))
from account_storage import AccountStorage
from db import DB
import shop_sync
import shop_sync_service as service


def main():
    first = DB(str(RUN / "control.db"))
    second = DB(str(RUN / "control.db"))
    uid = first.create_user("concurrent-identity", "offline-password-123")
    one = first.ensure_default_shop_account(uid)
    two = first.create_shop_account(uid, "second", "Second shop")
    storage = AccountStorage(str(RUN / "tenants"))
    for row in [one, two]:
        storage.ensure_account_dir(uid, row["account_key"])
        storage.write_text(uid, row["account_key"], "products_config.json", '{"types":[],"private_note":"keep"}')
    original = storage.read_text(uid, "second", "products_config.json")
    header = "unb=333333; _m_h5_tk=offline-signature_tail"
    ref = shop_sync.account_ref({"unb": "333333"})
    entered, release = threading.Event(), threading.Event()
    outcomes = []
    calls = []

    def read(_uid, name, key):
        if not (storage.account_dir(_uid, key) / name).exists():
            return ""
        return storage.read_text(_uid, key, name)

    def invoke(db, account, platform):
        return service.run_shop_sync_inner(db=db, read_secret=read,
            write_secret=lambda who, name, value, key: storage.write_text(who, key, name, value),
            load_verified_snapshot=shop_sync.load_verified_snapshot,
            sync_account_state=lambda who, status, value=None, account=None: db.update_shop_account(who, account["id"], account_ref=value["account_ref"], status="ready"),
            user_id=uid, cookie_header=header, replace_cookie=True, account=account,
            sync_func=platform, reserve_sync_func=lambda *_args: None, credential_snapshot="offline-private-state")

    def platform(_header):
        calls.append("first")
        assert not first.con.in_transaction and not second.con.in_transaction
        entered.set()
        assert release.wait(5)
        return {"version": 1, "account_ref": ref, "products": [], "product_count": 0, "synced_at": "offline", "truncated": False}

    def run_first():
        try:
            invoke(first, one, platform)
            outcomes.append("connected")
        except BaseException as error:
            outcomes.append(error)

    with ExitStack() as stack:
        stack.enter_context(patch.object(service, "check_sync_circuit", lambda: None))
        thread = threading.Thread(target=run_first)
        thread.start()
        try:
            assert entered.wait(5), outcomes
            lease = first.get_control_lease(f"shop-identity:{uid}:{ref}")
            owner = lease["owner"]
            assert owner
            try:
                invoke(second, two, lambda _header: calls.append("unexpected"))
            except shop_sync.ShopSyncError as error:
                assert error.code == "sync_busy"
            else:
                raise AssertionError("Concurrent duplicate identity was accepted")
            assert first.get_control_lease(f"shop-identity:{uid}:{ref}")["owner"] == owner
        finally:
            release.set()
            thread.join(6)
        assert not thread.is_alive() and outcomes == ["connected"], outcomes
        try:
            invoke(second, two, lambda _header: calls.append("unexpected"))
        except service.ShopIdentityError as error:
            assert error.code == "shop_already_connected" and error.target_account_key == "default"
        else:
            raise AssertionError("Persisted duplicate identity was accepted")
    assert calls == ["first"]
    assert storage.read_text(uid, "second", "products_config.json") == original
    assert read(uid, "cookies.txt", "second") == ""
    assert second.get_shop_account(uid, account_id=two["id"])["account_ref"] == ""
    first.con.close()
    second.con.close()
    print("shop-identity concurrency: independent DB exclusion, late cleanup ownership, no transaction across I/O, duplicate binding and untouched peer data passed")


if __name__ == "__main__":
    main()
