"""Exercise lifecycle accounting through actual shop-login APIs with offline platform fixtures."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
RUN = Path(tempfile.mkdtemp(prefix="lifecycle-api-"))
os.environ.update({"SAAS_DB": str(RUN / "control.db"), "SAAS_TENANTS_DIR": str(RUN / "tenants"),
    "SAAS_BOT_ROOT": str(RUN / "no-worker"), "SAAS_RESTORE_WORKERS": "0", "SAAS_TESTING": "1",
    "SAAS_ALLOW_REGISTRATION": "1", "SAAS_COOKIE_SECURE": "0", "SAAS_PUBLIC_ORIGIN": "http://testserver", "SAAS_TRUSTED_HOSTS": "testserver",
    "SAAS_PLATFORM_AI_BASE_URL": "", "SAAS_PLATFORM_AI_KEY": ""})
sys.path.insert(0, str(ROOT / "backend"))
import app
import shop_sync
from fastapi.testclient import TestClient
from login_credentials import export_snapshot
from requests.cookies import RequestsCookieJar
from xianyu_login import XianyuLoginError


def header(identity, marker):
    return f"unb={identity}; _m_h5_tk=offline-{marker}_token; cookie2=offline"


def credentials(value, authorized_at):
    jar = RequestsCookieJar()
    for part in value.split(";"):
        key, token = part.strip().split("=", 1)
        jar.set(key, token, domain=".goofish.com", path="/")
    return export_snapshot(jar, value, authorized_at)


def verified(value):
    _, cookies = shop_sync.parse_cookie_header(value)
    return {"version": 1, "account_ref": shop_sync.account_ref(cookies), "nickname": "Offline shop", "products": [],
        "product_count": 0, "synced_at": "2026-11-29T00:00:00+0800", "truncated": False}


class ConfirmedLogins:
    def __init__(self): self.items = {}
    def add(self, uid, identity, marker, source="default"):
        key = "offline-" + str(time.time_ns())
        value = header(identity, marker)
        self.items[key] = {"uid": uid, "source": source, "header": value, "snapshot": credentials(value, time.time()), "busy": False}
        return key
    def item(self, uid, key, source):
        item = self.items.get(key)
        if item is None or item["uid"] != uid or item["source"] != source: raise XianyuLoginError("login_not_found")
        return item
    def begin_consume(self, uid, key, account_key="default"):
        item = self.item(uid, key, account_key)
        if item["busy"]: raise XianyuLoginError("login_busy")
        item["busy"] = True
        return item["header"]
    def credential_snapshot(self, uid, key, account_key="default"): return self.item(uid, key, account_key)["snapshot"]
    def finish_consume(self, uid, key, success, account_key="default"):
        item = self.item(uid, key, account_key)
        item["busy"] = False
        if success: del self.items[key]
    def retry_state(self, uid, key, account_key="default"):
        return {"login_expires_in": 90 if key in self.items else 0, "can_retry_login": key in self.items}
    def cancel(self, uid, key, account_key="default"): self.items.pop(key, None)
    def shutdown(self): self.items.clear()


def main():
    client = TestClient(app.app)
    uid = app.db.create_user("lifecycle-owner", "offline-password-123", role="owner", initializer=app._new_user_initializer({}))
    signed = client.post("/api/auth/login", json={"username": "lifecycle-owner", "password": "offline-password-123"})
    client.cookies.set(app.SESSION_COOKIE, signed.cookies.get(app.SESSION_COOKIE), path="/")
    assert client.post("/api/bot/accounts", json={"key": "second"}).status_code == 200
    accounts = {}
    for key, identity in [("default", "111111"), ("second", "222222")]:
        account = app.db.get_shop_account(uid, account_key=key)
        saved = header(identity, "old")
        app.write_secret(uid, "cookies.txt", saved, key)
        jar = credentials(saved, time.time() - 3600)
        app.write_secret(uid, "passport_cookies.lwp", jar, key)
        shop_sync.save_snapshot(uid, verified(saved), key)
        app.db.update_shop_account(uid, account["id"], account_ref=verified(saved)["account_ref"], status="ready")
        account = app.db.get_shop_account(uid, account_key=key)
        accounts[key] = account
        app.shop_lifecycle.observe_authorization(uid, account, saved, jar)
        app.write_secret(uid, "products_config.json", '{"types":[],"private_fixture":"preserved"}', key)
    app.qr_logins = ConfirmedLogins()
    app.sync_shop = Mock(side_effect=verified)
    app.reserve_sync = lambda *_args: None
    project = lambda key="default": app.shop_lifecycle.projection(uid, app.db.get_shop_account(uid, account_id=accounts[key]["id"]))
    original_material = app.read_secret(uid, "products_config.json")
    app.shop_lifecycle.observe_runtime(uid, accounts["default"], "a" * 64, 7200)
    complete = lambda key, **choice: client.post("/api/bot/login/complete", json={"login_id": key, **choice})

    wrong = app.qr_logins.add(uid, "222222", "new-b")
    with patch.object(app, "_pause_account_worker_for_login_replace") as pause:
        response = complete(wrong)
        assert response.status_code == 409 and project()["reauthorization_count"] == 0
        app.sync_shop.assert_not_called()
        pause.assert_not_called()
        response = complete(wrong, target_account_key="second")
        assert response.status_code == 200 and response.json()["account"]["key"] == "second"
        assert project()["reauthorization_count"] == 0 and project("second")["reauthorization_count"] == 1
    first = app.qr_logins.add(uid, "111111", "new-a")
    expected_authorized = app.qr_logins.items[first]["snapshot"]
    with patch.object(app, "_pause_account_worker_for_login_replace"):
        assert complete(first).status_code == 200
    assert project()["reauthorization_count"] == 1
    assert project()["cumulative_uptime_seconds"] == 7200
    assert complete(first).status_code == 404 and project()["reauthorization_count"] == 1
    assert app.read_secret(uid, "passport_cookies.lwp") == expected_authorized.strip()

    before = project()
    app._run_shop_sync_inner(uid, app.read_secret(uid, "cookies.txt"), replace_cookie=False, account=accounts["default"])
    assert project()["reauthorization_count"] == before["reauthorization_count"]
    assert project()["authorized_at"] == before["authorized_at"]
    failed = app.qr_logins.add(uid, "111111", "failed")
    with patch.object(app, "sync_shop", side_effect=shop_sync.ShopSyncError("network_error", "offline")):
        response = complete(failed)
    assert response.status_code == 503 and project()["reauthorization_count"] == 1
    broken = app.qr_logins.add(uid, "111111", "broken-save")
    with patch.object(app, "_pause_account_worker_for_login_replace"), patch.object(shop_sync, "save_snapshot", side_effect=OSError("offline disk")):
        # The shared service imports save_snapshot directly.
        import shop_sync_service
        with patch.object(shop_sync_service, "save_snapshot", side_effect=OSError("offline disk")):
            response = complete(broken)
    assert response.status_code == 503 and project()["reauthorization_count"] == 1
    assert project()["authorized_at"] == before["authorized_at"]
    new = app.qr_logins.add(uid, "333333", "first-c")
    with patch.object(app, "_pause_account_worker_for_login_replace"):
        created = complete(new, create_shop=True)
    assert created.status_code == 200
    account = app.db.get_shop_account(uid, account_key=created.json()["account"]["key"])
    assert app.shop_lifecycle.projection(uid, account)["reauthorization_count"] == 0
    assert app.shop_lifecycle.projection(uid, account)["authorization_history_complete"] is True
    assert project()["reauthorization_count"] == 1 and app.read_secret(uid, "products_config.json") == original_material
    before_changes = app.db.con.total_changes
    resources = client.get("/api/bot/resources")
    assert resources.status_code == 200 and app.db.con.total_changes == before_changes
    assert next(row for row in resources.json()["accounts"] if row["key"] == "default")["reauthorization_count"] == 1
    assert "fingerprint" not in resources.text and "account_ref" not in resources.text and "offline-" not in resources.text
    version = client.get("/api/version").json()
    assert version["version"] == "0.5.1", version
    package = json.loads((ROOT / "package.json").read_text())
    lock = json.loads((ROOT / "package-lock.json").read_text())
    assert package["version"] == lock["version"] == lock["packages"][""]["version"] == version["version"]
    print("lifecycle API: successful reauthorization counts once, failed scans/saves and automatic checks do not count, transfer/new shop isolation, readonly resources and 0.5.1 metadata passed")


if __name__ == "__main__":
    main()
