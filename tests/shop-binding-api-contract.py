"""Isolated API contract for protecting shop identity and reusing confirmed QR consent."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
RUN = Path(tempfile.mkdtemp(prefix="shop-binding-api-"))
os.environ.update({"SAAS_DB": str(RUN / "control.db"), "SAAS_TENANTS_DIR": str(RUN / "tenants"),
    "SAAS_BOT_ROOT": str(RUN / "no-worker"), "SAAS_RESTORE_WORKERS": "0", "SAAS_TESTING": "1",
    "SAAS_ALLOW_REGISTRATION": "1", "SAAS_COOKIE_SECURE": "0", "SAAS_PUBLIC_ORIGIN": "http://testserver",
    "SAAS_TRUSTED_HOSTS": "testserver", "SAAS_PLATFORM_AI_BASE_URL": "", "SAAS_PLATFORM_AI_KEY": ""})
sys.path.insert(0, str(ROOT / "backend"))
import app
import shop_sync
from fastapi.testclient import TestClient
from xianyu_login import XianyuLoginError


def cookie(identity, marker="original"):
    return f"unb={identity}; _m_h5_tk=offline-{marker}_tail; cookie2=offline-session"


def snapshot(header):
    _, values = shop_sync.parse_cookie_header(header)
    return {"version": 1, "account_ref": shop_sync.account_ref(values), "nickname": "Offline shop",
        "products": [{"id": "100001", "title": "Offline product", "description": "fixture", "price": 1, "status": "在售"}],
        "product_count": 1, "synced_at": "2026-11-28T00:00:00+0800", "truncated": False}


class ConfirmedLogins:
    def __init__(self):
        self.items = {}
        self.calls = []
    def add(self, uid, identity, key="default"):
        login_id = "offline-confirmed-" + str(len(self.calls)) + "-" + str(time.time_ns())
        self.items[login_id] = {"uid": uid, "key": key, "cookie": cookie(identity, "new"), "busy": False}
        return login_id
    def item(self, uid, login_id, key):
        row = self.items.get(login_id)
        if row is None or row["uid"] != uid or row["key"] != key:
            raise XianyuLoginError("login_not_found")
        return row
    def begin_consume(self, uid, login_id, account_key="default"):
        row = self.item(uid, login_id, account_key)
        if row["busy"]:
            raise XianyuLoginError("login_busy")
        row["busy"] = True
        self.calls.append(("begin", account_key))
        return row["cookie"]
    def credential_snapshot(self, uid, login_id, account_key="default"):
        self.item(uid, login_id, account_key)
        return "offline-scoped-credential-snapshot"
    def finish_consume(self, uid, login_id, success, account_key="default"):
        row = self.item(uid, login_id, account_key)
        assert row["busy"]
        row["busy"] = False
        self.calls.append(("finish", success))
        if success:
            del self.items[login_id]
    def retry_state(self, uid, login_id, account_key="default"):
        try:
            row = self.item(uid, login_id, account_key)
            return {"login_expires_in": 90, "can_retry_login": not row["busy"]}
        except XianyuLoginError:
            return {"login_expires_in": 0, "can_retry_login": False}
    def cancel(self, uid, login_id, account_key="default"):
        self.item(uid, login_id, account_key)
        self.items.pop(login_id)
    def shutdown(self):
        self.items.clear()


def main():
    client = TestClient(app.app)
    uid = app.db.create_user("binding-owner", "offline-password-123", role="owner", initializer=app._new_user_initializer({}))
    signed = client.post("/api/auth/login", json={"username": "binding-owner", "password": "offline-password-123"})
    assert signed.status_code == 200
    client.cookies.set("xianyu_saas_session", signed.cookies.get("xianyu_saas_session"), path="/")
    app.sync_shop = Mock(side_effect=snapshot)
    app.reserve_sync = lambda *_args: None
    app.qr_logins = ConfirmedLogins()
    accounts = {}
    for key, identity in [("default", "111111"), ("second", "222222")]:
        if key != "default":
            created = client.post("/api/bot/accounts", json={"key": key})
            assert created.status_code == 200, created.text
        row = app.db.get_shop_account(uid, account_key=key)
        header = cookie(identity)
        app.write_secret(uid, "cookies.txt", header, key)
        shop_sync.save_snapshot(uid, snapshot(header), key)
        app.db.update_shop_account(uid, row["id"], account_ref=snapshot(header)["account_ref"], status="ready")
        material = {"types": [{"id": "private-" + key, "delivery": "material", "item_ids": ["100001"], "payload": "private fixture " + key}]}
        app.write_secret(uid, "products_config.json", json.dumps(material), key)
        app.write_secret(uid, "redeem_codes.json", json.dumps([{"code": "private-" + key, "used": True}]), key)
        accounts[key] = app.db.get_shop_account(uid, account_key=key)

    def private(key):
        return {name: app.read_secret(uid, name, key) for name in ["products_config.json", "redeem_codes.json", "ai_settings.json", "reply_rules.json", "cookies.txt", "passport_cookies.lwp"]}

    def complete(login_id, **fields):
        return client.post("/api/bot/login/complete", json={"login_id": login_id, **fields})

    original = private("default")
    second = private("second")
    app.db.set_worker_auto_resume(uid, accounts["default"]["id"], 0)
    with patch.object(app, "_pause_account_worker_for_login_replace") as pause:
        login_id = app.qr_logins.add(uid, "222222")
        response = complete(login_id)
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "shop_identity_mismatch" and detail["can_choose_shop"] is True
        assert detail["target_account_key"] == "second" and detail["auto_retry"] is False
        assert private("default") == original and private("second") == second
        assert app.db.get_worker_runtime(uid, accounts["default"]["id"])["auto_resume"] == 0
        app.sync_shop.assert_not_called()
        pause.assert_not_called()
        assert login_id in app.qr_logins.items and not app.qr_logins.items[login_id]["busy"]
        transferred = complete(login_id, target_account_key="second")
        assert transferred.status_code == 200, transferred.text
        assert transferred.json()["account"]["key"] == "second"
        assert private("default") == original
        after = private("second")
        assert after["products_config.json"] == second["products_config.json"]
        assert after["redeem_codes.json"] == second["redeem_codes.json"]
        assert after["cookies.txt"] != second["cookies.txt"]
        assert app.sync_shop.call_count == 1 and pause.call_count == 1
        assert pause.call_args.args[1]["id"] == accounts["second"]["id"]
        assert login_id not in app.qr_logins.items
        assert complete(login_id).status_code == 404
        public = json.dumps(transferred.json())
        assert all(secret not in public for secret in ["offline-new", "cookie2", "account_ref", "private fixture"])

    # A new identity requires explicit creation. The original private state is untouched.
    with patch.object(app, "_pause_account_worker_for_login_replace") as pause:
        login_id = app.qr_logins.add(uid, "333333")
        mismatch = complete(login_id)
        assert mismatch.status_code == 409 and mismatch.json()["detail"]["target_account_key"] is None
        count = len(app.db.list_shop_accounts(uid))
        new = complete(login_id, create_shop=True)
        assert new.status_code == 200, new.text
        new_key = new.json()["account"]["key"]
        assert new_key not in {"default", "second"}
        assert len(app.db.list_shop_accounts(uid)) == count + 1
        assert private("default") == original
        assert json.loads(app.read_secret(uid, "products_config.json", new_key))["types"] == []
        assert json.loads(app.read_secret(uid, "redeem_codes.json", new_key)) == []

    # Existing identities cannot create duplicate directories; wrong tenant/path targets cannot write.
    login_id = app.qr_logins.add(uid, "222222")
    count = len(app.db.list_shop_accounts(uid))
    duplicate = complete(login_id, create_shop=True)
    assert duplicate.status_code == 409 and duplicate.json()["detail"]["target_account_key"] == "second"
    assert len(app.db.list_shop_accounts(uid)) == count
    before = private("default")
    invalid = complete(login_id, target_account_key="../escape")
    assert invalid.status_code == 404 and private("default") == before

    # Failed first-connect verification removes only the empty account it just created.
    login_id = app.qr_logins.add(uid, "444444")
    count = len(app.db.list_shop_accounts(uid))
    with patch.object(app, "sync_shop", side_effect=shop_sync.ShopSyncError("network_error", "offline failure")):
        failed = complete(login_id, create_shop=True)
    assert failed.status_code == 503, failed.text
    assert len(app.db.list_shop_accounts(uid)) == count
    assert private("default") == original

    print("shop-binding API: wrong scans preserve all files/worker intent; confirmed authorization transfers or creates explicitly; isolation, duplicate prevention and failed-create recovery passed")


if __name__ == "__main__":
    main()
