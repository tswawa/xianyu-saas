"""Offline API contract. Exercise the live app dependencies with fixture snapshots."""
from __future__ import annotations

import copy
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
TEMP = tempfile.TemporaryDirectory(prefix="product-actions-", ignore_cleanup_errors=True)
os.environ.update(SAAS_DB=str(Path(TEMP.name) / "control.db"),
                  SAAS_TENANTS_DIR=str(Path(TEMP.name) / "tenants"),
                  SAAS_TESTING="1", SAAS_RESTORE_WORKERS="0", SAAS_COOKIE_SECURE="0")
sys.path.insert(0, str(ROOT / "backend"))

import app  # noqa: E402
import relist  # noqa: E402
import shop_sync  # noqa: E402
from seller_products import SEARCH, SellerProducts  # noqa: E402
from shop_sync import extract_product  # noqa: E402

PATH = "/api/bot/products/actions"


def snapshot(ref, age=10):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime(time.time() - age))
    return {"version": 1, "account_ref": ref, "nickname": "测试店铺", "synced_at": stamp, "products": [
        extract_product({"itemId": "1001", "title": "商品一", "priceInfo": {"price": "¥20.5"},
                         "itemStatus": 0, "desc": "private-description"}, stamp),
        extract_product({"id": "1002", "title": "商品二", "price": "4", "itemStatus": 1}, stamp),
        extract_product({"id": "1003", "title": "商品三", "itemStatusStr": "已售出"}, stamp),
    ]}


def edit_form(**changes):
    return {
        'itemId': '1002', 'sellerId': '753', 'itemStatus': '-2', 'quantity': '6',
        'itemTextDTO': {'title': '商品二', 'desc': 'private-description', 'titleDescSeparate': 'true'},
        'itemCatDTO': {'catId': '80', 'leafId': '81'}, 'itemPriceDTO': {'priceInCent': '400'},
        'itemPostFeeDTO': {'onlyTakeSelf': 'false', 'postPriceInCent': '300'},
        'itemAddrDTO': {'city': 'private-city'}, 'imageInfoDOList': [{'url': 'https://example.test/1.jpg'}],
        'userRightsProtocols': [{'enable': 'true', 'serviceCode': 'test'}], 'redirectUrl': 'private-redirect',
        **changes,
    }


def sku(sid, color, price, quantity):
    return {'skuId': sid, 'propertyList': [{'propertyText': '颜色', 'valueText': color}],
            'quantity': quantity, 'priceInCent': price}


def success(data):
    return {'ret': ['SUCCESS::调用成功'], 'data': data}


