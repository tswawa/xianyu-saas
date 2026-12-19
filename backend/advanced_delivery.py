"""Shop-local SKU routes. The legacy template list remains the source of truth."""
import copy
import re
import sqlite3
from contextlib import closing
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Response

from account_storage import AccountStorageError
from fulfillment_config import (FulfillmentConfigError, account_path, digest, item_ids,
                                strict_json, without_receipt)


ID = re.compile(r"[0-9]{1,64}")
FIELD = "advanced_delivery"


def _require(condition, message="高级发货配置无效"):
    if not condition:
        raise HTTPException(400, message)


def _url(value):
    # Only a syntax check here. The worker resolves, checks and pins the actual
    # public peer on each request. Neither saving nor listing makes a request.
    message = "请填写公网 HTTPS 地址，仅支持默认端口，不能包含用户信息或片段"
    _require(isinstance(value, str) and len(value) <= 2048 and value.startswith("https://")
             and value.isascii() and value.isprintable() and not re.search(r"[\\ #]", value), message)
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
    except ValueError:
        raise HTTPException(400, message) from None
    _require(parsed.netloc.lower() in (host, host + ":443") and len(host) <= 253
             and re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
             and not host.endswith((".local", ".localhost", ".internal", ".lan", ".home", ".arpa", ".onion")), message)
    return value


def _text(value, limit=160):
    return (isinstance(value, str) and 0 < len(value) <= limit and value.strip() == value
            and value.isprintable())


def _templates(document):
    by_id, bindings = {}, {}
    for row in document["types"]:
        key = str(row.get("id") or "")
        if _text(key, 120):
            by_id[key] = row if key not in by_id else None
        for product in item_ids(row):
            bindings[product] = key if product not in bindings else None
    return {key: row for key, row in by_id.items() if row}, bindings


def _profile(raw, templates, previous=None, *, validate_refs=True):
    _require(isinstance(raw, dict) and set(raw) == {"enabled", "match", "rules"})
    mode, rules = raw["match"], raw["rules"]
    _require(type(raw["enabled"]) is bool and mode in ("all", "sku_id", "sku_name"))
    _require(isinstance(rules, list) and 1 <= len(rules) <= (1 if mode == "all" else 100), "请设置 1 至 100 条规格规则；整件商品只能设置一条")
    saved = {}
    if previous and previous["match"] == mode:
        saved = {(r["sku"], r["delivery"]): r.get("url") for r in previous["rules"]}
    clean, seen = [], set()
    for rule in rules:
        _require(isinstance(rule, dict))
        sku, kind = rule.get("sku"), rule.get("delivery")
        _require((sku == "" if mode == "all" else _text(sku)) and sku not in seen, "请填写完整且不重复的规格")
        if mode == "sku_id":
            _require(ID.fullmatch(sku) and int(sku) > 0, "规格 ID 应为正整数")
        seen.add(sku)
        entry = {"sku": sku, "delivery": kind}
        if kind == "template":
            key = rule.get("template_id")
            _require(set(rule) == {"sku", "delivery", "template_id"} and _text(key, 120))
            if validate_refs and raw["enabled"]:
                template = templates.get(key)
                _require(template and template.get("enabled", True), "请选择本店有效且已启用的模板")
                if template["delivery"] == "material":
                    _require(isinstance(template.get("payload"), str) and template["payload"].strip(), "文字模板缺少发货内容")
            entry["template_id"] = key
        else:
            _require(kind in ("image", "api") and not set(rule) - {"sku", "delivery", "url"})
            entry["url"] = _url(rule.get("url", saved.get((sku, kind))))
        clean.append(entry)
    return {"enabled": raw["enabled"], "match": mode, "rules": clean}


def statuses(document, allowed):
    """Advanced routes take precedence over legacy delivery badges, even when paused."""
    profiles = document.get(FIELD, {})
    if not isinstance(profiles, dict):
        raise HTTPException(503, '高级发货配置不可用')
    templates, _ = _templates(document)
    result = {}
    for item_id in allowed.intersection(profiles):
        try:
            profile = _profile(profiles[item_id], templates)
            kind = 'sku' if profile['match'] != 'all' else profile['rules'][0]['delivery']
            enabled = profile['enabled']
        except HTTPException:
            kind, enabled = 'conflict', False
        result[item_id] = {'item_id': item_id, 'delivery':kind, 'advanced':True,
                           'configured':kind != 'conflict', 'enabled':enabled, 'template_id':None}
    return result


def _sku_options(storage, user_id, key, product):
    """Listing hints only. Never authorize a send from cached listing facts."""
    item = str(product["id"])
    raw = product.get("skuList") or product.get("skus") or product.get("sku")
    if not raw:
        try:
            path = account_path(storage, user_id, key, "chat_history.db")
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                row = db.execute("SELECT data FROM items WHERE item_id = ? AND length(CAST(data AS BLOB)) <= 1048576", (item,)).fetchone()
                cached = strict_json(row[0]) if row else None
                if isinstance(cached, dict) and str(cached.get("itemId", item)) == item:
                    raw = cached.get("skuList") or cached.get("skus")
        except (sqlite3.Error, FulfillmentConfigError):
            return []
    options = []
    for sku in raw[:100] if isinstance(raw, list) else []:
        if not isinstance(sku, dict):
            continue
        identifier = str(sku.get("skuId") or sku.get("sku_id") or sku.get("id") or "")
        props = sku.get("propertyList")
        name = sku.get("skuName") or sku.get("name") or sku.get("skuText")
        if not name and isinstance(props, list):
            name = " ".join(p["valueText"] for p in props[:8] if isinstance(p, dict) and _text(p.get("valueText")))
        if not _text(name):
            name = ""
        if not ID.fullmatch(identifier) or int(identifier) == 0:
            identifier = ""
        if identifier or name:
            options.append({"sku_id": identifier, "sku_name": name})
    return options


