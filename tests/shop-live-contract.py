#!/usr/bin/env python3
"""Offline contract for the mounted, authenticated FastAPI shop long poll."""

import os
import re
import sqlite3
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
TEMP = tempfile.TemporaryDirectory(prefix="shop-live-")
RUN = Path(TEMP.name)
os.environ.update(
    SAAS_DB=str(RUN / "control.db"), SAAS_TENANTS_DIR=str(RUN / "tenants"),
    SAAS_BOT_ROOT=str(RUN / "no-worker"), SAAS_RESTORE_WORKERS="0", SAAS_TESTING="1",
    SAAS_COOKIE_SECURE="0", SAAS_PUBLIC_ORIGIN="http://testserver", SAAS_TRUSTED_HOSTS="testserver",
)
sys.path.insert(0, str(ROOT / "backend"))

from fastapi import Request
from fastapi.testclient import TestClient

import app
import shop_changes
import shop_sync
import sync_schedule
from account_storage import AccountStorage

LIVE = "/api/bot/live"
SECOND = {"X-Shop-Account": "second"}
IDLE = 0.18


def result(response, *changed):
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    body = response.json()
    assert set(body) == {"cursor", "changed"} and body["changed"] == list(changed), body
    assert re.fullmatch(r"[0-9a-f]{24}(?:\.[0-9a-f]{24}){2}", body["cursor"]), body
    return body["cursor"]


def quiet(client, cursor, headers=None):
    started = time.monotonic()
    response = client.get(LIVE, params={"cursor": cursor}, headers=headers)
    assert result(response) == cursor
    assert IDLE * 0.9 <= time.monotonic() - started < 2, "idle poll returned early or hung"


def during_wait(client, cursor, change, *, wake=True):
    # Rendezvous after a matching scan, not a guessed sleep before authentication.
    waiting = Event()
    original = Request.is_disconnected

    async def observe(request):
        disconnected = await original(request)
        waiting.set()
        return disconnected

    with patch.object(Request, "is_disconnected", observe), \
            patch.object(shop_changes, "WAIT_SECONDS", 3 if wake else IDLE), \
            ThreadPoolExecutor(max_workers=1) as pool:
        poll = pool.submit(client.get, LIVE, params={"cursor": cursor})
        assert waiting.wait(2) and not poll.done(), "request did not enter long polling"
        change()
        # A real change must wake the poll well before its three-second deadline.
        return poll.result(timeout=1.5)


def wal_write(con, path, sql):
    wal = path.with_name(path.name + "-wal")
    before, size = path.stat(), wal.stat().st_size
    with con:
        con.execute(sql)
    after = path.stat()
    assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    assert wal.stat().st_size > size, "fixture must commit to WAL alone"


