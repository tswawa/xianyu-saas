"""Account-scoped product previews and single-use, explicitly confirmed changes.

The product page uses saved data. Only the explicit off-shelf query, preview
and confirmation can contact the seller service. Edit forms stay in memory.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from account_leases import AccountLeaseError, account_leases
from shop_sync import ShopSyncError, check_sync_circuit, load_sync_state
from seller_products import SellerProducts


PREVIEW_SECONDS = 300
MAX_WEB_AGE = 900
_PRICE = re.compile(r"(?:0|[1-9][0-9]{0,7})(?:\.[0-9]{1,2})?")
_SCOPE = "user_id=? AND account_id=? AND generation=? AND account_ref=?"


class Preview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    item_id: StrictStr = Field(pattern=r"^[0-9]{1,64}$")
    action: Literal["price", "down", "up"]
    price: StrictStr | None = Field(default=None, max_length=11)


class OfflinePage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: StrictStr = Field(pattern=r'^[a-f0-9]{64}$')
    page: int = Field(ge=1, le=50, strict=True)


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_token: StrictStr = Field(pattern=r"^[a-f0-9]{32}$")
    confirmed: StrictBool


@dataclass(frozen=True)
class Product:
    user_id: int
    account_id: int
    generation: int
    account_ref: str
    account_key: str
    revision: str
    item_id: str
    title: str
    status: str
    price: str


def _price(value) -> str:
    text = str(value)
    if _PRICE.fullmatch(text) and Decimal(text) > 0:
        return format(Decimal(text), ".2f")
    return ""


def _timestamp(value):
    try:
        synced = datetime.fromisoformat(str(value))
        return synced.timestamp() if synced.tzinfo else 0
    except (ValueError, OverflowError, OSError):
        return 0


def _error(message, status=409):
    return HTTPException(status, detail={"message": message})


def _unavailable(message="当前商品暂不支持此操作"):
    return HTTPException(409, detail={"code": "action_unavailable", "message": message})


def _platform_error(exc):
    if exc.code in {"account_restricted", "verification_required", "risk_control", "risk_cooldown"}:
        return _unavailable("当前店铺操作受限")
    if exc.code.startswith("cookie_") or exc.code == "shop_changed":
        return _error("店铺连接已变化，请重新连接")
    return _error("暂时无法核实商品信息，请稍后重试")


def _provider(ctx, account, ref):
    web = getattr(ctx, "product_action_web", SellerProducts(ctx))
    if not callable(getattr(web, "submit", None)) or not callable(getattr(web, "capabilities", None)):
        return None
    if account["status"] != "ready" or account["last_error_code"] or account["account_ref"] != ref:
        return None
    uid, key = account["user_id"], account["account_key"]
    state = load_sync_state(uid, key)
    if state and (state["code"] != "verified" or state["account_ref"] != ref):
        return None
    if ctx._read_auth_status(uid, key)["needs_human"]:
        return None
    try:
        check_sync_circuit()
    except ShopSyncError:
        return None
    return web


class _Catalog:
    def __init__(self, ctx, user, account):
        uid, aid = int(user["id"]), int(account["id"])
        current = ctx.db.get_shop_account(uid, account_id=aid)
        if (not current or not current["enabled"] or current["platform"] != "xianyu"
                or current["generation"] != account["generation"] or current["account_key"] != account["account_key"]):
            raise _error("店铺已变更，请重新选择店铺")
        key = current["account_key"]
        snapshot = ctx.load_verified_snapshot(uid, key)
        ref = (snapshot or {}).get("account_ref")
        if not ref or current["account_ref"] and ref != current["account_ref"]:
            raise _error("请先连接店铺并同步闲鱼商品")
        self.scope = (uid, aid, current["generation"], ref)
        self.name = str(snapshot["nickname"])[:80]
        self.synced_at = str(snapshot.get("synced_at") or "")[:40]
        self.synced = _timestamp(self.synced_at)
        fingerprint = ctx.product_snapshot_revision(snapshot)
        self.revision = hashlib.sha256(f"{uid}:{aid}:{current['generation']}:{fingerprint}".encode()).hexdigest()
        self.web = _provider(ctx, current, ref)
        self.items = {}
        for card in snapshot["products"]:
            if not isinstance(card, dict):
                continue
            item_id = str(card.get("id") or "")
            if not re.fullmatch(r"[0-9]{1,64}", item_id):
                continue
            if item_id in self.items:
                raise _error("商品信息重复，请重新同步")
            self.items[item_id] = Product(*self.scope, key, self.revision, item_id,
                                          str(card.get("title") or "未命名商品")[:160],
                                          str(card.get("status") or "")[:24], _price(card.get("price")))
        self.offline_ids = set()
        with ctx.db._lock:
            for row in ctx.db.con.execute(f'''SELECT item_id,title,price FROM product_offline
                WHERE {_SCOPE} AND revision=? AND observed_at>?''', (*self.scope, self.revision, time.time()-MAX_WEB_AGE)):
                oid = row['item_id']
                self.items[oid] = Product(*self.scope, key, self.revision, oid, row['title'], '已下架', row['price'])
                self.offline_ids.add(oid)
            self.pending = {r[0] for r in ctx.db.con.execute(
                f"SELECT item_id FROM product_actions WHERE {_SCOPE} AND mode='web' AND confirmed_at>=? "
                "AND NOT (action='up' AND state='rejected')",
                (*self.scope, self.synced))}

    def modes(self, item):
        if self.web is None or item.item_id in self.pending or item.status not in {"在售", "已下架"}:
            return {}
        allowed = ["down" if item.status == "在售" else "up"]
        if item.price:
            allowed.append("price")
        try:
            evidence = self.web.capabilities(item)
        except Exception:
            return {}
        if not isinstance(evidence, dict):
            return {}
        # Older snapshots can identify candidates, never authorize a write.
        # SellerProducts reads live evidence at both preview and confirmation.
        if isinstance(self.web, SellerProducts):
            return {action: "check" for action in allowed if evidence.get(action) == "check"}
        if item.item_id not in self.offline_ids and not 0 <= time.time() - self.synced <= MAX_WEB_AGE:
            return {}
        return {action: "web" for action in allowed if evidence.get(action) is True}

    def change(self, item_id, action, price):
        item = self.items.get(item_id)
        if not item:
            raise _error("当前店铺快照中没有该商品", 404)
        mode = self.modes(item).get(action)
        if not mode:
            raise _unavailable("当前商品状态无法执行此操作")
        if action == "price":
            target = _price(price)
            if not target or target == item.price:
                raise _error("请输入不同于原价的正数，最多两位小数", 400)
        elif price is not None:
            raise _error("上下架操作不能同时改价", 400)
        if mode == "check":
            try:
                verified = self.web.probe(item, action)
            except ShopSyncError as exc:
                raise _platform_error(exc) from None
            if verified is not True or not self.web.proof or (action == "up" and not self.web.relist):
                # The adapter's first clause describes the refusal. Omit external instructions.
                reason = self.web.reason.partition("，")[0]
                raise _unavailable(reason or "未能核实商品状态或操作权限")
        if action == "price":
            return item, item.price, target
        return item, item.status, "已下架" if action == "down" else "在售"

    @property
    def proof(self):
        return self.web.proof if isinstance(self.web, SellerProducts) else ""

    def record(self, row):
        # Compare only to a later verified observation. Absence is not evidence of delisting.
        check = 'matched' if row['state'] == 'verified' else 'pending'
        if self.synced > row["confirmed_at"]:
            item = self.items.get(row["item_id"])
            value = (item.price if row["action"] == "price" else item.status) if item else ""
            check = "unavailable" if not value else "matched" if value == row["target"] else "different"
        return {"check": check, **{key: row[key] for key in (
            "item_id", "action", "before_value", "target", "state", "confirmed_at")}}


def _init(db):
    with db._lock, db.con:
        db.con.execute('''CREATE TABLE IF NOT EXISTS product_offline (
            user_id INTEGER NOT NULL, account_id INTEGER NOT NULL, generation INTEGER NOT NULL,
            account_ref TEXT NOT NULL, revision TEXT NOT NULL, item_id TEXT NOT NULL,
            title TEXT NOT NULL, price TEXT NOT NULL, observed_at REAL NOT NULL,
            PRIMARY KEY(user_id,account_id,item_id))''')
        db.con.execute("""CREATE TABLE IF NOT EXISTS product_actions (
            token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, account_id INTEGER NOT NULL,
            generation INTEGER NOT NULL, account_ref TEXT NOT NULL, revision TEXT NOT NULL,
            item_id TEXT NOT NULL, action TEXT NOT NULL, before_value TEXT NOT NULL, target TEXT NOT NULL,
            mode TEXT NOT NULL, state TEXT NOT NULL, created_at REAL NOT NULL, confirmed_at REAL,
            UNIQUE(user_id,account_id,generation,account_ref,revision,item_id,action,target,mode))""")
        if not any(r[1] == 'proof' for r in db.con.execute('PRAGMA table_info(product_actions)')):
            db.con.execute("ALTER TABLE product_actions ADD COLUMN proof TEXT NOT NULL DEFAULT ''")
        db.con.execute("""CREATE INDEX IF NOT EXISTS product_actions_recent ON product_actions
            (user_id,account_id,generation,account_ref,confirmed_at DESC)""")


def _preview(db, catalog, body):
    if body.revision != catalog.revision:
        raise _error("店铺或商品已变化，请刷新后重新预览")
    item, before, target = catalog.change(body.item_id, body.action, body.price)
    proof = catalog.proof
    now = time.time()
    identity = (*catalog.scope, catalog.revision, item.item_id, body.action, target, "web")
    with db._lock, db.con:
        db.con.execute(f"DELETE FROM product_actions WHERE {_SCOPE} AND state='preview' AND created_at<=?",
                       (*catalog.scope, now - PREVIEW_SECONDS))
        db.con.execute(f"""DELETE FROM product_actions WHERE {_SCOPE} AND state='preview'
                       AND revision=? AND item_id=? AND action=? AND (proof!=? OR mode!='web')""",
                       (*catalog.scope, catalog.revision, item.item_id, body.action, proof))
        db.con.execute("""INSERT INTO product_actions
            (user_id,account_id,generation,account_ref,revision,item_id,action,target,mode,
             before_value,token,state,created_at,proof) VALUES (?,?,?,?,?,?,?,?,?,?,?,'preview',?,?)
             ON CONFLICT DO NOTHING""", (*identity, before, secrets.token_hex(16), now, proof))
        row = db.con.execute(f"""SELECT token,state FROM product_actions WHERE {_SCOPE}
            AND revision=? AND item_id=? AND action=? AND target=? AND mode=?""", identity).fetchone()
    # Rechecking a rejected relist must never authorize another submission.
    if row["state"] != "preview":
        raise _unavailable("此变更已有记录，请同步商品后核对")
    details = catalog.web.relist.preview if proof and body.action == "up" else None
    return {"preview_token": row["token"], "shop": catalog.name, "item_id": item.item_id,
            "title": item.title, "action": body.action, "mode": "web", "before_value": before, "target": target,
            "quantity": catalog.web.quantity if proof else None, "relist": details}


def _confirm(ctx, catalog, token, ensure_owned):
    db = ctx.db
    key = (*catalog.scope, token)
    query = f"SELECT * FROM product_actions WHERE {_SCOPE} AND token=?"
    with db._lock:
        row = db.con.execute(query, key).fetchone()
    if not row:
        raise _error("未找到当前店铺的预览，请重新预览", 404)
    if row["mode"] != "web":
        raise _error("预览已失效，请重新预览")
    if row["state"] != "preview":
        return {"record": catalog.record(row), "replayed": True}
    if row["revision"] != catalog.revision or not 0 <= time.time() - row["created_at"] < PREVIEW_SECONDS:
        raise _error("预览已失效，请重新预览")
    action = row["action"]
    price = row["target"] if action == "price" else None
    item, before, target = catalog.change(row["item_id"], action, price)
    if (before, target) != (row["before_value"], row["target"]):
        raise _error("商品或可用操作已变化，请重新预览")

    if catalog.proof != row['proof']:
        raise _error('商品编辑资料、价格或库存已变化，请重新预览')
    if time.time() - row['created_at'] >= PREVIEW_SECONDS:
        raise _error('预览已过期，请重新预览')
    # Commit the claim BEFORE crossing the integration boundary. A crash or an
    # ambiguous reply leaves a reviewable receipt, never a retryable command.
    ensure_owned()
    with db._lock, db.con:
        claimed = db.con.execute(f"""UPDATE product_actions SET state='unknown',confirmed_at=?
            WHERE {_SCOPE} AND token=? AND mode='web' AND state='preview'""", (time.time(), *key)).rowcount
    if claimed:
        ensure_owned()
        try:
            accepted = catalog.web.submit(item, action, price=price, request_id=token)
        except Exception:
            accepted = None
        if accepted is True or accepted is False:
            state = 'submitted' if accepted else 'rejected'
            if accepted and action == 'up' and isinstance(catalog.web, SellerProducts) and catalog.web.verified:
                state = 'verified'
            with db._lock, db.con:
                db.con.execute(f"UPDATE product_actions SET state=? WHERE {_SCOPE} AND token=? AND state='unknown'",
                               (state, *key))
                if state == 'verified':
                    db.con.execute(f'DELETE FROM product_offline WHERE {_SCOPE} AND item_id=?',
                                   (*catalog.scope, item.item_id))
    with db._lock:
        record = db.con.execute(query, key).fetchone()
    if record is None:
        raise _error('商品预览已失效，请重新预览')
    return {"record": catalog.record(record), "replayed": not claimed}


def router(ctx) -> APIRouter:
    _init(ctx.db)
    api = APIRouter(prefix="/api/bot/products/actions")

    def scope(response: Response, user=Depends(ctx.Auth.current_user), account=Depends(ctx.current_shop_account)):
        ctx._require_permission(user, "products.manage")
        response.headers["Cache-Control"] = "no-store"
        return user, account

    @api.get("")
    def overview(auth=Depends(scope)):
        catalog = _Catalog(ctx, *auth)
        with ctx.db._lock:
            rows = ctx.db.con.execute(f"""SELECT * FROM product_actions WHERE {_SCOPE}
                AND mode='web' AND confirmed_at IS NOT NULL ORDER BY confirmed_at DESC LIMIT 20""", catalog.scope).fetchall()
        return {"shop": catalog.name, "revision": catalog.revision,
                "synced_at": catalog.synced_at, "records": [catalog.record(row) for row in rows],
                "can_load_offline": isinstance(catalog.web, SellerProducts),
                "products": [{"item_id": p.item_id, "title": p.title, "price": p.price, "status": p.status,
                              "actions": catalog.modes(p), "needs_sync": p.item_id in catalog.pending}
                             for p in catalog.items.values()]}

    @api.post('/off-shelf')
    def offline_items(body: OfflinePage, auth=Depends(scope)):
        user, account = auth
        try:
            with account_leases(ctx.db, ['shop-connect'], user['id'], account['id']) as owned:
                catalog = _Catalog(ctx, *auth)
                if catalog.revision != body.revision or not isinstance(catalog.web, SellerProducts):
                    raise _error('店铺状态已变化，请重新连接并同步商品')
                shop = Product(*catalog.scope, account['account_key'], catalog.revision, '', '', '', '')
                found, more = catalog.web.offline_items(shop, body.page)
                owned()
                now = time.time()
                with ctx.db._lock, ctx.db.con:
                    ctx.db.con.execute('DELETE FROM product_offline WHERE observed_at<=?', (now-MAX_WEB_AGE,))
                    if body.page == 1:
                        ctx.db.con.execute(f'DELETE FROM product_offline WHERE {_SCOPE}', catalog.scope)
                    ctx.db.con.executemany('''INSERT OR REPLACE INTO product_offline
                        (user_id,account_id,generation,account_ref,revision,item_id,title,price,observed_at)
                        VALUES(?,?,?,?,?,?,?,?,?)''',
                        [(*catalog.scope,catalog.revision,oid,title,_price(price),now) for oid,(title,price) in found.items()])
                return {'item_ids':list(found), 'more':more}
        except ShopSyncError as exc:
            raise _platform_error(exc) from None
        except AccountLeaseError:
            raise _error('当前店铺同步中，请稍后再试') from None

    @api.post("/preview")
    def preview(body: Preview, auth=Depends(scope)):
        return {"preview": _preview(ctx.db, _Catalog(ctx, *auth), body)}

    @api.post("/confirm")
    def confirm(body: Confirmation, auth=Depends(scope)):
        if not body.confirmed:
            raise _error("请先核对变更并明确确认", 400)
        user, account = auth
        try:
            # Same locks as connection replacement and disconnect.
            with account_leases(ctx.db, ["shop-connect", "worker-control"], user["id"], account["id"]) as owned:
                return _confirm(ctx, _Catalog(ctx, *auth), body.preview_token, owned)
        except AccountLeaseError as exc:
            raise _error("店铺状态正在变化，请刷新记录后核对") from exc
        except sqlite3.Error as exc:
            raise _error("无法确认操作结果，请刷新记录，勿重复提交", 503) from exc

    return api
