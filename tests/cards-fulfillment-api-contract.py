"""Isolated API contracts for pools, actual template payloads and controlled replenishment."""
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUN = Path(tempfile.mkdtemp(prefix="cards-api-contract-"))
os.environ.update({"SAAS_DB": str(RUN / "control.db"), "SAAS_TENANTS_DIR": str(RUN / "tenants"),
    "SAAS_BOT_ROOT": str(RUN / "no-worker"), "SAAS_RESTORE_WORKERS": "0", "SAAS_TESTING": "1",
    "SAAS_ALLOW_REGISTRATION": "1", "SAAS_COOKIE_SECURE": "0", "SAAS_PUBLIC_ORIGIN": "http://testserver",
    "SAAS_TRUSTED_HOSTS": "testserver", "SAAS_PLATFORM_AI_BASE_URL": "", "SAAS_PLATFORM_AI_KEY": ""})
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "worker")]
import app
import shop_sync
from account_storage import AccountStorage
from delivery_store import DeliveryStore

from fastapi.testclient import TestClient


def main():
    client = TestClient(app.app)
    uid = app.db.create_user("cards-owner", "offline-password-123", role="owner", initializer=app._new_user_initializer({}))
    signed = client.post("/api/auth/login", json={"username": "cards-owner", "password": "offline-password-123"})
    client.cookies.set("xianyu_saas_session", signed.cookies.get("xianyu_saas_session"), path="/")
    header = "unb=123456; _m_h5_tk=offline_token; cookie2=offline"
    _, cookies = shop_sync.parse_cookie_header(header)
    app.write_secret(uid, "cookies.txt", header)
    snapshot = {"version": 1, "account_ref": shop_sync.account_ref(cookies), "nickname": "Offline shop", "products": [
        {"id": str(number), "title": "Offline", "description": "fixture", "price": 1, "status": "offline"} for number in [100001, 100002, 100003]],
        "product_count": 3, "synced_at": "2026-11-28T00:00:00+0800", "truncated": False}
    shop_sync.save_snapshot(uid, snapshot)
    material = {"id": "original-material", "name": "Original", "delivery": "material", "payload": "ORIGINAL-PRIVATE-MATERIAL", "item_ids": ["100003"], "enabled": True}
    app.write_secret(uid, "products_config.json", json.dumps({"types": [material]}))
    account = app.db.get_shop_account(uid, account_key="default")
    original_config = app.read_secret(uid, "products_config.json")

    def create(name, code):
        response = client.post("/api/bot/cards", json={"name": name, "codes": [{"code": code}]})
        assert response.status_code == 200, response.text
        assert code not in json.dumps(response.json())
        return response.json()["pool"]["id"]

    first = create("Pool A", "PRIVATE-A")
    second = create("Pool B", "PRIVATE-B")
    assert first != second and first != "redeem"
    assert len(client.get("/api/bot/cards").json()["pools"]) == 3
    assert app.read_secret(uid, "products_config.json") == original_config
    conflict = client.put("/api/bot/cards", json={"pool_id": second, "name": "Pool B", "codes": [{"code": "PRIVATE-A"}]})
    assert conflict.status_code == 409 and "PRIVATE-A" not in conflict.text
    stale = client.put("/api/bot/cards", json={"pool_id": first, "name": "Pool A", "expected_revision": "0" * 64})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "cards_revision_conflict"

    directory = AccountStorage().account_dir(uid, "default")
    store = DeliveryStore(str(directory / "delivery_state.db"))
    store.import_inventory(str(directory / "redeem_codes.json"), "redeem")
    import time
    store.record_verified_payment_event("offline-order", "offline-chat", time.time(), 3600,
        platform_order_id="123456789", platform_status="2", paid_amount="1.00")
    reservation = store.prepare_order("offline-order", "offline-chat", "buyer", "100001", "redeem", pool_id=first)
    assert reservation.resources == ("PRIVATE-A",)
    store.claim_order_for_send("offline-order")
    store.mark_order_delivered("offline-order")
    counts = client.get("/api/bot/cards").json()
    pool = next(row for row in counts["pools"] if row["id"] == first)
    assert pool["available"] == 0 and pool["used"] == 1
    repeated = client.put("/api/bot/cards", json={"pool_id": first, "name": "Pool A", "codes": [{"code": "PRIVATE-A", "used": False}]})
    assert repeated.status_code == 200 and repeated.json()["pool"]["available"] == 0
    store.import_inventory(str(directory / "redeem_codes.json"), "redeem")
    assert store.inventory_counts()["redeem"]["delivered"] == 1

    app.db.persist_worker_runtime(uid, account["id"], desired_state="running", mode="rules_ai", state="running", pid=None)
    app.db.set_worker_auto_resume(uid, account["id"], 1)
    batch = {"pool_id": second, "name": "Pool B", "codes": [{"code": "PRIVATE-B2"}]}
    original_writer = AccountStorage.atomic_write_path
    with patch.object(app, "bot_status", return_value={"running": True, "connected": True}), \
            patch.object(app, "_stop_account_worker_locked", return_value=(True, "stopped")) as stop, \
            patch.object(app, "_start_account_worker_locked", return_value="started") as resume:
        blocked = client.put("/api/bot/cards", json=batch)
        assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "worker_pause_required"
        stop.assert_not_called()
        resumed = client.put("/api/bot/cards", json={**batch, "pause_and_resume": True})
        assert resumed.status_code == 200 and resumed.json()["worker"]["resumed"] is True
        assert stop.call_args.kwargs["preserve_desired_running"] is True
        assert resume.call_args.args[2] == "rules_ai"
        assert app.db.get_worker_runtime(uid, account["id"])["auto_resume"] == 1
        stop.reset_mock()
        resume.reset_mock()
        metadata = client.put("/api/bot/cards", json={"pool_id": second, "name": "Pool B renamed", "codes": []})
        assert metadata.status_code == 200
        stop.assert_not_called()
        resume.assert_not_called()
        invalid = client.put("/api/bot/cards", json={**batch, "codes": [{"code": "X" * 513}], "pause_and_resume": True})
        assert invalid.status_code == 400
        stop.assert_not_called()
        before = {name: (directory / name).read_bytes() for name in ["card_pool.json", "redeem_codes.json"]}
        def failed_writer(self, path, data, **kwargs):
            if Path(path).name == "redeem_codes.json":
                raise OSError("offline write failure")
            return original_writer(self, path, data, **kwargs)
        with patch.object(AccountStorage, "atomic_write_path", failed_writer):
            failed = client.put("/api/bot/cards", json={**batch, "codes": [{"code": "PRIVATE-FAIL"}], "pause_and_resume": True})
        assert failed.status_code == 503
        assert all((directory / name).read_bytes() == raw for name, raw in before.items())
        assert resume.call_count == 1, "save failure must still restore the original running intent"
        stop.reset_mock()
        resume.reset_mock()
        with patch.object(app, "_stop_account_worker_locked", return_value=(False, "stop_failed")):
            denied = client.put("/api/bot/cards", json={**batch, "codes": [{"code": "PRIVATE-NOT-STOPPED"}], "pause_and_resume": True})
        assert denied.status_code == 503
        assert all((directory / name).read_bytes() == raw for name, raw in before.items())
        resume.assert_not_called()
        with patch.object(app, "_start_account_worker_locked", side_effect=RuntimeError("offline resume failure")):
            saved = client.put("/api/bot/cards", json={**batch, "codes": [{"code": "PRIVATE-RESUME"}], "pause_and_resume": True})
        assert saved.status_code == 200 and saved.json()["worker"]["code"] == "worker_resume_failed"
        assert saved.json()["worker"]["resumed"] is False
    assert app.read_secret(uid, "products_config.json") == original_config

    for delivery, item, extra in [("redeem", "100001", {"pool_id": second, "payload": "CUSTOM-CARD-INTRO"}),
                                  ("material", "100002", {"payload": "ACTUAL-DELIVERY-TEXT"})]:
        response = client.put("/api/bot/templates", json={"template": {
            "name": "Template " + delivery, "description": "NOTE-NOT-SHIPPED", "delivery": delivery, "item_ids": [item], **extra}})
        assert response.status_code == 200, response.text
        template = response.json()["template"]
        assert "payload" not in template and template["payload_set"] is True
        detail = client.get("/api/bot/templates/" + template["id"])
        assert detail.status_code == 200 and detail.headers.get("cache-control") == "no-store"
        assert detail.json()["template"]["payload"] == extra["payload"]
        if delivery == "redeem":
            assert template["pool_id"] == second
    invalid = client.put("/api/bot/templates", json={"template": {"name": "Not text", "delivery": "material", "description": "NOT-A-PAYLOAD", "item_ids": []}})
    assert invalid.status_code == 400
    invalid = client.put("/api/bot/templates", json={"template": {"name": "Wrong pool", "delivery": "redeem", "pool_id": "foreign-pool", "item_ids": []}})
    assert invalid.status_code == 400
    listing = client.get("/api/bot/templates")
    assert "ACTUAL-DELIVERY-TEXT" not in listing.text and "ORIGINAL-PRIVATE-MATERIAL" not in listing.text
    assert any(row["id"] == "original-material" for row in listing.json()["templates"])
    assert client.post("/api/bot/accounts", json={"key": "other"}).status_code == 200
    assert client.get("/api/bot/templates/original-material", headers={"X-Shop-Account": "other"}).status_code == 404
    assert client.put("/api/bot/cards", headers={"X-Shop-Account": "other"}, json={"pool_id": first, "name": "Foreign"}).status_code == 404
    assert TestClient(app.app).get("/api/bot/templates/original-material").status_code == 401
    assert next(row for row in json.loads(app.read_secret(uid, "products_config.json"))["types"] if row["id"] == material["id"]) == material
    protected = (directory / "redeem_codes.json").read_bytes()
    (directory / "card_pool.json").write_text("{broken", encoding="utf-8")
    corrupt = client.put("/api/bot/cards", json={"pool_id": first, "name": "No reset"})
    assert corrupt.status_code == 503 and (directory / "redeem_codes.json").read_bytes() == protected
    print("cards fulfillment API: isolated pools, stable IDs, durable stock counts, no resurrection, explicit pause/save/resume, failure recovery, private template payloads, revision and account isolation passed")


if __name__ == "__main__":
    main()
