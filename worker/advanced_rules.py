"""Exact SKU matching using order facts, never listing text or buyer messages."""
import hashlib
import json
import re


class Profile(dict):
    """A compiled override, distinguishable from untrusted legacy extension fields."""


def compile_profiles(raw, templates, products):
    if not isinstance(raw, dict):
        raise RuntimeError("invalid advanced delivery configuration")
    for item, profile in raw.items():
        if (not re.fullmatch(r"[0-9]{1,64}", item) or not isinstance(profile, dict)
                or set(profile) != {"match", "rules", "enabled"} or type(profile["enabled"]) is not bool):
            raise RuntimeError("invalid delivery override")
        products.pop(item, None)  # Paused, missing and unmatched routes never fall back.
        if not profile["enabled"]:
            continue
        mode, rules = profile["match"], profile["rules"]
        if (mode not in ("all", "sku_id", "sku_name") or not isinstance(rules, list)
                or not 1 <= len(rules) <= (1 if mode == "all" else 100)):
            raise RuntimeError("invalid delivery selectors")
        choices = {}
        for rule in rules:
            if not isinstance(rule, dict):
                raise RuntimeError("invalid delivery rule")
            sku, kind = rule.get("sku"), rule.get("delivery")
            if (not isinstance(sku, str) or not sku.isprintable() or len(sku) > 160 or sku != sku.strip()
                    or (not sku) != (mode == "all") or sku in choices
                    or (mode == "sku_id" and (not re.fullmatch(r"[0-9]{1,64}", sku) or not int(sku)))):
                raise RuntimeError("invalid or duplicate SKU selector")
            if kind == "template" and isinstance(rule.get("template_id"), str) and rule["template_id"]:
                choices[sku] = templates.get(rule["template_id"])
            elif kind in ("image", "api") and isinstance(rule.get("url"), str):
                choices[sku] = {"delivery": kind, "url": rule["url"]}
            else:
                raise RuntimeError("invalid delivery rule")
        products[item] = Profile(match=mode, choices=choices)
    return products


def uses(products, kind):
    for profile in products.values():
        choices = profile["choices"].values() if isinstance(profile, Profile) else [profile]
        if any(entry and entry.get("delivery") == kind for entry in choices):
            return True
    return False


def sku_facts(*sources):
    # Read only explicit fields at known platform locations. Ambiguous or
    # malformed fields invalidate the selector even if one value would match.
    ids, names = set(), set()
    for source in sources:
        if not isinstance(source, dict):
            continue
        for row in (source, source.get("skuInfo")):
            if not isinstance(row, dict):
                continue
            for key in ("skuId", "skuID", "sku_id"):
                value = row.get(key)
                if value is None or value == "":
                    continue
                if not re.fullmatch(r"[0-9]{1,64}", str(value)):
                    return {"sku_invalid": True}
                ids.add(str(value))
            for key in ("skuName", "skuText", "sku_name", "skuDesc"):
                value = row.get(key)
                if value is None or value == "":
                    continue
                if not isinstance(value, str) or not value.isprintable() or not 0 < len(value.strip()) <= 160:
                    return {"sku_invalid": True}
                names.add(value.strip())
    if len(ids) > 1 or len(names) > 1:
        return {"sku_invalid": True}
    return {"sku_id": next(iter(ids), ""), "sku_name": next(iter(names), "")}


def disagrees(first, second):
    return first.get("sku_invalid") or second.get("sku_invalid") or any(
        first.get(k) and first[k] != second.get(k) for k in ("sku_id", "sku_name"))


def proof(profile, detail):
    if not isinstance(profile, Profile):
        return None
    # Bind the first platform verification, including both SKU fields and the
    # chosen template/config, across retries without storing a URL in SQLite.
    facts = [detail.get(k) for k in ("item_id", "buyer_id", "sku_id", "sku_name", "sku_invalid")]
    return hashlib.sha256(json.dumps([profile, facts], sort_keys=True).encode()).hexdigest()


def select(profile, detail):
    if detail.get("sku_invalid") or detail.get("in_refund"):
        return None
    selector = "" if profile["match"] == "all" else detail.get(profile["match"])
    return profile["choices"].get(selector)
