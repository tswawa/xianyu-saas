"""Per-request seller workbench adapter for narrowly scoped product changes."""
from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal

from login_credentials import latest_cookie_header
import relist
import shop_sync


SEARCH = 'mtop.alibaba.idle.seller.pc.common.item.search'
UPDATE = 'mtop.alibaba.idle.seller.pc.item.info.update'
OFFLINE = 'mtop.alibaba.idle.seller.pc.item.offline'


def allowed(row, action):
    """Permission must come from the current listing itself, not the shop type."""
    key, label = {'price': ('canUpdatePrice', '改价'), 'down': ('canOffline', '下架'),
                  'up': ('canEdit', '编辑')}[action]
    signals = []
    if key in row:
        signals.append(row[key] is True)
    right = row.get('rightVO')
    for buttons in (row.get('buttonList'), right.get('btnList') if isinstance(right, dict) else None):
        if isinstance(buttons, list):
            for button in buttons:
                if isinstance(button, dict) and button.get('name') == label:
                    signals.append(button.get('enabled', True) is True and button.get('disabled', False) is False)
    operation = row.get('itemOperationInfo')
    if isinstance(operation, dict) and isinstance(operation.get('operateItemList'), list):
        expected = {'price': 'updatePrice', 'down': 'downShelf', 'up': 'itemEdit'}[action]
        for op in operation['operateItemList']:
            if isinstance(op, dict) and op.get('operateName') == label and op.get('operateType') == expected:
                signals.append(op.get('enabled', True) is True and op.get('disabled', False) is False)
    return bool(signals) and all(signals)


def _search_page(body, page):
    """PC seller responses can put pagination and the item list inside a second wrapper."""
    data = body.get('data')
    if body.get('code') == 'success' and isinstance(data, dict):
        rows = data.get('itemSearchResponseList')
        if isinstance(rows, dict):
            data, rows = rows, rows.get('itemSearchResponseList')
        if isinstance(rows, list) and str(data.get('currentPage', page)) == str(page):
            next_page = data.get('hasNextPage', len(rows) >= 20)
            return rows, next_page in (True, 'true') and page < 50
    raise shop_sync.ShopSyncError('platform_error', '无法读取商品，请检查卖家工作台权限')


