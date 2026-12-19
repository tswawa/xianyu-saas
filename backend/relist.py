"""Build an in-place relist from a seller's current PC edit form.

Only business fields accepted by the edit form are eligible for round-trip.
No client-provided document, stock increase, new item publication or deletion.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import re
import time


DETAIL = 'mtop.idle.pc.idleitem.editDetail'
EDIT = 'mtop.idle.pc.idleitem.edit'
CATEGORY = 'mtop.taobao.idle.kgraph.property.recommend'

# Protocol field names, not a wholesale echo of the response (which may also
# include redirect URLs, notices, device data and other view-only fields).
_REQUIRED = ('itemTextDTO', 'itemCatDTO', 'itemPriceDTO', 'itemPostFeeDTO', 'itemAddrDTO')
_OBJECTS = (*_REQUIRED, 'itemGroupDTO', 'itemTopicParams', 'yhbItemInfoDTO', 'baseParams', 'asyncSecurityInfo')
_ARRAYS = ('imageInfoDOList', 'itemSkuList', 'itemProperties', 'propertyImageList',
           'itemLabelExtList', 'userRightsProtocols')
_OPTIONS = ('itemTypeStr', 'simpleItem', 'quantity', 'canBargain', 'supportBargainPrice',
            'defaultPrice', 'scene', 'topics', 'attribute_biz_line', 'bucketId', 'freebies')


class Unavailable(ValueError):
    """A safe explanation for the owner. Never include raw upstream data."""


def _integer(value, label):
    if type(value) not in (str, int) or not re.fullmatch(r'[0-9]{1,12}', str(value)):
        raise Unavailable(f'无法核实商品{label}，请在闲鱼核对')
    return int(value)


def _normalize_flags(node, *keys):
    for key in keys:
        if key not in node or type(node[key]) is bool:
            continue
        if node[key] not in ('true', 'false'):
            raise Unavailable('商品编辑选项不完整，请在闲鱼核对')
        node[key] = node[key] == 'true'


def _property(prop):
    if isinstance(prop, dict):
        name = prop.get('propertyText')
        value = prop.get('valueText') or prop.get('actualValueText')
        if all(isinstance(k, str) and k.strip() for k in (name, value)):
            return name, value
    raise Unavailable('规格属性缺失，请在闲鱼核对')


def _check_dimensions(form, dimensions):
    images = {}
    for image in form.get('propertyImageList', []):
        name, value = _property(image.get('property'))
        if (value not in dimensions.get(name, {}) or (name, value) in images
                or not isinstance(image.get('url'), str) or not image['url'].strip()):
            raise Unavailable('规格图片与属性无法核对')
        images[name, value] = image['url']
    if 'itemProperties' in form:
        supplied = {}
        for entry in form['itemProperties']:
            key, values = entry.get('propertyName'), entry.get('propertyValues')
            if not isinstance(key, str) or key in supplied or not isinstance(values, list):
                raise Unavailable('商品规格列表不完整')
            options = [v.get('propertyValue') for v in values if isinstance(v, dict)]
            if (not all(isinstance(v, str) for v in options) or len(set(options)) != len(values)):
                raise Unavailable('商品规格选项有冲突')
            supplied[key] = set(options)
        if supplied != {key: set(values) for key, values in dimensions.items()}:
            raise Unavailable('规格列表与商品库存无法对应')
        return
    # The PC form sometimes supplies only SKU rows and separate property images.
    properties = []
    for name, values in dimensions.items():
        options = []
        for value in values:
            option = {'propertyValue': value}
            if (name, value) in images:
                option['propertyValueImg'] = {'url': images[name, value], 'status': 'done'}
            options.append(option)
        properties.append({'propertyName': name, 'propertyValues': options,
                           'supportImage': any('propertyValueImg' in option for option in options)})
    form['itemProperties'] = properties


def _stock_prices(form):
    skus = form.get('itemSkuList', [])
    if not skus:
        if form.get('itemProperties') or form.get('propertyImageList'):
            raise Unavailable('规格信息不完整，无法保留全部规格')
        return (_integer(form.get('quantity'), '库存'),
                [_integer(form['itemPriceDTO'].get('priceInCent'), '价格')])
    quantities, prices, sku_ids, signatures = [], [], set(), set()
    dimensions = {}
    for sku in skus:
        sku_id = sku.get('skuId')
        if sku_id is not None:
            if type(sku_id) not in (str, int) or not str(sku_id).strip() or str(sku_id) in sku_ids:
                raise Unavailable('商品规格编号有冲突')
            sku_ids.add(str(sku_id))
        props = sku.get('propertyList')
        if not isinstance(props, list) or not props:
            raise Unavailable('规格属性缺失，请在闲鱼核对')
        group = {}
        for prop in props:
            name, value = _property(prop)
            if name in group:
                raise Unavailable('规格属性有冲突，请在闲鱼核对')
            group[name] = value
        if dimensions and set(dimensions) != set(group):
            raise Unavailable('规格维度不一致，无法保留全部规格')
        for name, value in group.items():
            dimensions.setdefault(name, {})[value] = None
        signature = tuple(sorted(group.items()))
        if signature in signatures:
            raise Unavailable('商品存在重复规格，请在闲鱼核对')
        signatures.add(signature)
        quantities.append(_integer(sku.get('quantity'), '规格库存'))
        prices.append(_integer(sku.get('priceInCent'), '规格价格'))
    _check_dimensions(form, dimensions)
    if 'quantity' in form and _integer(form['quantity'], '库存') == 0:
        raise Unavailable('商品总库存为零，请先核对库存')
    return sum(quantities), prices


def matches_owner(detail, account_ref):
    for key in ('sellerId', 'userId', 'ownerId'):
        if key in detail and hashlib.sha256(str(detail[key]).encode()).hexdigest()[:16] != account_ref:
            return False
    return True


def is_current(detail, item_id, account_ref):
    return (isinstance(detail, dict) and str(detail.get('itemId', '')) == item_id
            and matches_owner(detail, account_ref))


def _blocked(detail):
    return (any(detail.get(k) not in (None, False, 'false', '0')
                for k in ('sold', 'isSold', 'forbidden', 'isDeleted'))
            or any(detail.get(k) in (False, 'false') for k in ('success', 'isSuccess')))


def is_offline(detail, *, listing=False):
    status = str(detail.get('itemStatus'))
    label = detail.get('itemStatusDesc') or detail.get('itemStatusStr')
    # The seller list groups special status -12 under 下架 as well. Show it
    # for review, but only submit when the edit form confirms a regular item.
    if listing and status == '-12':
        return label in ('已下架', '下架') and not _blocked(detail)
    return (status in ('-2', '1') and (not label or label in ('已下架', '下架', '已下架商品'))
            and not _blocked(detail))


def is_on_sale(item, latest):
    if not is_current(latest, item.item_id, item.account_ref) or _blocked(latest):
        return False
    label = latest.get('itemStatusDesc') or latest.get('itemStatusStr')
    if str(latest.get('itemStatus')) != '0' or (label and label not in ('在售', '在卖', '出售中')):
        return False
    if latest.get('quantity') in (0, '0'):
        return False
    rows = latest.get('itemSkuList')
    if rows:
        return isinstance(rows, list) and any(
            isinstance(r, dict) and re.fullmatch(r'[1-9][0-9]{0,11}', str(r.get('quantity'))) for r in rows)
    return True


@dataclass(frozen=True)
class Relist:
    form: dict
    proof: str
    quantity: int
    preview: dict

    def payload(self):
        # Volatile per-submission identifier is deliberately excluded from preview equality.
        return {**self.form, 'uniqueCode': str(time.time_ns() // 1000)}


def category_query(form):
    """Ask the PC editor for the attribute cards of the existing category."""
    category = form['itemCatDTO']
    channel = category.get('channelCatId')
    if not channel:
        return None
    selected = []
    for entry in form.get('itemLabelExtList', []):
        if entry.get('properties'):
            selected.append({**entry, 'isUserClick': '1', 'valueName': entry.get('text', '')})
    description = form['itemTextDTO']['desc']
    return {'catId': category['catId'], 'catName': category.get('catName', ''), 'channelCatId': channel,
            'currentCardList': [], 'selectedList': selected, 'title': description, 'description': description,
            'imageInfos': form['imageInfoDOList'], 'lockCpv': False, 'multiSKU': False,
            'scene': 'newPublishChoice', 'publishScene': 'mainPublish', 'uniqueCode': str(time.time_ns() // 1000)}


def check_category(result):
    # The PC editor supports standard property cards (20401) except book forms.
    cards = result.get('cardList') if isinstance(result, dict) else None
    if not isinstance(cards, list) or not cards or result.get('success') in (False, 'false'):
        raise Unavailable('无法核实这个分类是否支持网页编辑，请在闲鱼 App 核对')
    for card in cards:
        if not isinstance(card, dict) or not isinstance(card.get('cardData'), dict) or not card.get('cardType'):
            raise Unavailable('平台返回的商品分类信息不完整，请在闲鱼 App 核对')
        if str(card['cardType']) != '20401' or card['cardData'].get('isBook') in (True, 'true', '1'):
            raise Unavailable('闲鱼网页版不支持编辑此分类，请在闲鱼 App 中处理上架')


def prepare(item, detail):
    if item.status != '已下架' or not is_current(detail, item.item_id, item.account_ref):
        raise Unavailable('商品与当前店铺不匹配，请重新同步')
    if not is_offline(detail):
        raise Unavailable('平台未确认商品仍处于下架状态，请重新同步')
    permissions = {key: detail[key] for key in ('canEdit', 'canPublish', 'canRelist', 'canOnline') if key in detail}
    if any(value is not True and value != 'true' for value in permissions.values()):
        raise Unavailable('平台当前不允许编辑或重新上架')
    if any(detail.get(k) for k in ('videoInfoDO', 'videoInfoDTO', 'videoInfoDOList', 'idleItemSkuList', 'skuList')):
        raise Unavailable('该商品的状态或编辑格式暂不支持安全上架')
    if any(not isinstance(detail.get(k), dict) or not detail[k] for k in _REQUIRED):
        raise Unavailable('商品编辑资料不完整，请核对标题、分类、价格、运费和地址')
    form = {k: deepcopy(detail[k]) for k in (*_OBJECTS, *_ARRAYS, *_OPTIONS) if detail.get(k) is not None}
    for name in _OBJECTS:
        if name in form and not isinstance(form[name], dict):
            raise Unavailable('商品编辑数据格式异常')
    for name in _ARRAYS:
        if name in form and (not isinstance(form[name], list) or any(not isinstance(v, dict) for v in form[name])):
            raise Unavailable('商品编辑列表格式异常')
    title = form['itemTextDTO'].get('title')
    if not isinstance(title, str) or not title.strip() or ' '.join(title.split()) != ' '.join(item.title.split()):
        raise Unavailable('商品标题已变化或缺失，请重新同步')
    if not isinstance(form['itemTextDTO'].get('desc'), str) or not form['itemCatDTO'].get('catId'):
        raise Unavailable('商品描述或分类信息不完整')
    images = form.get('imageInfoDOList')
    if not images or not all(isinstance(img.get('url'), str) and img['url'].strip() for img in images):
        raise Unavailable('原商品图片不完整，已停止上架')
    if not form.get('itemSkuList') and detail.get('multiSku') not in (None, False, 'false'):
        raise Unavailable('商品缺少规格库存，无法保留全部规格')
    checks = form.get('asyncSecurityInfo', {}).get('securityStrategyHitResult')
    if checks and (not isinstance(checks, dict) or any(checks.values())):
        raise Unavailable('闲鱼要求核对商品发布提示，请在闲鱼处理')
    _normalize_flags(form, 'defaultPrice', 'freebies')
    _normalize_flags(form['itemTextDTO'], 'titleDescSeparate')
    _normalize_flags(form['itemPostFeeDTO'], 'onlyTakeSelf', 'supportFreight', 'canFreeShipping')
    for row in form.get('userRightsProtocols', []):
        _normalize_flags(row, 'enable')
    quantity, prices = _stock_prices(form)
    if quantity <= 0:
        raise Unavailable('商品没有可售库存，请先核对库存，不会自动补货')
    if min(prices) <= 0:
        raise Unavailable('无法核实有效售价')
    if item.price and not form.get('itemSkuList') and Decimal(item.price) * 100 != prices[0]:
        raise Unavailable('商品价格与快照不一致，请重新同步')
    form.update(itemId=item.item_id, sourceId=item.item_id, itemStatus='0',
                bizcode='pcMainPublish', publishScene='pcMainPublish')
    form.setdefault('itemTypeStr', 'b')
    facts = [item.account_ref, item.revision, detail['itemStatus'], permissions, form]
    proof = hashlib.sha256(json.dumps(facts, ensure_ascii=False, sort_keys=True, allow_nan=False,
                                      separators=(',', ':')).encode()).hexdigest()
    preview = {'price_min': format(Decimal(min(prices)) / 100, '.2f'),
               'price_max': format(Decimal(max(prices)) / 100, '.2f'),
               'sku_count': len(form.get('itemSkuList', [])), 'image_count': len(images)}
    return Relist(form, proof, quantity, preview)
