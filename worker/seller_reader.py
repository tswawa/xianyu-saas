"""Synchronous seller reads and single-order feedback for Xianyu Web.

The public merchant rate/refund fixtures and datacompass banner shapes are in
apps/automation-service/tests of dameng2026/xianyu-pilot-pro. Only project
order facts from the source that supplies them. A missing field is no update.
"""

import re
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from XianyuApis import XianyuApiError


_CHINA = timezone(timedelta(hours=8))
_STATES = {
    "NOT_PAY": "awaiting_payment", "待付款": "awaiting_payment",
    "NOT_SHIP": "awaiting_shipment", "待发货": "awaiting_shipment",
    "SHIPPED": "shipped", "已发货": "shipped",
    "TRADE_SUCCESS": "completed", "交易成功": "completed",
    "TRADE_CLOSED": "closed", "交易关闭": "closed",
}
_REFUNDS = {
    "REFUND_APPLYING": "active", "等待卖家处理": "active", "退款中": "active",
    "退款成功": "refunded", "已退款": "refunded",
    "退款已撤销": "withdrawn", "买家已撤销退款": "withdrawn",
}
_LEVELS = {"positive": 1, "neutral": -1, "negative": 0}
# No verified order-ID search on rate.list. Bound work per preflight.
_TARGET_PAGES = 3
_TARGET_ROWS = 20


def _object(value):
    return value if isinstance(value, dict) else {}


def _flag(value):
    if type(value) is bool:
        return value
    if value in ("true", "false"):
        return value == "true"
    return None


def _id(value):
    if type(value) is int and 0 < value < 10**64:
        return str(value)
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,63}", value):
        return value
    return None


def _identity(*values):
    ids = {_id(v) for v in values if v is not None and v != ""}
    if None in ids or len(ids) > 1:
        raise XianyuApiError("response_invalid")
    return next(iter(ids), None)


def _timestamp(value):
    # Seller timestamps without a zone are China wall time, independent of the host.
    if type(value) is int or isinstance(value, str):
        raw = str(value)
        if re.fullmatch(r"[1-9][0-9]{9}([0-9]{3})?", raw):
            return int(raw[:10])
        try:
            stamp = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
            return int(stamp.replace(tzinfo=_CHINA).timestamp())
        except (ValueError, OverflowError):
            pass
    return None


def _refund(common, info):
    labels = (common.get("refundStatus"), info.get("refundStatus"), common.get("orderStatus"))
    states = {_REFUNDS[v] for v in labels if isinstance(v, str) and v in _REFUNDS}
    active = _flag(common.get("inRefund"))
    if active is True:
        states.add("active")
    if len(states) > 1 or (active is False and "active" in states):
        return "unknown"
    if states:
        return states.pop()
    # A closed refund alone doesn't say who closed it or whether money moved.
    if active is False and not any(labels[:2]) and labels[2] != "退款关闭":
        return "none"
    return "unknown"


def _permission(item, common):
    """Recognize explicit seller permissions only when supplied by the row.

    The seller workbench distinguishes 去评价 and 查看评价. The public list
    fixtures don't guarantee either controls or a canRate flag on every row.
    """
    signals = [_flag(node["canRate"]) for node in (item, common) if "canRate" in node]
    actions = _object(item.get("rightVO")).get("btnList", [])
    if isinstance(actions, list):
        for action in actions:
            action = _object(action)
            code, name = action.get('tradeAction'), action.get('name')
            if code == 'VIEW_RATE' or name == '查看评价':
                signals.append(None)
            elif code == 'RATE' or (not code and name == '去评价'):
                signals.append(_flag(action.get('buttonDisable', False)) is False
                               and _flag(action.get('disabled', False)) is False
                               and _flag(action.get('enabled', True)) is True)
            elif name == '去评价':
                signals.append(None)  # Never authorize a different operation by its label.
    if False in signals:
        return "ineligible"
    if signals and all(signals):
        # seller-workbench 0.1.79 RATE opens the level picker only for 5.
        # Other modes use a fixed -1: never turn a requested grade into that.
        if 'sellerRateStatus' in common and str(common['sellerRateStatus']) != '5':
            return 'ineligible'
        return "eligible"
    return "unknown" if signals else None


def _rating_facts(item, common, facts):
    entries = item.get("rateItemVOList", [])
    if not isinstance(entries, list):
        return "unknown", None
    seller_rating, buyer_rated = "unknown", None
    ambiguous = False
    for entry in entries:
        entry = _object(entry)
        _identity(facts["order_id"], entry.get("orderId"))
        seller = _flag(entry.get("seller"))
        if seller is None:
            ambiguous = True
            continue
        if entry.get("feedBack") == "ta在交易成功后未做出评价内容":
            if seller:
                ambiguous = True
            elif buyer_rated is None:
                buyer_rated = False
            continue
        if str(entry.get("rate")) not in ("-1", "0", "1"):
            ambiguous = True
            continue
        if seller:
            seller_rating = "rated"
        else:
            buyer_rated = True
    # A level picker is not proof of permission or a completed review.
    if seller_rating != "rated" and not ambiguous:
        permission = _permission(item, common)
        if permission is None and facts['state'] == 'completed' and facts['refund'] == 'none':
            # A valid buyer entry says nothing about the seller's permission.
            # Allow the sold-order page to supply it, but never override ambiguity.
            facts['permission_missing'] = True
        seller_rating = permission or "unknown"
        if seller_rating == "eligible" and (facts["state"] != "completed" or facts["refund"] != "none"):
            seller_rating = "unknown"
    return seller_rating, buyer_rated


