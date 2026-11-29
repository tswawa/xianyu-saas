"""Isolated API contract for explicit, per-user/per-version announcement acknowledgements."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUN = Path(tempfile.mkdtemp(prefix="release-notice-api-"))
os.environ.update({"SAAS_DB": str(RUN / "control.db"), "SAAS_TENANTS_DIR": str(RUN / "tenants"),
    "SAAS_BOT_ROOT": str(RUN / "no-worker"), "SAAS_RESTORE_WORKERS": "0", "SAAS_TESTING": "1",
    "SAAS_ALLOW_REGISTRATION": "1", "SAAS_COOKIE_SECURE": "0", "SAAS_PUBLIC_ORIGIN": "http://testserver", "SAAS_TRUSTED_HOSTS": "testserver",
    "SAAS_PLATFORM_AI_BASE_URL": "", "SAAS_PLATFORM_AI_KEY": ""})
sys.path.insert(0, str(ROOT / "backend"))
from fastapi.testclient import TestClient
from db import DB
import app
import release_notice


def login(name, create=True):
    if create:
        app.db.create_user(name, "Offline-password-123", role="owner", initializer=app._new_user_initializer({}))
    client = TestClient(app.app)
    result = client.post("/api/auth/login", json={"username": name, "password": "Offline-password-123"})
    assert result.status_code == 200
    client.cookies.set(app.SESSION_COOKIE, result.cookies.get(app.SESSION_COOKIE), path="/")
    return client, app.db.get_user(name)["id"]


def main():
    first, uid = login("notice-owner-a")
    second, other = login("notice-owner-b")
    anonymous = TestClient(app.app)
    assert anonymous.get("/api/version/notice").status_code == 401
    assert anonymous.post("/api/version/notice/acknowledge", json={"version": "0.5.1", "acknowledged": True}).status_code == 401
    initial_changes = app.db.con.total_changes
    response = first.get("/api/version/notice")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    notice = response.json()
    assert notice["version"] == "0.5.1" and notice["acknowledged"] is False and notice["acknowledged_at"] is None
    assert len(notice["highlights"]) == 4
    assert notice["community"]["qq_group"] == "1125134674"
    assert notice["community"]["wechat_public_id"] == "tswawa9595"
    assert notice["community"]["github_url"] == "https://github.com/tswawa/xianyu-saas"
    for _ in range(3): assert first.get("/api/version/notice").json()["acknowledged"] is False
    assert app.db.con.total_changes == initial_changes, "reading or displaying cannot acknowledge a release"
    for payload, status in [
        ({"version": "0.5.1", "acknowledged": False}, 400),
        ({"version": "0.5.1", "acknowledged": "true"}, 422),
        ({"version": "0.5.1", "acknowledged": 1}, 422),
        ({"version": "0.5.1", "acknowledged": True, "user_id": other}, 422),
        ({"version": "0.5.2", "acknowledged": True}, 409),
        ({"version": "0.4.7", "acknowledged": True}, 409),
    ]:
        denied = first.post("/api/version/notice/acknowledge", json=payload)
        assert denied.status_code == status, denied.text
        assert app.db.release_notice_acknowledged_at(uid, "0.5.1") is None
    with patch.dict(os.environ, {"SAAS_TESTING": "0"}):
        blocked = first.post("/api/version/notice/acknowledge", json={"version": "0.5.1", "acknowledged": True}, headers={"Origin": "https://untrusted.example"})
    assert blocked.status_code == 403
    with patch.object(app.db, "acknowledge_release_notice", side_effect=sqlite3.OperationalError("offline failure")):
        failure = first.post("/api/version/notice/acknowledge", json={"version": "0.5.1", "acknowledged": True})
    assert failure.status_code == 503 and "offline failure" not in failure.text
    assert first.get("/api/version/notice").json()["acknowledged"] is False
    accepted = first.post("/api/version/notice/acknowledge", json={"version": "0.5.1", "acknowledged": True})
    assert accepted.status_code == 200 and accepted.json()["acknowledged"] is True
    timestamp = app.db.release_notice_acknowledged_at(uid, "0.5.1")
    assert timestamp is not None
    for _ in range(3):
        assert first.post("/api/version/notice/acknowledge", json={"version": "0.5.1", "acknowledged": True}).status_code == 200
        assert app.db.release_notice_acknowledged_at(uid, "0.5.1") == timestamp
    assert first.get("/api/version/notice").json()["acknowledged"] is True
    assert second.get("/api/version/notice").json()["acknowledged"] is False
    another_browser, _ = login("notice-owner-a", create=False)
    assert another_browser.get("/api/version/notice").json()["acknowledged"] is True
    assert first.post("/api/bot/accounts", json={"key": "notice-second-shop"}).status_code == 200
    assert first.get("/api/version/notice", headers={"X-Shop-Account": "notice-second-shop"}).json()["acknowledged"] is True
    reopened = DB(str(RUN / "control.db"))
    try:
        assert reopened.release_notice_acknowledged_at(uid, "0.5.1") == timestamp
        assert reopened.release_notice_acknowledged_at(other, "0.5.1") is None
    finally:
        reopened.con.close()
    next_version = lambda *_args, **_kwargs: {"version": "0.5.2"}
    with patch.object(release_notice, "version_payload", next_version), patch.object(app, "version_payload", next_version), \
            patch.object(release_notice, "local_release_notes", return_value="Next release notes"):
        updated = first.get("/api/version/notice").json()
        assert updated["version"] == "0.5.2" and updated["acknowledged"] is False
        assert updated["highlights"] == [] and updated["notes"] == "Next release notes"
        assert first.post("/api/version/notice/acknowledge", json={"version": "0.5.1", "acknowledged": True}).status_code == 409
        assert first.post("/api/version/notice/acknowledge", json={"version": "0.5.2", "acknowledged": True}).status_code == 200
    assert app.db.release_notice_acknowledged_at(uid, "0.5.1") == timestamp
    assert app.db.release_notice_acknowledged_at(uid, "0.5.2") is not None
    print("release notice API: read-only unseen state, explicit strict confirmation, per-user/version persistence, second browser, shop switch, restart, duplicate idempotency, CSRF, save failure and new-version isolation passed")


if __name__ == "__main__":
    main()