class Contract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.uid = app.db.create_user("actions-owner", "local-fixture", role="owner")
        cls.other = app.db.create_user("actions-other", "local-fixture", role="owner")
        cls.shop = app.db.get_shop_account(cls.uid)["id"]
        app.db.create_shop_account(cls.uid, "second", "第二店铺")
        cls.client = TestClient(app.app)
        cls.client.headers.update({"Authorization": "Bearer " + app.db.create_token(cls.uid)})
        cls.other_headers = {"Authorization": "Bearer " + app.db.create_token(cls.other)}

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        app.db.con.close()
        TEMP.cleanup()

    def setUp(self):
        with app.db._lock, app.db.con:
            app.db.con.execute("DELETE FROM product_actions")
            app.db.con.execute("DELETE FROM product_offline")
        self.catalog = snapshot("bound-reference")
        app.db.update_shop_account(self.uid, account_ref="bound-reference", status="ready", last_error_code="")
        self.snapshots = {(self.uid, "default"): self.catalog, (self.uid, "second"): snapshot("second-reference"),
                          (self.other, "default"): snapshot("bound-reference")}
        self.start_patch(patch.object(app, "load_verified_snapshot", side_effect=lambda uid, key: self.snapshots.get((uid, key))))
        self.start_patch(patch.object(app, "_read_auth_status", return_value={"needs_human": False}))
        self.start_patch(patch.object(app, "sync_shop", side_effect=AssertionError("unexpected live sync")))
        self.start_patch(patch.object(shop_sync, "_request", side_effect=AssertionError("unexpected platform request")))
        self.start_patch(patch.object(app, "product_action_web", None, create=True))
        self.web = Mock()
        self.web.capabilities.side_effect = lambda p: {"price": True, "down": True} if p.item_id == "1001" else {"up": True}
        self.web.submit.return_value = True

    def start_patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def get(self, **kwargs):
        response = self.client.get(PATH, **kwargs)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertNotIn("reference", response.text)
        self.assertNotIn("private-description", response.text)
        self.assertNotIn("seller_url", response.text)
        self.assertTrue(all(mode in {"web", "check"} for item in response.json()["products"]
                            for mode in item["actions"].values()))
        return response.json()

    def preview(self, action="price", item_id="1001", **extra):
        body = {"revision": self.get()["revision"], "item_id": item_id, "action": action, **extra}
        response = self.client.post(PATH + "/preview", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["preview"]

    def unavailable(self, action="up", item_id="1002", **extra):
        body = {"revision": self.get()["revision"], "item_id": item_id, "action": action, **extra}
        query = "SELECT token, mode, state, confirmed_at FROM product_actions ORDER BY token"
        before = app.db.con.execute(query).fetchall()
        response = self.client.post(PATH + "/preview", json=body)
        self.assertEqual(response.status_code, 409, response.text)
        detail = response.json()["detail"]
        self.assertEqual(detail["code"], "action_unavailable")
        self.assertTrue(0 < len(detail["message"]) <= 40)
        self.assertNotRegex(response.text, "preview_token|seller_url|卖家中心|核对单|App|private-")
        self.assertEqual(app.db.con.execute(query).fetchall(), before)
        return detail["message"]

    def confirm(self, preview, status=200, headers=None, **extra):
        body = {"preview_token": preview["preview_token"], "confirmed": True, **extra}
        response = self.client.post(PATH + "/confirm", json=body, headers=headers)
        self.assertEqual(response.status_code, status, response.text)
        self.assertNotRegex(response.text, "private-error|seller_url|卖家中心|核对单|App")
        return response.json()

    def test_scoped_access_and_rebinding(self):
        self.assertEqual(TestClient(app.app).get(PATH).status_code, 401)
        self.assertEqual(self.client.get(PATH, headers={"X-Shop-Account": "missing"}).status_code, 404)
        with patch.object(app, "has_permission", return_value=False):
            self.assertEqual(self.client.get(PATH).status_code, 403)
        app.product_action_web = self.web
        p = self.preview("down")
        for headers in [{"X-Shop-Account": "second"}, self.other_headers]:
            self.confirm(p, status=404, headers=headers)
        self.confirm(p)
        for headers in [{"X-Shop-Account": "second"}, self.other_headers]:
            self.assertFalse(self.get(headers=headers)["records"])
        self.catalog["account_ref"] = "wrong"
        self.confirm(p, status=409)
        self.snapshots.clear()
        self.assertEqual(self.client.get(PATH).status_code, 409)

    def test_validation_and_confirmation(self):
        app.product_action_web = self.web
        body = {"item_id": "1001", "action": "price", "revision": self.get()["revision"]}
        invalid = [{"price": value} for value in (0, 3.1, True, "1.222", "-1", "0", "1e3", "NaN", "20.50", "100000000")]
        invalid.extend([{}, {"item_id": "../other"}, {"item_id": "9999"}, {"action": "up"},
                        {"item_id": "1002", "action": "down"}, {"item_id": "1003", "action": "down"},
                        {"action": "down", "price": "3"}, {"action": "delete"}, {"mode": "web", "price": "5"},
                        {"item_id": 1001, "price": "1"}, {"account_key": "second", "price": "2"}])
        for change in invalid:
            response = self.client.post(PATH + "/preview", json={**body, **change})
            self.assertIn(response.status_code, (400, 404, 409, 422), change)
        p = self.preview(price="0.01")
        self.confirm(p, 400, confirmed=False)
        self.confirm(p, 422, confirmed="true")
        self.confirm(p, 422, price="4.55")
        self.confirm(p, 422, action="up")
        self.assertFalse(self.get()["records"])
        self.web.submit.assert_not_called()

    def test_no_provider_and_legacy_previews_cannot_write(self):
        data = self.get()
        self.assertFalse(data["can_load_offline"])
        self.assertTrue(all(not p["actions"] for p in data["products"]))
        self.unavailable("price", "1001", price="18.1")
        self.unavailable()
        app.product_action_web = self.web
        old = self.preview("down")
        with app.db._lock, app.db.con:
            app.db.con.execute("UPDATE product_actions SET mode='seller'")
        self.confirm(old, 409)
        self.assertEqual(tuple(app.db.con.execute("SELECT state, confirmed_at FROM product_actions").fetchone()),
                         ("preview", None))
        with app.db._lock, app.db.con:
            app.db.con.execute("UPDATE product_actions SET state='manual',confirmed_at=?", (time.time(),))
        self.assertEqual(self.get()["records"], [])
        self.assertFalse(self.get()["products"][0]["needs_sync"])
        self.web.submit.assert_not_called()

    def test_submitted_changes_and_later_observations(self):
        app.product_action_web = self.web
        data = self.get()
        self.assertEqual(data["products"][0]["actions"], {"price": "web", "down": "web"})
        self.assertEqual(data["products"][2]["actions"], {})
        p = self.preview(price="18.1")
        self.assertEqual(p, self.preview(price="18.10"))
        self.assertEqual((p["mode"], p["before_value"], p["target"]), ("web", "20.50", "18.10"))
        receipt = self.confirm(p)
        self.assertEqual(receipt["record"]["state"], "submitted")
        self.assertTrue(self.confirm(p)["replayed"])
        self.assertEqual(self.get()["records"], [receipt["record"]])
        self.assertEqual(self.catalog["products"][0]["price"], "20.5")
        # Simulate a later user-initiated sync, including a truncated listing.
        later = snapshot("bound-reference", age=-5)
        self.snapshots[(self.uid, "default")] = later
        self.assertEqual(self.get()["records"][0]["check"], "different")
        later["products"][0]["price"] = "18.1"
        self.assertEqual(self.get()["records"][0]["check"], "matched")
        later["products"].pop(0)
        self.assertEqual(self.get()["records"][0]["check"], "unavailable")
        self.assertTrue(self.confirm(p)["replayed"])
        app.sync_shop.assert_not_called()

    def test_stale_and_expired_previews(self):
        app.product_action_web = self.web
        p = self.preview("up", "1002")
        self.catalog["products"][1]["price"] = "5"
        self.confirm(p, 409)
        p = self.preview("down")
        with app.db._lock, app.db.con:
            app.db.con.execute("UPDATE product_actions SET created_at=0")
        self.confirm(p, 409)
        self.assertNotEqual(self.preview("down")["preview_token"], p["preview_token"])
        self.web.submit.assert_not_called()

    def test_capability_must_still_apply(self):
        app.product_action_web = self.web
        web = self.preview("down")
        self.assertEqual(web["mode"], "web")
        self.web.capabilities.side_effect = lambda p: {"down": "true", "price": "check"}
        self.confirm(web, 409)
        self.assertEqual(self.get()["products"][0]["actions"], {})
        self.web.capabilities.side_effect = RuntimeError("private-error")
        self.confirm(web, 409)
        self.web.capabilities.side_effect = lambda p: {"down": True}
        app.db.update_shop_account(self.uid, status="restricted")
        self.confirm(web, 409)
        app.db.update_shop_account(self.uid, status="ready")
        self.catalog["synced_at"] = snapshot("bound-reference", age=3600)["synced_at"]
        self.assertEqual(self.get()["products"][0]["actions"], {})
        self.unavailable("down", "1001")
        self.web.submit.assert_not_called()

    def test_stale_snapshot_requires_live_evidence_and_ready_account(self):
        self.catalog["synced_at"] = snapshot("", age=3600)["synced_at"]
        app.product_action_web = SellerProducts(app)
        listing = {"itemId": "1001", "itemStatus": 0, "canOffline": True}
        with patch.object(SellerProducts, "request", return_value={"code": "success", "data": {
                "itemSearchResponseList": [listing]}}) as request:
            data = self.get()
            self.assertEqual(data["products"][0]["actions"], {"price": "check", "down": "check"})
            self.assertEqual(data["products"][1]["actions"], {"up": "check"})
            request.assert_not_called()
            p = self.preview("down")
            listing["canOffline"] = False
            self.confirm(p, 409)
            self.unavailable("down", "1001")
            app.db.update_shop_account(self.uid, status="restricted")
            restricted = self.get()
            self.assertFalse(restricted["can_load_offline"])
            self.assertTrue(all(not item["actions"] for item in restricted["products"]))
            self.confirm(p, 409)
            self.unavailable()
            self.assertEqual([call.args[1] for call in request.call_args_list], [SEARCH] * 3)
        self.assertEqual(self.get()["records"], [])

    def test_live_probe_must_supply_proof_and_safe_errors(self):
        app.product_action_web = SellerProducts(app)
        with patch.object(SellerProducts, "probe", return_value=True):
            self.unavailable("down", "1001")
            self.unavailable()
        error = shop_sync.ShopSyncError("verification_required", "闲鱼 App private-error")
        with patch.object(SellerProducts, "request", side_effect=error):
            self.assertIn("受限", self.unavailable())
            page = {"revision": self.get()["revision"], "page": 1}
            response = self.client.post(PATH + "/off-shelf", json=page)
            self.assertEqual(response.status_code, 409)
            self.assertNotRegex(response.text, "App|private-|seller_url")

    def test_web_acknowledgement_and_unknown_outcomes(self):
        app.product_action_web = self.web
        initial = copy.deepcopy(self.catalog)
        p = self.preview(price="19")
        alternate = self.preview("down")
        self.web.submit.assert_not_called()
        self.assertEqual(self.confirm(p)["record"]["state"], "submitted")
        self.assertTrue(self.confirm(p)["replayed"])
        self.confirm(alternate, 409)
        self.assertTrue(self.get()["products"][0]["needs_sync"])
        product, action = self.web.submit.call_args.args
        self.assertEqual((product.user_id, product.account_id, product.item_id, action), (self.uid, self.shop, "1001", "price"))
        self.web.submit.assert_called_once_with(product, "price", price="19.00", request_id=p["preview_token"])
        self.web.submit.side_effect = TimeoutError("private-error")
        up = self.preview("up", "1002")
        self.assertEqual(self.confirm(up)["record"]["state"], "unknown")
        self.assertTrue(self.confirm(up)["replayed"])
        self.assertEqual(self.web.submit.call_count, 2)
        self.assertEqual(self.catalog, initial)
        self.assertEqual(len(self.get()["records"]), 2)

    def test_web_rechecks_quantity_and_never_guesses_sku_or_action_permissions(self):
        from seller_products import SellerProducts, SEARCH, UPDATE, OFFLINE
        app.product_action_web = SellerProducts(app)
        listing = dict(itemId='1001', itemStatus=0, price='20.50', quantity=4,
                       idleItemSkuList=[], canUpdatePrice=True, canOffline=True)
        writes = []
        def request(item, method, body):
            if method == SEARCH:
                return {'code': 'success', 'data': {'itemSearchResponseList': [listing]}}
            writes.append((method, body))
            return {'code':'success','data':True}
        with patch.object(SellerProducts, 'request', side_effect=request):
            self.assertEqual(self.get()['products'][0]['actions']['price'], 'check')
            preview = self.preview(price='19')
            self.assertEqual((preview['mode'], preview['quantity']), ('web', 4))
            listing['quantity'] = 3
            self.confirm(preview, 409)
            listing['idleItemSkuList'] = [{'skuId': '13'}]
            self.unavailable('price', '1001', price='19')
            listing['idleItemSkuList'] = []
            listing.pop('canUpdatePrice')
            self.unavailable('price', '1001', price='19')
            listing['canUpdatePrice'] = True
            fresh = self.preview(price='19')
            self.assertNotEqual(fresh['preview_token'], preview['preview_token'])
            self.assertEqual(writes, [])
            self.assertEqual(self.confirm(fresh)['record']['state'], 'submitted')
            self.assertTrue(self.confirm(fresh)['replayed'])
            self.assertEqual(writes, [(UPDATE, {'itemId':'1001', 'quantity':3, 'price':'19.00'})])
            self.assertNotIn(OFFLINE, [m for m, _ in writes])

    def test_web_down_requires_recent_explicit_permission(self):
        from seller_products import SellerProducts, SEARCH, OFFLINE
        app.product_action_web = SellerProducts(app)
        listing = dict(itemId='1001', itemStatus=0, buttonList=[{'name':'下架','enabled':True}])
        def request(item, method, body):
            if method == SEARCH:
                return {'code':'success', 'data':{'itemSearchResponseList':[listing]}}
            self.assertEqual((method,body),(OFFLINE, {'itemId':'1001'}))
            return {'code':'success','data':True}
        with patch.object(SellerProducts, 'request', side_effect=request) as send:
            p = self.preview('down')
            listing['buttonList'][0]['enabled'] = False
            self.confirm(p,409)
            self.assertEqual(send.call_count,2)
            listing['buttonList'][0]['enabled'] = True
            self.assertEqual(self.confirm(p)['record']['state'],'submitted')
            self.assertEqual(send.call_count,4)

    def seller_api(self, *responses):
        ref = shop_sync.account_ref({'unb': '753'})
        self.catalog['account_ref'] = ref
        app.db.update_shop_account(self.uid, account_ref=ref)
        app.product_action_web = SellerProducts(app)
        self.start_patch(patch.object(app, 'read_secret', return_value='unb=753; _m_h5_tk=fixture_1'))
        request = Mock(side_effect=responses)
        self.start_patch(patch.object(shop_sync, '_request', request))
        return request

    def test_relist_original_item_and_read_back_once(self):
        form = edit_form()
        request = self.seller_api(success(form), success(form), success({'itemId': '1002'}),
                                  success(edit_form(itemStatus='0')))
        initial = copy.deepcopy(self.catalog)
        self.assertEqual(self.get()['products'][1]['actions']['up'], 'check')
        request.assert_not_called()
        preview = self.preview('up', '1002')
        self.assertEqual(request.call_count, 1)
        self.assertEqual((preview['mode'], preview['quantity']), ('web', 6))
        self.assertEqual(preview['relist'], {'price_min': '4.00', 'price_max': '4.00', 'sku_count': 0, 'image_count': 1})
        self.assertNotIn('private-', str(preview))
        self.confirm(preview, 422, quantity=9)
        self.confirm(preview, 400, confirmed=False)
        self.confirm(preview, 404, headers={'X-Shop-Account': 'second'})
        record = self.confirm(preview)['record']
        self.assertEqual((record['state'], record['check']), ('verified', 'matched'))
        self.assertTrue(self.confirm(preview)['replayed'])
        self.assertEqual([c.args[2] for c in request.call_args_list], [relist.DETAIL, relist.DETAIL, relist.EDIT, relist.DETAIL])
        for call in request.call_args_list:
            self.assertTrue(call.kwargs['pc_edit'])
            if call.args[2] == relist.DETAIL:
                self.assertEqual(call.args[3], {'itemId': '1002'})
        payload = request.call_args_list[2].args[3]
        self.assertEqual((payload['itemId'], payload['sourceId'], payload['itemStatus']), ('1002', '1002', '0'))
        self.assertTrue(payload['uniqueCode'].isdigit())
        self.assertNotIn('redirectUrl', payload)
        self.assertNotIn('sellerId', payload)
        for field in ('itemCatDTO', 'itemPriceDTO', 'itemAddrDTO', 'imageInfoDOList', 'quantity'):
            self.assertEqual(payload[field], form[field])
        self.assertEqual(payload['itemTextDTO'], {**form['itemTextDTO'], 'titleDescSeparate': True})
        self.assertIs(payload['itemPostFeeDTO']['onlyTakeSelf'], False)
        self.assertIs(payload['userRightsProtocols'][0]['enable'], True)
        self.assertEqual(form, edit_form())
        self.assertEqual(self.catalog, initial)
        self.assertEqual(self.get()['products'][1]['actions'], {})
        self.assertNotIn('private-', str(tuple(app.db.con.execute('SELECT * FROM product_actions').fetchone())))

    def test_relist_preserves_zero_stock_variants_and_images(self):
        rows = [sku('10', '蓝', '400', 0), sku('11', '红', 525, '3')]
        images = [{'property': rows[0]['propertyList'][0], 'url': 'https://example.test/blue.jpg'}]
        form = edit_form(itemSkuList=rows, propertyImageList=images, quantity='1', itemPriceDTO={'origPriceInCent': '0'})
        changed = copy.deepcopy(form)
        changed['itemSkuList'][1]['quantity'] = '4'
        request = self.seller_api(success(form), success(changed), success(form), success(form),
                                  success({'itemId': '1002'}), success(form))
        p = self.preview('up', '1002')
        self.assertEqual((p['mode'], p['quantity']), ('web', 3))
        self.assertEqual(p['relist'], {'sku_count': 2, 'price_min': '4.00', 'price_max': '5.25', 'image_count': 1})
        self.confirm(p, 409)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(self.confirm(self.preview('up', '1002'))['record']['state'], 'submitted')
        payload = request.call_args_list[4].args[3]
        self.assertEqual((payload['itemSkuList'], payload['quantity'], payload['propertyImageList']), (rows, '1', images))
        self.assertEqual(payload['itemProperties'][0]['propertyValues'][0]['propertyValueImg']['url'], images[0]['url'])
        self.assertNotIn('itemProperties', form)

    def test_relist_refuses_unsafe_forms_and_unsupported_category(self):
        original = edit_form()
        variants = [dict(itemStatus=0), dict(itemStatus='2'), dict(itemStatusDesc='已售出'), dict(isSold=True),
                    dict(itemId='1001'), dict(sellerId='127'), dict(canEdit=False), dict(canPublish='false'),
                    dict(quantity='0'), dict(quantity=True), dict(itemPriceDTO={'priceInCent': '410'}),
                    dict(itemTextDTO={'title': '已改名', 'desc': 'x'}), dict(imageInfoDOList=[]), dict(itemCatDTO=None),
                    dict(itemAddrDTO={}), dict(itemPostFeeDTO=None), dict(videoInfoDTO={'url': 'test'}),
                    dict(multiSku=True), dict(itemSkuList=[{'quantity': '2'}]),
                    dict(itemSkuList=[sku('1', '红', '400', 0)]),
                    dict(itemSkuList=[sku('1', '红', '400', 2), sku('1', '蓝', '500', 3)]),
                    dict(itemSkuList=[sku('1', '红', '400', 2)], itemProperties=[{'propertyName': '尺寸'}]),
                    dict(asyncSecurityInfo={'securityStrategyHitResult': {'FORBIDDEN': ['private-error']}})]
        unsupported = {'ret': ['FAIL_BIZ_PC_NOT_SUPPORT_PUBLISH_OR_EDIT::private-error']}
        request = self.seller_api(*(success({**original, **variant}) for variant in variants), unsupported)
        for change in variants:
            with self.subTest(change=change):
                self.unavailable()
        self.assertIn('不支持网页编辑', self.unavailable())
        self.assertEqual(self.get()['records'], [])
        self.assertTrue(all(c.args[2] == relist.DETAIL for c in request.call_args_list))

    def test_relist_rechecks_entire_form_and_cookie_before_writing(self):
        source = edit_form()
        changed = [dict(quantity='7'), dict(itemTextDTO={**source['itemTextDTO'], 'desc': 'changed'}),
                   dict(imageInfoDOList=[{'url': 'https://example.test/changed.jpg'}]), dict(canEdit=False),
                   dict(itemStatus='0'), dict(itemAddrDTO={'city': 'changed'}), dict(itemPriceDTO={'priceInCent': '390'})]
        request = self.seller_api(success(source), *(success(edit_form(**fields)) for fields in changed))
        p = self.preview('up', '1002')
        for _ in changed:
            self.confirm(p, 409)
        app.read_secret.return_value = 'unb=999; _m_h5_tk=fixture_2'
        self.confirm(p, 409)
        self.assertEqual([c.args[2] for c in request.call_args_list], [relist.DETAIL] * (1 + len(changed)))
        self.assertEqual(self.get()['records'], [])

    def test_relist_timeout_is_never_retried(self):
        request = self.seller_api(success(edit_form()), success(edit_form()), TimeoutError('private-error'))
        p = self.preview('up', '1002')
        self.assertEqual(self.confirm(p)['record']['state'], 'unknown')
        self.assertTrue(self.confirm(p)['replayed'])
        self.assertTrue(self.get()['products'][1]['needs_sync'])
        self.assertEqual([c.args[2] for c in request.call_args_list], [relist.DETAIL, relist.DETAIL, relist.EDIT])

    def test_relist_different_item_is_not_an_acknowledgement(self):
        request = self.seller_api(success(edit_form()), success(edit_form()), success({'itemId': '1003', 'success': True}))
        p = self.preview('up', '1002')
        self.assertEqual(self.confirm(p)['record']['state'], 'unknown')
        self.assertTrue(self.confirm(p)['replayed'])
        self.assertEqual(request.call_count, 3)

    def test_relist_readback_cannot_verify_sold_out_or_other_seller(self):
        from types import SimpleNamespace
        item = SimpleNamespace(item_id='1002', account_ref=shop_sync.account_ref({'unb': '753'}))
        for override in [{'quantity': '0'}, {'itemId': '1003'}, {'ownerId': '777'}, {'isSold': True},
                         {'itemStatusDesc': '审核中'}, {'success': False}, {'itemSkuList': [sku('1', '红', '400', 0)]}]:
            with self.subTest(override=override):
                self.assertFalse(relist.is_on_sale(item, edit_form(itemStatus='0', **override)))

    def test_redacted_owner_requires_enabled_edit_on_exact_seller_listing(self):
        listing = {'itemId': '1002', 'itemStatus': '-2', 'itemStatusDesc': '下架',
                   'itemOperationInfo': {'operateItemList': [{'operateType': 'itemEdit', 'operateName': '编辑'}]}}
        def page(row):
            return success({'code': 'success', 'data': {'itemSearchResponseList': [row]}})
        detail = success(edit_form(userId='0'))
        request = self.seller_api(detail, page(dict(listing, itemId='1001')), detail, page(listing),
                                  detail, page(dict(listing, canEdit=False)))
        with patch('seller_products.latest_cookie_header', return_value='unb=753; _m_h5_tk=fresh_1'):
            self.unavailable()
            p = self.preview('up', '1002')
            self.assertEqual(p['mode'], 'web')
            self.confirm(p, 409)
        self.assertEqual([c.args[2] for c in request.call_args_list], [relist.DETAIL, SEARCH] * 3)
        self.assertTrue(all(c.args[1]['_m_h5_tk'] == 'fresh_1' for c in request.call_args_list))
        with patch('seller_products.latest_cookie_header', return_value='unb=999; _m_h5_tk=wrong_1'):
            self.confirm(p, 409)
        self.assertEqual(request.call_count, 6)

    def test_pc_edit_category_check_on_preview_and_confirmation(self):
        form = edit_form(itemCatDTO={'catId': '80', 'channelCatId': '125', 'catName': '虚拟商品'})
        standard = {'cardType': '20401', 'cardData': {'propertyId': '-10000'}}
        supported = success({'cardList': [standard]})
        unsupported = success({'cardList': [standard, {'cardType': '7001', 'cardData': {}}]})
        request = self.seller_api(success(form), supported, success(form), unsupported, success(form), unsupported)
        p = self.preview('up', '1002')
        self.assertEqual(p['mode'], 'web')
        refusal = self.confirm(p, 409)['detail']
        self.assertEqual(refusal['code'], 'action_unavailable')
        self.assertIn('不支持编辑此分类', self.unavailable())
        self.assertEqual(self.get()['records'], [])
        self.assertEqual([c.args[2] for c in request.call_args_list], [relist.DETAIL, relist.CATEGORY] * 3)
        query = request.call_args_list[1].args[3]
        self.assertEqual(query['channelCatId'], '125')
        self.assertNotIn('itemAddrDTO', query)
        self.assertNotIn('userId', query)
        for result in [{}, {'cardList': []}, {'cardList': [{}]},
                       {'cardList': [{'cardType': '20401', 'cardData': {'isBook': 'true'}}]}]:
            with self.assertRaises(relist.Unavailable):
                relist.check_category(result)

    def test_rejected_relist_can_show_classification_without_replaying(self):
        form = edit_form(itemCatDTO={'catId': '80', 'channelCatId': '125'})
        supported = success({'cardList': [{'cardType': '20401', 'cardData': {}}]})
        unsupported = success({'cardList': [{'cardType': '7001', 'cardData': {}}]})
        request = self.seller_api(success(form), supported, success(form), supported, success({'success': False}),
                                  success(form), unsupported, success(form), supported)
        preview = self.preview('up', '1002')
        self.assertEqual(self.confirm(preview)['record']['state'], 'rejected')
        self.assertIn('不支持编辑此分类', self.unavailable())
        self.assertIn('已有记录', self.unavailable())
        self.assertTrue(self.confirm(preview)['replayed'])
        self.assertEqual(sum(c.args[2] == relist.EDIT for c in request.call_args_list), 1)

    def test_relist_rejection_overrides_transport_success(self):
        request = self.seller_api(success(edit_form()), success(edit_form()), success({'itemId': '1002', 'success': False}))
        p = self.preview('up', '1002')
        self.assertEqual(self.confirm(p)['record']['state'], 'rejected')
        self.assertTrue(self.confirm(p)['replayed'])
        self.assertEqual(request.call_count, 3)

    def test_off_shelf_page_scoped_and_expires(self):
        items = [{'itemId': '2001', 'itemStatus': '1', 'title': '商品二', 'reservePrice': '4'},
                 {'itemId': '2002', 'itemStatus': '1', 'title': '已卖', 'itemStatusDesc': '已售出'},
                 {'itemId': '2003', 'itemStatus': '0', 'title': '在卖'}]
        page = {'itemSearchResponseList': items, 'currentPage': '1', 'hasNextPage': 'true'}
        new_item = edit_form(itemId='2001')
        request = self.seller_api(success({'code': 'success', 'data': {'itemSearchResponseList': page}}),
                                  success({'code': 'success', 'data': {'itemSearchResponseList': []}}), success(new_item))
        self.catalog['synced_at'] = snapshot('', age=3600)['synced_at']
        overview = self.get()
        self.assertTrue(overview['can_load_offline'])
        self.assertEqual(overview['products'][1]['actions'], {'up': 'check'})
        body = {'revision': overview['revision'], 'page': 1}
        for overrides, status in [({'page': 0}, 422), ({'page': True}, 422), ({'revision': '0' * 64}, 409)]:
            self.assertEqual(self.client.post(PATH + '/off-shelf', json={**body, **overrides}).status_code, status)
        request.assert_not_called()
        self.assertEqual(self.client.post(PATH + '/off-shelf', json=body).json(), {'item_ids': ['2001'], 'more': True})
        self.assertEqual(self.client.post(PATH + '/off-shelf', json={**body, 'page': 2}).json(), {'item_ids': [], 'more': False})
        self.assertEqual(request.call_args.args[2], SEARCH)
        self.assertEqual(request.call_args.args[3]['itemStatus'], '-2,-12')
        self.assertTrue(request.call_args.kwargs['seller'])
        self.assertEqual(len(self.get()['products']), 4)
        self.assertEqual(len(self.get(headers={'X-Shop-Account': 'second'})['products']), 3)
        self.assertEqual(len(self.get(headers=self.other_headers)['products']), 3)
        item = self.get()['products'][-1]
        self.assertEqual((item['item_id'], item['actions']['up'], item['price']), ('2001', 'check', '4.00'))
        p = self.preview('up', '2001')
        self.assertEqual(p['mode'], 'web')
        with app.db._lock, app.db.con:
            app.db.con.execute('UPDATE product_offline SET observed_at=0')
        self.confirm(p, 404)
        self.assertEqual(self.get()['products'], overview['products'])
        self.assertEqual(request.call_count, 3)

    def test_lease_and_rejection(self):
        app.product_action_web = self.web
        p = self.preview("down")
        key = f"shop-connect:{self.uid}:{self.shop}"
        self.assertEqual(app.db.acquire_control_lease(key, "other", lease_seconds=30, cooldown_seconds=0), "acquired")
        try:
            self.confirm(p, 409)
            self.web.submit.assert_not_called()
        finally:
            app.db.release_control_lease(key, "other")
        self.web.submit.return_value = False
        self.assertEqual(self.confirm(p)["record"]["state"], "rejected")
        self.assertTrue(self.confirm(p)["replayed"])
        self.web.submit.assert_called_once()


if __name__ == "__main__":
    unittest.main()