def _normalize(item, source):
    ratings = source == "ratings"
    orders = source == "orders"
    common = _object(item.get("merchantCommonData" if ratings else "commonData"))
    buyer = _object(item.get("merchantBuyerVO" if ratings else "buyerInfoVO"))
    product_key = {"orders": "itemInfoVO", "ratings": "merchantItemVO", "refunds": "itemVO"}[source]
    product = _object(item.get(product_key))
    purchase = _object(common.get("itemBuyInfo")) if orders else {}
    order_id = _id(common.get("orderId"))
    if not order_id:
        raise XianyuApiError("response_invalid")
    # Neither a refundId nor a rateId identifies an order. Refuse conflicting
    # copies of the order, item or buyer ID instead of choosing one arbitrarily.
    refund_info = _object(item.get("refundInfoVO"))
    other_common = _object(item.get("commonData" if ratings else "merchantCommonData"))
    _identity(order_id, item.get("orderId"), other_common.get("orderId"), refund_info.get("orderId"))
    item_id = _identity(common.get("itemId"), product.get("itemId"), purchase.get("itemId"))
    buyer_id = _identity(buyer.get("buyerId"), common.get("buyerId"))
    _identity(item_id, other_common.get("itemId"), item.get("itemId"))
    _identity(buyer_id, other_common.get("buyerId"), item.get("buyerId"))
    facts = {"order_id": order_id, "refund": _refund(common, refund_info)}
    if item_id:
        facts["item_id"] = item_id
    if buyer_id:
        facts["buyer_id"] = buyer_id
    titles = [product.get("title")]
    if orders:
        titles.extend([item.get("itemTitle"), common.get("itemTitle"), purchase.get("title")])
    for title in titles:
        if isinstance(title, str) and title.strip():
            facts["title"] = title.strip()
            break
    created = _timestamp(common.get("createTime"))
    if created is not None:
        facts["created_at"] = created
    if source != "refunds":
        status = common.get("orderStatus")
        facts["state"] = _STATES.get(status, "unknown") if isinstance(status, str) else "unknown"
        if facts["state"] == "completed":
            end = common.get("finishTime") if ratings else common.get("endTime") or common.get("confirmTime") or common.get('finishTime')
            completed = _timestamp(end)
            if completed is not None and (created is None or completed >= created):
                facts["completed_at"] = completed
    if source in ('orders', 'ratings') and 'sellerRateStatus' in common:
        facts['level_selectable'] = str(common['sellerRateStatus']) == '5'
    if orders:
        paid_at = _timestamp(common.get('paySuccessTime'))
        if (paid_at and (created is None or paid_at >= created)
                and facts['state'] in ('awaiting_shipment', 'shipped', 'completed')):
            facts['paid_at'] = paid_at
        permission = _permission(item, common)
        if permission is not None:
            facts['order_permission'] = permission
    if ratings:
        facts["seller_rating"], facts["buyer_rated"] = _rating_facts(item, common, facts)
    else:
        price = _object(item.get("priceVO"))
        count = _id(price.get("buyNum"))
        if count and len(count) <= 18:
            facts["quantity"] = int(count)
        # A refund fee or a unit price does not establish the total order amount.
        amount = price.get("totalPrice")
        if orders and type(amount) in (str, int) and re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,2})?", str(amount)):
            facts["amount"] = str(amount)
        if source == "refunds" and facts["refund"] == "refunded":
            fee = price.get("refundFee")
            if type(fee) in (str, int) and re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,2})?", str(fee)):
                facts["refund_amount"] = str(fee)
    return facts


def _page(page, source):
    items = _object(page).get("items")
    if not isinstance(items, list) or type(page.get("next_page")) is not bool:
        raise XianyuApiError("response_invalid")
    total = page.get("total_count")
    if type(total) is not int or total < 0:
        total = None
    normalized = [_normalize(_object(row), source) for row in items]
    if source != "refunds" and len({row["order_id"] for row in normalized}) != len(normalized):
        raise XianyuApiError("response_invalid")
    return {"items": normalized, "next_page": page["next_page"], "total_count": total}


def read_orders(api, page, rows, query="ALL"):
    return _page(api.get_sold_orders(page, rows, query), "orders")


def read_ratings(api, page, rows):
    return _page(api.get_seller_ratings(page, rows), "ratings")


def read_refunds(api, page, rows):
    return _page(api.get_seller_refunds(page, rows), "refunds")