class SellerProducts:
    """Per-request seller adapter. Local capability checks never contact the platform."""
    def __init__(self, ctx):
        self.ctx = ctx
        self.proof = ''
        self.quantity = None
        self.relist = None
        self.reason = ''
        self.verified = False

    def capabilities(self, item):
        if item.status == '已下架':
            return {'up': 'check'}
        return {'price': 'check', 'down': 'check'} if item.status == '在售' else {}

    def request(self, item, method, payload):
        account = self.ctx.db.get_shop_account(item.user_id, account_id=item.account_id)
        if (account is None or not account['enabled'] or account['generation'] != item.generation
                or account['status'] != 'ready' or account['last_error_code']
                or account['account_ref'] != item.account_ref or account['account_key'] != item.account_key):
            raise shop_sync.ShopSyncError('shop_changed', '店铺已变更')
        baseline, bound = shop_sync.parse_cookie_header(self.ctx.read_secret(item.user_id, 'cookies.txt', item.account_key))
        if shop_sync.account_ref(bound) != item.account_ref:
            raise shop_sync.ShopSyncError('shop_changed', '店铺已变更')
        # Use the same baseline-bound, domain-scoped session as normal shop sync.
        snapshot = self.ctx.read_secret(item.user_id, 'passport_cookies.lwp', item.account_key)
        try:
            active = latest_cookie_header(snapshot, baseline)
        except ValueError:
            raise shop_sync.ShopSyncError('cookie_invalid', '登录凭据异常，请重新授权店铺') from None
        header, cookies = shop_sync.parse_cookie_header(active)
        if shop_sync.account_ref(cookies) != item.account_ref:
            raise shop_sync.ShopSyncError('shop_changed', '店铺已变更')
        if method in (relist.DETAIL, relist.EDIT, relist.CATEGORY):
            result = shop_sync._request(header, cookies, method, payload, 'a21ybx.publish.0.0', pc_edit=True)
            if (isinstance(result, dict) and shop_sync._response_failure_code(result) == 'platform_error'
                    and 'FAIL_BIZ_PC_NOT_SUPPORT_PUBLISH_OR_EDIT' in str(result.get('ret', ''))):
                raise relist.Unavailable('该类目不支持网页编辑，无法直接上架')
        else:
            spm = 'a21yho.home.item.search' if method == SEARCH else 'a21ybx.item.0.0'
            result = shop_sync._request(header, cookies, method, payload, spm, seller=True)
        return shop_sync._classify_response(result)

    def offline_items(self, shop, page):
        body = self.request(shop, SEARCH, {'pageNo': page, 'pageSize': 20, 'bizType': 'commonPro',
                                           'itemStatus': '-2,-12', 'searchRequest': '{}'})
        rows, more = _search_page(body, page)
        found = {}
        for row in rows:
            if not isinstance(row, dict) or not relist.is_offline(row, listing=True):
                continue
            oid = str(row.get('itemId', ''))
            if not re.fullmatch(r'[1-9][0-9]{0,63}', oid) or not relist.is_current(row, oid, shop.account_ref):
                raise shop_sync.ShopSyncError('platform_error', '下架商品身份无法核实')
            title = row.get('title') or row.get('itemTitle')
            if isinstance(title, str) and title.strip():
                price = row.get('reservePrice', row.get('price', ''))
                found[oid] = (' '.join(title.split())[:160], str(price))
        return found, more

    def _verified_listing(self, item, *, on_sale=False):
        body = self.request(item, SEARCH, {
            'pageNo': 1, 'pageSize': 20, 'bizType': 'commonPro',
            'itemStatus': '0' if on_sale else '-2,-12',
            'searchRequest': json.dumps({'itemId': item.item_id}, separators=(',', ':')),
        })
        rows, _ = _search_page(body, 1)
        matches = [r for r in rows if isinstance(r, dict) and str(r.get('itemId')) == item.item_id]
        if len(matches) != 1 or not relist.is_current(matches[0], item.item_id, item.account_ref):
            return False
        row = matches[0]
        if on_sale:
            return relist.is_on_sale(item, row)
        return relist.is_offline(row) and allowed(row, 'up')

    def _prepare_relist(self, item):
        try:
            detail = self.request(item, relist.DETAIL, {'itemId': item.item_id})
            # PC edit forms can redact userId as "0". Require a separate match in
            # this merchant's editable listings, including at confirmation time.
            if str(detail.get('userId')) == '0':
                if not self._verified_listing(item):
                    raise relist.Unavailable('未能核实当前店铺的商品编辑权限')
                detail = {k: v for k, v in detail.items() if k != 'userId'}
            plan = relist.prepare(item, detail)
            query = relist.category_query(plan.form)
            if query is not None:
                relist.check_category(self.request(item, relist.CATEGORY, query))
            self.relist = plan
        except relist.Unavailable as exc:
            self.reason = str(exc)
            return False
        self.proof = self.relist.proof
        self.quantity = self.relist.quantity
        return True

    def probe(self, item, action):
        self.proof = ''
        self.quantity = None
        self.relist = None
        self.reason = ''
        self.verified = False
        if action == 'up' and item.status == '已下架':
            return self._prepare_relist(item)
        if action not in ('price', 'down') or item.status != '在售':
            return False
        body = self.request(item, SEARCH, {'pageNo': 1, 'pageSize': 20, 'bizType': 'commonPro',
            'searchRequest': json.dumps({'itemId': item.item_id}, separators=(',', ':'))})
        try:
            rows, _ = _search_page(body, 1)
        except shop_sync.ShopSyncError:
            return False
        matches = [r for r in rows if isinstance(r, dict) and str(r.get('itemId')) == item.item_id]
        if len(matches) != 1:
            return False
        row = matches[0]
        if str(row.get('itemStatus')) != '0' or not allowed(row, action):
            return False
        if action == 'price':
            if row.get('idleItemSkuList') != [] or row.get('skuList') or row.get('multiSku') not in (None, False):
                return False
            qty = str(row.get('quantity', ''))
            price = str(row.get('price', ''))
            if (not re.fullmatch(r'[0-9]{1,9}', qty) or not re.fullmatch(r'[0-9]{1,8}(?:\.[0-9]{1,2})?', price)
                    or not item.price or Decimal(price) != Decimal(item.price)):
                return False
            self.quantity = int(qty)
        fields = (item.account_ref, item.item_id, item.revision, action, self.quantity, item.price)
        self.proof = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
        return True

    def submit(self, item, action, *, price, request_id):
        if not self.proof:
            return False
        payload = {'itemId': item.item_id}
        if action == 'up':
            if not self.relist or self.relist.form['itemId'] != item.item_id:
                return False
            try:
                response = self.request(item, relist.EDIT, self.relist.payload())
            except relist.Unavailable:
                return False
            if (not isinstance(response, dict) or not relist.matches_owner(response, item.account_ref)
                    or str(response.get('itemId', item.item_id)) != item.item_id):
                return None
            if any(response.get(k) in (False, 'false') for k in ('success', 'isSuccess', 'data')):
                return False
            if any(str(response.get(k, '')).lower() not in ('', '0', '200', 'success') for k in ('code', 'errorCode')):
                return False
            # The PC edit form acknowledges an edit by returning the original itemId.
            # Only a subsequent read can confirm an on-sale status.
            accepted = 'itemId' in response or any(
                response.get(k) is True or response.get(k) == 'true' for k in ('success', 'isSuccess', 'data'))
            try:
                latest = self.request(item, relist.DETAIL, payload)
                if str(latest.get('userId')) == '0':
                    latest = {k: v for k, v in latest.items() if k != 'userId'}
                    self.verified = relist.is_on_sale(item, latest) and self._verified_listing(item, on_sale=True)
                else:
                    self.verified = relist.is_on_sale(item, latest)
            except (shop_sync.ShopSyncError, relist.Unavailable, OSError):
                self.verified = False
            return True if self.verified or accepted else None
        if action == 'price' and self.quantity is not None:
            payload.update(price=price, quantity=self.quantity)
            data = self.request(item, UPDATE, payload)
        elif action == 'down':
            data = self.request(item, OFFLINE, payload)
        else:
            return False
        if data.get('code') == 'success' and type(data.get('data')) is bool:
            return data['data']
        return None
