"""Pure card-pool documents and inventory projections; never exposes card secrets."""
from __future__ import annotations

import copy
import re

DEFAULT_POOL_ID = "redeem"
POOL_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
INVENTORY_STATES = frozenset({"available", "reserved", "delivered", "legacy_used", "quarantined", "used", "revoked"})


class CardPoolError(ValueError):
    def __init__(self, code="invalid_cards", message="卡密配置无效", status_code=400):
        self.code = code
        self.status_code = status_code
        super().__init__(message)


def pool_id(value=DEFAULT_POOL_ID):
    if not isinstance(value, str) or not POOL_ID_PATTERN.fullmatch(value):
        raise CardPoolError("invalid_pool", "卡密池标识无效")
    return value


def registry_document(raw):
    if raw is None:
        raw = {"name": "兑换码池", "note": ""}
    if not isinstance(raw, dict):
        raise CardPoolError()
    if "pools" in raw or "version" in raw:
        if raw.get("version") != 2 or not isinstance(raw.get("pools"), list):
            raise CardPoolError()
        document = copy.deepcopy(raw)
    else:
        document = {"version": 2, "pools": [{**copy.deepcopy(raw), "id": DEFAULT_POOL_ID}]}
    identifiers = set()
    names = set()
    for row in document["pools"]:
        if not isinstance(row, dict):
            raise CardPoolError()
        identifier = pool_id(row.get("id"))
        name, note = row.get("name", "兑换码池"), row.get("note", "")
        if (not isinstance(name, str) or not name.strip() or len(name.strip()) > 120
                or any(ord(char) < 32 for char in name)
                or not isinstance(note, str) or len(note.strip()) > 500 or "\x00" in note
                or type(row.get("enabled", True)) is not bool):
            raise CardPoolError()
        if identifier in identifiers or name.strip().casefold() in names:
            raise CardPoolError("duplicate_pool", "卡密池标识或名称重复")
        identifiers.add(identifier)
        names.add(name.strip().casefold())
        row.update(id=identifier, name=name.strip(), note=note.strip(), enabled=row.get("enabled", True))
    return document


def manifest_rows(raw):
    if raw is None:
        return []
    if isinstance(raw, dict):
        if raw.get("version") != 2 or not isinstance(raw.get("codes"), list):
            raise CardPoolError()
        raw = raw["codes"]
    if not isinstance(raw, list):
        raise CardPoolError()
    rows = []
    seen = set()
    for row in raw:
        if (not isinstance(row, dict) or not isinstance(row.get("code"), str)
                or not row["code"].strip() or len(row["code"].strip()) > 512
                or any(char in row["code"] for char in "\r\n\x00")
                or type(row.get("used", False)) is not bool):
            raise CardPoolError()
        secret = row["code"].strip()
        if secret in seen:
            raise CardPoolError("duplicate_code", "卡密清单存在重复记录，请先核对")
        seen.add(secret)
        rows.append({**copy.deepcopy(row), "code": secret, "pool_id": pool_id(row.get("pool_id", DEFAULT_POOL_ID)), "used": row.get("used", False)})
    return rows


def manifest_document(rows, previous):
    # Keep the legacy default pool compatible. Named pools use a versioned
    # object so an older Worker rejects the document instead of mixing pools.
    if not isinstance(previous, dict) and all(row["pool_id"] == DEFAULT_POOL_ID for row in rows):
        return [{key: value for key, value in row.items() if key != "pool_id"} for row in rows]
    return {**(copy.deepcopy(previous) if isinstance(previous, dict) else {}), "version": 2, "codes": copy.deepcopy(rows)}


def merge_codes(rows, incoming, identifier, durable):
    identifier = pool_id(identifier)
    if not isinstance(incoming, list) or len(incoming) > 20000:
        raise CardPoolError(message="每次最多导入 20000 条卡密")
    result = {row["code"]: copy.deepcopy(row) for row in rows}
    for item in incoming:
        if isinstance(item, str):
            item = {"code": item}
        clean = manifest_rows([item])[0]
        secret = clean["code"]
        existing = result.get(secret)
        persisted = durable.get(secret)
        if ((existing and existing["pool_id"] != identifier)
                or (persisted and persisted["pool_id"] != identifier)):
            raise CardPoolError("code_pool_conflict", "部分卡密已属于其他卡池，本次未导入", 409)
        clean.update(pool_id=identifier, used=clean["used"] or bool(existing and existing["used"]))
        result[secret] = {**(existing or {}), **clean}
    for secret, row in result.items():
        persisted = durable.get(secret)
        if persisted and persisted["pool_id"] != row["pool_id"]:
            raise CardPoolError("code_pool_conflict", "卡密归属与履约记录不一致，请先核对", 409)
        if incoming and persisted and persisted["status"] in {"delivered", "legacy_used", "quarantined", "used", "revoked"}:
            row["used"] = True
    return list(result.values())


def inventory_projection(document, rows, durable):
    pools = {row["id"]: {**row, "total": 0, "available": 0, "reserved": 0, "used": 0, "quarantined": 0} for row in document["pools"]}
    manifest = {row["code"]: row for row in rows}
    for secret in manifest.keys() | durable.keys():
        row = manifest.get(secret)
        persisted = durable.get(secret)
        identifier = row["pool_id"] if row else persisted["pool_id"]
        if identifier not in pools or (row and persisted and identifier != persisted["pool_id"]):
            raise CardPoolError("code_pool_conflict", "卡密归属与履约记录不一致，请先核对", 503)
        state = persisted["status"] if persisted else "available"
        if state not in INVENTORY_STATES:
            raise CardPoolError("inventory_unavailable", "库存状态不可安全读取", 503)
        if not row and state in {"available", "reserved"}:
            state = "quarantined"
        if row and row["used"] and state in {"available", "reserved"}:
            state = "legacy_used" if state == "available" else "quarantined"
        counter = "used" if state in {"legacy_used", "delivered", "used"} else "quarantined" if state == "revoked" else state
        pools[identifier][counter] += 1
        pools[identifier]["total"] += 1
    result = list(pools.values())
    stats = {key: sum(row[key] for row in result) for key in ("total", "available", "reserved", "used", "quarantined")}
    stats["pools"] = len(result)
    return result, stats