def read_rating_target(api, order_id):
    """Read-only preflight. Return None if a fresh matching pair isn't available.

    Use the supported sold-order filter and at most three ordinary rating
    pages. Never substitute the first result or assume the server filtered it.
    """
    target = _id(order_id)
    if not target:
        raise ValueError("invalid rating target")
    sold = _page(api.get_sold_orders(1, _TARGET_ROWS, "TRADE_SUCCESS", order_ids=target), "orders")
    if sold["next_page"] or sold["total_count"] not in (1, None) or len(sold["items"]) != 1:
        return None
    order = sold["items"][0]
    if order["order_id"] != target or order["state"] != "completed" or order["refund"] != "none":
        return None
    for page in range(1, _TARGET_PAGES + 1):
        batch = read_ratings(api, page, _TARGET_ROWS)
        for rating in batch["items"]:
            if rating["order_id"] != target:
                continue
            for key in ("item_id", "buyer_id", "completed_at"):
                if key in order and key in rating and order[key] != rating[key]:
                    raise XianyuApiError("response_invalid")
            if rating["state"] != "completed" or rating["refund"] != "none":
                return None
            permission = order.get('order_permission')
            # Never infer a selectable rating from the absence of a seller
            # review. Both live sources must agree when both specify a mode.
            modes = {row['level_selectable'] for row in (order, rating) if 'level_selectable' in row}
            if modes != {True}:
                return {**order, **rating, 'seller_rating':'ineligible', 'level_selectable':False}
            if permission in ('ineligible', 'unknown'):
                return None
            if rating.pop('permission_missing', False) and permission == 'eligible':
                rating['seller_rating'] = 'eligible'
            return {**order, **rating}
        if not batch["next_page"] or not batch["items"]:
            break
    return None


class RatingResult(NamedTuple):
    status: str
    reason: str = ''


def _refusal_reason(failure):
    # The platform may echo user text, IDs, or other private data in errorMsg.
    # Only fixed local categories may leave this function.
    message = failure.get('errorMsg') or failure.get('failReason')
    if not isinstance(message, str):
        return 'platform_rejected'
    message = message[:512]
    for reason, pattern in (
        ('rating_expired', r'评价(?:时间|有效)?期(?:限)?已?(?:过|结束|届满)|超[出过].{0,8}评价(?:时[间限]|期)|评价(?:时间)?已?(?:超时|过期)|已过评价期'),
        ('already_rated', r'重复评价|已(?:经)?评价|已评过|已完成评价'),
        ('feedback_length', r'字数|长度|[至最][少多].{0,5}字|(?:不能少于|不得少于|不少于|不超过).{0,5}字|内容过[短长]|评价内容不能为空'),
        ('feedback_invalid', r'敏感词|违禁词|违规内容|评价内容.{0,12}(?:违规|不符合|不合法|修改)|内容包含'),
        ('rating_limited', r'操作频繁|过于频繁|稍后再试|系统繁忙'),
        ('rating_not_allowed', r'无法评价|不[可允许支持]+评价|不能评价|无评价权限|没有评价权限'),
    ):
        if re.search(pattern, message):
            return reason
    return 'platform_rejected'


def submit_rating(api, order_id, level, text, anonymous) -> RatingResult:
    """Submit once. Only a consistent result for the requested order is final."""
    target = _id(order_id)
    if not target or not isinstance(level, str) or level not in _LEVELS:
        raise ValueError("invalid rating target or level")
    result = api.create_seller_rating(target, _LEVELS[level], text, anonymous)
    data = _object(_object(result).get("data"))
    module = _object(data.get("module"))
    successes = module.get("successOrderIds")
    failures = module.get("failOrderInfos")
    if not isinstance(successes, list) or not isinstance(failures, list):
        return RatingResult('unknown', 'unconfirmed')
    if not successes and len(failures) == 1 and _id(_object(failures[0]).get('orderId')) == target:
        return RatingResult('rejected', _refusal_reason(failures[0]))
    if (not failures and len(successes) == 1 and _id(successes[0]) == target
            and _flag(module.get('success')) is True and _flag(data.get('success', True)) is True):
        return RatingResult('confirmed')
    return RatingResult('unknown', 'unconfirmed')


def read_metrics(api, days):
    """Return current-period seller banner counts for the supported date ranges."""
    response = api.get_seller_metrics(days)
    data = _object(_object(response).get("data"))
    summary = _object(data.get("data"))
    banners = _object(summary.get("graphBannerBenchData")).get("bannerDataList")
    if data.get("code") != "success" or _flag(summary.get("success")) is not True or not isinstance(banners, list):
        raise XianyuApiError("response_invalid")
    metrics = {}
    names = {"showPv": "exposures", "ipv": "views"}
    for banner in banners:
        name = _object(banner).get("name")
        if not isinstance(name, str) or name not in names:
            continue
        value = banner.get("data")
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}", value):
            value = int(value)
        if type(value) is float and value.is_integer() and abs(value) < 2**53:
            value = int(value)
        key = names[name]
        if type(value) is not int or not 0 <= value < 2**63 or key in metrics:
            raise XianyuApiError("response_invalid")
        metrics[key] = value
    if len(metrics) != len(names):
        raise XianyuApiError("response_invalid")
    return metrics