def main(client):
    db = app.db
    uid = db.create_user("live-owner", "offline-password", role="owner")
    db.create_shop_account(uid, "second")
    token = db.create_token(uid)
    assert client.get(LIVE).status_code == 401
    assert client.get(LIVE, headers={"Authorization": "Bearer invalid"}).status_code == 401
    client.cookies.set(app.SESSION_COOKIE, token)
    assert client.get(LIVE, headers={"X-Shop-Account": "missing"}).status_code == 404
    assert client.get(LIVE, params={"cursor": "bad.cursor"}).status_code == 422
    with patch.object(app, "has_permission", return_value=False):
        denied = client.get(LIVE)
        assert denied.status_code == 403 and denied.json()["detail"]["permission"] == "records.read"

    # Even two empty shops must have disjoint cursor components.
    first = result(client.get(LIVE))
    second = result(client.get(LIVE, headers=SECOND))
    assert result(client.get(LIVE, headers=SECOND, params={"cursor": first}),
                  "catalog", "inbox", "trades") == second != first
    other_ref = shop_sync.account_ref({"unb": "222222"})
    db.update_shop_account(uid, db.get_shop_account(uid, account_key="second")["id"], account_ref=other_ref)
    shop_sync.save_snapshot(uid, {"version": 1, "account_ref": other_ref, "products": []}, "second")
    second = result(client.get(LIVE, headers=SECOND))
    quiet(client, first)

    ref = shop_sync.account_ref({"unb": "111111"})
    shop = db.update_shop_account(uid, account_ref=ref, status="ready")
    root = AccountStorage().ensure_account_dir(uid, "default")
    app.write_secret(uid, "cookies.txt", "unb=111111; _m_h5_tk=offline_token; cookie2=local")
    snapshot = {"version": 1, "account_ref": ref, "nickname": "offline", "products": []}
    shop_sync.save_snapshot(uid, snapshot)
    chat_path, trade_path = root / "chat_history.db", root / f"trades-{ref}.db"
    with closing(sqlite3.connect(chat_path)) as chat, closing(sqlite3.connect(trade_path)) as trades:
        for con in (chat, trades):
            assert con.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
            con.execute("PRAGMA wal_autocheckpoint=0")
        chat.execute("""CREATE TABLE messages(id INTEGER PRIMARY KEY, user_id TEXT, item_id TEXT,
                     role TEXT, content TEXT, timestamp TEXT, chat_id TEXT)""")
        trades.executescript(sync_schedule.SCHEMA)
        # Let the real messages endpoint initialize its outbox before taking the baseline.
        assert client.get("/api/bot/messages").status_code == 200
        cursor = result(client.get(LIVE))
        insert = "INSERT INTO messages VALUES(1,'buyer','100001','user','offline','2026-01-01','chat-1')"
        inbox = result(during_wait(client, cursor, lambda: wal_write(chat, chat_path, insert)), "inbox")
        assert client.get("/api/bot/conversations").json()["conversations"] == []

        snapshot["products"] = [{"id": "100001", "title": "offline"}]
        catalog = result(during_wait(client, inbox, lambda: shop_sync.save_snapshot(uid, snapshot)),
                         "catalog", "inbox")
        assert catalog.split(".")[1:] == inbox.split(".")[1:], "only the catalog file changed"
        order = "INSERT INTO trades(order_id,observed_at) VALUES('987654',1)"
        latest = result(during_wait(client, catalog, lambda: wal_write(trades, trade_path, order)), "trades")
        quiet(client, second, SECOND)
        (root / f"trades-{other_ref}.db").touch()
        for _ in range(2):
            rows = client.get("/api/bot/conversations").json()["conversations"]
            assert [row["chat_id"] for row in rows] == ["chat-1"]
            assert client.get("/api/bot/messages").json()["messages"][0]["content"] == "offline"
            assert client.get("/api/bot/trades").json()["items"][0]["order_id"] == "987654"
            quiet(client, latest)

        # A successful check with no changed cards updates the sync indicator,
        # not the editor. A thumbnail-only edit must invalidate the cards.
        before = client.get('/api/bot/products').json()
        assert before['revision'] == client.get('/api/bot/products/revision').json()['revision']
        snapshot['synced_at'] = '2026-12-24T14:00:00+0800'
        snapshot['products'][0]['updated_at'] = snapshot['synced_at']
        shop_sync.save_snapshot(uid, snapshot)
        meta = client.get('/api/bot/products/revision').json()
        assert meta == {'revision':before['revision'], 'synced_at':snapshot['synced_at'], 'truncated':False}
        snapshot['products'][0]['image_url'] = 'https://example.invalid/new-cover.jpg'
        shop_sync.save_snapshot(uid, snapshot)
        assert client.get('/api/bot/products/revision').json()['revision'] != before['revision']
        latest = result(client.get(LIVE, params={'cursor':latest}), 'catalog', 'inbox')

        def rebind():
            db.update_shop_account(uid, shop["id"], account_ref="a" * 16)
            shop_sync.save_snapshot(uid, dict(snapshot, account_ref="a" * 16))

        assert during_wait(client, latest, rebind).status_code == 409

    def reconnect():
        db.disable_shop_account(uid, shop["id"])
        db.update_shop_account(uid, shop["id"], enabled=True)

    # A timeout still rechecks the generation and the exact session token.
    cursor = result(client.get(LIVE))
    assert during_wait(client, cursor, reconnect, wake=False).status_code == 409
    current = result(client.get(LIVE))
    assert current != cursor
    assert during_wait(client, current, lambda: db.delete_token(token), wake=False).status_code == 401
    assert client.get(LIVE).status_code == 401
    print("shop live: auth, scoped cursors, catalog/inbox, chat/trade WAL, quiet timeouts and revalidation passed")


if __name__ == "__main__":
    with TEMP, closing(app._api_process_lock), closing(app.db.con), \
            patch("requests.sessions.Session.request", side_effect=AssertionError("offline only")), \
            patch.object(shop_changes, "WAIT_SECONDS", IDLE), patch.object(shop_changes, "CHECK_SECONDS", 0.025), \
            TestClient(app.app) as client:
        main(client)
