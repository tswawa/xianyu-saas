"""Exercise cross-shop completion with the real QR manager and SQLite leases, offline."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
RUN = Path(tempfile.mkdtemp(prefix="shop-binding-lease-"))
os.environ.update({"SAAS_DB": str(RUN / "control.db"), "SAAS_TENANTS_DIR": str(RUN / "tenants"),
    "SAAS_BOT_ROOT": str(RUN / "no-worker"), "SAAS_RESTORE_WORKERS": "0", "SAAS_TESTING": "1",
    "SAAS_ALLOW_REGISTRATION": "1", "SAAS_COOKIE_SECURE": "0", "SAAS_PUBLIC_ORIGIN": "http://testserver",
    "SAAS_TRUSTED_HOSTS": "testserver", "SAAS_PLATFORM_AI_BASE_URL": "", "SAAS_PLATFORM_AI_KEY": ""})
sys.path.insert(0, str(ROOT / "backend"))
import app
import shop_sync
import shop_sync_service
import xianyu_login
from fastapi.testclient import TestClient

spec = importlib.util.spec_from_file_location("qr_fixtures", ROOT / "tests/xianyu-login-contract.py")
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)


def snapshot(header):
    _, values = shop_sync.parse_cookie_header(header)
    return {"version": 1, "account_ref": shop_sync.account_ref(values), "nickname": "Offline shop",
        "products": [], "product_count": 0, "synced_at": "offline", "truncated": False}


def main():
    client = TestClient(app.app)
    uid = app.db.create_user("lease-owner", "offline-password-123", role="owner", initializer=app._new_user_initializer({}))
    response = client.post("/api/auth/login", json={"username": "lease-owner", "password": "offline-password-123"})
    assert response.status_code == 200
    client.cookies.set("xianyu_saas_session", response.cookies.get("xianyu_saas_session"), path="/")
    assert client.post("/api/bot/accounts", json={"key": "second"}).status_code == 200
    for key, identity in [("default", "111111"), ("second", "222222")]:
        row = app.db.get_shop_account(uid, account_key=key)
        header = f"unb={identity}; _m_h5_tk=offline_original; cookie2=original"
        app.write_secret(uid, "cookies.txt", header, key)
        shop_sync.save_snapshot(uid, snapshot(header), key)
        app.db.update_shop_account(uid, row["id"], account_ref=snapshot(header)["account_ref"], status="ready")
        app.write_secret(uid, "products_config.json", json.dumps({"types": [{"delivery": "material", "payload": key + " fixture"}]}), key)
        app.write_secret(uid, "redeem_codes.json", json.dumps([{"code": key + "-offline", "used": True}]), key)
    source = app.db.get_shop_account(uid, account_key="default")
    app.db.set_worker_auto_resume(uid, source["id"], 0)
    protected = lambda key: {name: app.read_secret(uid, name, key) for name in ["products_config.json", "redeem_codes.json", "ai_settings.json", "reply_rules.json"]}
    original = {key: protected(key) for key in ["default", "second"]}
    original_cookie = app.read_secret(uid, "cookies.txt")
    source_key = f"shop-connect:{uid}:{source['id']}"

    for identity, mode in [("222222", "existing"), ("333333", "new"), ("444444", "failed-new"), ("222222", "expired")]:
        sessions = []
        targets = []
        source_owner = {}
        class Session(fixtures.FakeSession):
            def request(self, method, url, **kwargs):
                response = super().request(method, url, **kwargs)
                if url == xianyu_login.LOGIN_URL:
                    for item in self.cookies.values:
                        if item.name == "unb":
                            item.value = identity
                return response
        def factory():
            session = Session(["CONFIRMED"])
            session.cookies.values.extend([fixtures.cookie("havana_lgc2_77", "offline-long"),
                fixtures.cookie("_hvn_lgc_", "offline-long"),
                fixtures.cookie("havana_lgc_exp", str(int((time.time() + 30 * 86400) * 1000)))])
            sessions.append(session)
            return session
        coordinator = app._qr_connections
        manager = xianyu_login.XianyuLoginManager(session_factory=factory, qr_factory=fixtures.svg_factory,
            poll_interval_seconds=0, cooldown_seconds=0, sweep_interval_seconds=5,
            acquire_hook=coordinator.acquire_qr, renew_hook=coordinator.renew, release_hook=coordinator.release,
            before_request_hook=coordinator.before_request, after_request_hook=coordinator.after_request)
        def verify(header):
            assert not app.db.con.in_transaction
            assert app.db.get_control_lease(source_key)["owner"] == source_owner["owner"]
            for row in app.db.list_shop_accounts(uid):
                key = f"shop-connect:{uid}:{row['id']}"
                lease = app.db.get_control_lease(key)
                if lease and str(lease["owner"]).startswith("login-target:"):
                    targets.append((row["account_key"], key, lease["owner"]))
            assert len(targets) == 1 and targets[0][2] != source_owner["owner"]
            assert all(protected(key) == value for key, value in original.items())
            if mode == "failed-new":
                raise shop_sync.ShopSyncError("network_error", "offline failure")
            return snapshot(header)
        verify_mock = Mock(side_effect=verify)
        try:
            with patch.object(app, "qr_logins", manager), patch.object(app, "sync_shop", verify_mock), \
                    patch.object(app, "reserve_sync", lambda *_args: None), \
                    patch.object(app, "_pause_account_worker_for_login_replace") as pause, \
                    patch.object(shop_sync_service, "REQUEST_INTERVAL", 0):
                started = manager.start(uid)
                login_id = started["login_id"]
                assert manager.poll(uid, login_id)["status"] == "confirmed"
                source_owner["owner"] = manager._items[login_id].connection_lease["owner"]
                complete = lambda **choice: client.post("/api/bot/login/complete", json={"login_id": login_id, **choice})
                mismatch = complete()
                assert mismatch.status_code == 409 and mismatch.json()["detail"]["can_choose_shop"] is True
                assert manager.retry_state(uid, login_id)["can_retry_login"] is True
                assert app.db.get_control_lease(source_key)["owner"] == source_owner["owner"]
                assert app.db.get_worker_runtime(uid, source["id"])["auto_resume"] == 0
                verify_mock.assert_not_called()
                pause.assert_not_called()
                if mode == "expired":
                    manager._items[login_id].expires_at = manager._clock() - 1
                    assert complete(target_account_key="second").status_code == 410
                    verify_mock.assert_not_called()
                    pause.assert_not_called()
                else:
                    before_count = len(app.db.list_shop_accounts(uid))
                    completed = complete(target_account_key="second") if mode == "existing" else complete(create_shop=True)
                    assert completed.status_code == (503 if mode == "failed-new" else 200), completed.text
                    assert verify_mock.call_count == 1
                    if mode == "failed-new":
                        assert len(app.db.list_shop_accounts(uid)) == before_count
                        assert manager.retry_state(uid, login_id)["can_retry_login"] is True
                        pause.assert_not_called()
                    else:
                        assert completed.json()["account"]["key"] == targets[0][0]
                        assert manager.retry_state(uid, login_id)["can_retry_login"] is False
                        assert pause.call_count == 1 and pause.call_args.args[1]["account_key"] == targets[0][0]
                        assert len(app.db.list_shop_accounts(uid)) == before_count + (mode == "new")
                    for _, key, _ in targets:
                        lease = app.db.get_control_lease(key)
                        assert not lease or float(lease["lease_until"]) <= time.time()
                assert len(sessions) == 1, "choosing a destination must not generate a second QR"
                assert all(protected(key) == value for key, value in original.items())
                assert app.read_secret(uid, "cookies.txt") == original_cookie
                assert app.db.get_worker_runtime(uid, source["id"])["auto_resume"] == 0
        finally:
            manager.shutdown()
        lease = app.db.get_control_lease(source_key)
        assert not lease or float(lease["lease_until"]) <= time.time()
    print("shop-binding real-manager leases: existing/new destinations, separate source and target ownership, no rescan, source intent preservation, expiry and failed-create cleanup passed")


if __name__ == "__main__":
    main()