def router(ctx):
    routes = APIRouter(prefix="/api/bot/advanced-delivery")
    auth, shop = Depends(ctx.Auth.current_user), Depends(ctx.current_shop_account)

    def snapshot(user, account):
        ctx._require_permission(user, "fulfillment.manage")
        data = ctx.load_verified_snapshot(user["id"], str(account["account_key"]))
        if not data:
            raise HTTPException(409, "请先连接并验证当前店铺")
        return {str(p["id"]): p for p in data["products"] if isinstance(p, dict) and ID.fullmatch(str(p.get("id")))}

    def load(user, account):
        products = snapshot(user, account)
        doc = ctx._read_products_document(user["id"], str(account["account_key"]))
        templates, bindings = _templates(doc)
        profiles = doc.get(FIELD, {})
        _require(isinstance(profiles, dict), "高级发货配置损坏，未重置原配置")
        for product, profile in profiles.items():
            _require(ID.fullmatch(product))
            _profile(profile, templates, validate_refs=False)
        revision = digest([user["id"], account["id"], account["generation"], sorted(products), doc])
        return products, doc, templates, bindings, revision

    @routes.get("")
    def get(response: Response, user=auth, account=shop):
        products, doc, templates, bindings, revision = load(user, account)
        response.headers["Cache-Control"] = "no-store"
        profiles = {}
        for item, profile in doc.get(FIELD, {}).items():
            if item in products:
                profiles[item] = {**profile, "rules": [{k: v for k, v in r.items() if k != "url"} for r in profile["rules"]]}
        return {"revision": revision, "profiles": profiles,
                "bindings": {k: v for k, v in bindings.items() if k in products},
                "templates": [{"id": k, "name": str(t.get("name") or k)[:120], "delivery": t["delivery"],
                               "enabled": t.get("enabled", True)} for k, t in templates.items()]}

    @routes.get("/skus/{item_id}")
    def skus(item_id: str, response: Response, user=auth, account=shop):
        product = snapshot(user, account).get(item_id)
        _require(product, "请选择当前店铺商品")
        response.headers["Cache-Control"] = "no-store"
        return {"skus": _sku_options(ctx.fulfillment_config.storage, user["id"], str(account["account_key"]), product)}

    @routes.put("")
    def save(body: dict, user=auth, account=shop):
        ctx._require_permission(user, "fulfillment.manage")
        lease, owner = ctx._acquire_account_lease("products-config", user, account, lease_seconds=45,
            busy_message="商品履约配置正在更新，请稍后重试", unavailable_message="商品履约配置暂时不可用，请稍后重试")
        try:
            products, doc, templates, bindings, revision = load(user, account)
            if body.get("revision") != revision:
                raise HTTPException(409, "商品或模板已变化，请刷新后重试")
            item = body.get("item_id")
            _require(isinstance(item, str) and item in products, "请选择当前店铺商品")
            updated = copy.deepcopy(without_receipt(doc))
            profiles = updated.setdefault(FIELD, {})
            if set(body) == {"revision", "item_id", "profile"}:
                if body["profile"] is None:
                    profiles.pop(item, None)
                else:
                    profiles[item] = _profile(body["profile"], templates, profiles.get(item))
                count = 1
            else:
                _require(set(body) == {"revision", "item_id", "targets", "overwrite"} and type(body["overwrite"]) is bool)
                targets = body["targets"]
                _require(isinstance(targets, list) and 1 <= len(targets) <= 100
                         and all(isinstance(t, str) and t in products and t != item for t in targets)
                         and len(set(targets)) == len(targets), "请选择本店 1 至 100 个其他商品")
                if not body["overwrite"] and any(t in profiles or t in bindings for t in targets):
                    raise HTTPException(409, "目标已有配置，请明确确认覆盖")
                source = profiles.get(item)
                if source is None:
                    source = {"enabled": True, "match": "all", "rules": [
                        {"sku": "", "delivery": "template", "template_id": bindings.get(item)}]}
                source = _profile(source, templates)
                for target in targets:
                    profiles[target] = copy.deepcopy(source)
                count = len(targets)
            ctx.fulfillment_config.write_products(user["id"], str(account["account_key"]), updated,
                expected_revision=digest(doc), edit_advanced=True,
                ensure_current=lambda: ctx._ensure_fulfillment_write(user, account, lease))
            return {"ok": True, "count": count}
        except FulfillmentConfigError as error:
            raise HTTPException(error.status_code, str(error)) from error
        except (OSError, AccountStorageError):
            raise HTTPException(503, "商品履约配置暂时无法保存") from None
        finally:
            ctx._release_account_lease(lease, owner)

    return routes
