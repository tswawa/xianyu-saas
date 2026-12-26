"""Synthetic responses only. Run from worker with unittest discovery."""

import json
import unittest
from unittest.mock import Mock

import requests

from seller_reader import read_metrics, read_orders, read_rating_target, read_ratings, read_refunds, submit_rating
from XianyuApis import XianyuApiError, XianyuApis, XianyuAuthenticationError


class SellerReaderTest(unittest.TestCase):
    def setUp(self):
        self.api = XianyuApis(trade_max_attempts=3, sleep_func=Mock())
        self.addCleanup(self.api.session.close)
        self.post = self.api.session.post = Mock()

    def respond(self, data, ret="SUCCESS::ok"):
        response = Mock(status_code=200)
        response.json.return_value = {"ret": [ret], "data": data}
        self.post.return_value = response

    def page(self, *items, key="module", more="false", total="1"):
        self.respond({key: {"items": list(items), "nextPage": more, "totalCount": total}})

    def payload(self, name):
        call = self.post.call_args
        self.assertEqual(call.args, (f"https://h5api.m.goofish.com/h5/{name}/1.0/",))
        self.assertEqual(call.kwargs["params"]["api"], name)
        self.assertEqual(call.kwargs["headers"], XianyuApis.SELLER_ORIGIN_HEADERS)
        return json.loads(call.kwargs["data"]["data"])

    def test_orders_preserve_amount_identity_pagination_and_china_time(self):
        self.page({
            "commonData": {"orderId": 9900000000000000001, "itemId": "5", "orderStatus": "交易成功",
                           "inRefund": "false", "createTime": "2024-01-01 08:00:00", "endTime": 1704067210123},
            "itemInfoVO": {"title": "一份样品", "itemId": 5},
            "priceVO": {"totalPrice": "12.30", "buyNum": 3},
            "buyerInfoVO": {"buyerId": 12, "userNick": "private"},
        }, more="true", total="123")
        self.assertEqual(read_orders(self.api, 2, 20), {
            "items": [{"order_id": "9900000000000000001", "item_id": "5", "buyer_id": "12",
                       "title": "一份样品", "state": "completed", "amount": "12.30", "quantity": 3,
                       "created_at": 1704067200, "completed_at": 1704067210, "refund": "none"}],
            "next_page": True, "total_count": 123,
        })
        body = self.payload("mtop.taobao.idle.trade.merchant.sold.get")
        self.assertEqual((body["queryCode"], body["pageNumber"], body["rowsPerPage"]), ("ALL", 2, 20))

    def test_payment_requires_explicit_consistent_seller_time(self):
        for state, stamp, expected in [('待付款', 1800000000, None), ('待发货', '1800000000000', 1800000000),
                                       ('已发货', None, None), ('交易成功', 'bad', None), ('交易成功', 1600000000, None)]:
            self.page({'commonData':{'orderId':'1001','orderStatus':state,'paySuccessTime':stamp,'createTime':1700000000}})
            self.assertEqual(read_orders(self.api,1,10)['items'][0].get('paid_at'), expected)

    def test_order_status_and_refund_are_independent(self):
        for value, expected in [("待付款", "awaiting_payment"), ("NOT_SHIP", "awaiting_shipment"),
                                ("已发货", "shipped"), ("TRADE_CLOSED", "closed"), (2, "unknown")]:
            with self.subTest(status=value):
                self.page({"commonData": {"orderId": 7, "orderStatus": value, "inRefund": "true",
                                          "endTime": 1700000000}})
                row = read_orders(self.api, 1, 10, "REFUND")["items"][0]
                self.assertEqual(row, {"order_id": "7", "refund": "active", "state": expected})
                self.assertEqual(self.payload("mtop.taobao.idle.trade.merchant.sold.get")["queryCode"], "REFUND")

    def test_malformed_optional_order_values_never_become_defaults(self):
        for amount in (True, "-5", "1e3", "NaN", "5.123", "￥9.00", None):
            self.page({"commonData": {"orderId": 28, "createTime": "yesterday", "inRefund": "0"},
                       "priceVO": {"totalPrice": amount, "buyNum": True, "unitPrice": "7.99"}}, total="?")
            self.assertEqual(read_orders(self.api, 1, 20), {
                "items": [{"order_id": "28", "state": "unknown", "refund": "unknown"}],
                "next_page": False, "total_count": None,
            })

    def test_identity_must_be_unambiguous(self):
        for bad in (False, 0, -1, "07", "１２", "1 ", 1.0, None, "8" * 65):
            self.page({"commonData": {"orderId": bad}})
            with self.assertRaisesRegex(XianyuApiError, "response_invalid"):
                read_orders(self.api, 1, 20)
        for reader, item, key in [
            (read_orders, {"commonData": {"orderId": 4, "itemId": 2}, "itemInfoVO": {"itemId": 3}}, "module"),
            (read_ratings, {"merchantCommonData": {"orderId": 5}, "commonData": {"orderId": 6}}, "module"),
            (read_refunds, {"refundInfoVO": {"refundId": 15}, "orderId": 1}, "data"),
            (read_ratings, {"rateItemVOList": [{"rateId": 11}]}, "module"),
        ]:
            self.page(item, key=key)
            with self.assertRaisesRegex(XianyuApiError, "response_invalid"):
                reader(self.api, 1, 20)

    def test_ratings_use_explicit_roles_and_exclude_feedback(self):
        self.page({
            "merchantCommonData": {"orderId": "17", "orderStatus": "TRADE_SUCCESS", "itemId": 10,
                                   "sellerRateStatus": "4", "inRefund": False, "finishTime": "2024-01-01 08:00:00"},
            "merchantBuyerVO": {"buyerId": 31}, "merchantItemVO": {"title": "Test"},
            "rateItemVOList": [{"seller": "false", "rate": "0", "feedBack": "private"},
                               {"seller": True, "rate": -1}],
        })
        result = read_ratings(self.api, 3, 20)
        self.assertEqual(result["items"], [{"order_id": "17", "item_id": "10", "buyer_id": "31",
                                            "title": "Test", "completed_at": 1704067200, "state": "completed",
                                            "refund": "none", "seller_rating": "rated", "buyer_rated": True,
                                            "level_selectable": False}])
        self.assertEqual(self.payload("mtop.taobao.idle.merchant.rate.list"), {
            "queryType": "ORDER", "rateSearchParam": {"queryCode": "ALL"}, "pageNumber": 3, "rowsPerPage": 20,
        })

    def test_no_eligibility_inference_from_completion_or_buyer_review(self):
        for entries, buyer in [([], None), ([{"seller": "?", "rate": 1}], None),
                               ([{"seller": False, "rate": 1}], True),
                               ([{"seller": "false", "rate": "-1", "feedBack": "ta在交易成功后未做出评价内容"}], False)]:
            self.page({"merchantCommonData": {"orderId": 23, "orderStatus": "TRADE_SUCCESS", "sellerRateStatus": "5"},
                       "rateItemVOList": entries})
            item = read_ratings(self.api, 1, 20)["items"][0]
            self.assertEqual(item["seller_rating"], "unknown")
            self.assertIs(item["buyer_rated"], buyer)

    def test_rating_requires_explicit_permission_and_consistent_transaction(self):
        common = {"orderId": 98, "orderStatus": "TRADE_SUCCESS", "inRefund": "false"}
        for data, controls, entries, expected in [
            (common, {}, [], "unknown"),
            (common, {"canRate": "true"}, [], "eligible"),
            (dict(common, canRate=True), {}, [], "eligible"),
            (common, {"canRate": False}, [], "ineligible"),
            (common, {"canRate": 1}, [], "unknown"),
            (common, {"canRate": True}, [{"seller": "true", "rate": "0"}], "rated"),
            (common, {"canRate": True}, [{"seller": "?", "rate": "1"}], "unknown"),
            (dict(common, inRefund="true"), {"canRate": True}, [], "unknown"),
            (dict(common, orderStatus=4), {"canRate": True}, [], "unknown"),
            (common, {"rightVO": {"btnList": [{"name": "去评价", "disabled": "true"}]}}, [], "ineligible"),
            (common, {"rightVO": {"btnList": [{"name": "查看评价"}]}}, [], "unknown"),
        ]:
            with self.subTest(common=data, controls=controls, entries=entries):
                self.page({"merchantCommonData": data, "rateItemVOList": entries, **controls})
                row = read_ratings(self.api, 1, 20)["items"][0]
                self.assertEqual(row["seller_rating"], expected)
                if data["orderStatus"] == 4:
                    self.assertEqual(row["state"], "unknown")

    def test_web_rate_action_disablement_and_level_availability(self):
        for action, status, expected in [
            ({'tradeAction':'RATE','buttonDisable':False},5,'eligible'),
            ({'tradeAction':'RATE','name':'评价','buttonDisable':'false'},'5','eligible'),
            ({'tradeAction':'RATE','name':'去评价','buttonDisable':True},5,'ineligible'),
            ({'tradeAction':'RATE','name':'去评价','buttonDisable':'true'},5,'ineligible'),
            ({'tradeAction':'RATE','name':'去评价','buttonDisable':False},4,'ineligible'),
            ({'tradeAction':'VIEW_RATE','name':'去评价'},5,'unknown'),
            ({'tradeAction':'OTHER','name':'去评价'},5,'unknown'),
        ]:
            common = {'orderId':'123','orderStatus':'交易成功','inRefund':False,'sellerRateStatus':status}
            self.page({'commonData':common,'rightVO':{'btnList':[action]}})
            row = read_orders(self.api,1,20)['items'][0]
            self.assertEqual(row['order_permission'], expected)
        self.page({'commonData':common})
        self.assertNotIn('order_permission', read_orders(self.api,1,20)['items'][0])

    def test_preflight_blocks_unknown_or_conflicting_grade_mode(self):
        for order_mode, rating_mode in [(None,None), ('5','4'), (4,5), (4,4)]:
            common = {'orderId':'123','orderStatus':'交易成功','inRefund':False}
            sold, rated = common.copy(), common.copy()
            if order_mode is not None:
                sold['sellerRateStatus'] = order_mode
            if rating_mode is not None:
                rated['sellerRateStatus'] = rating_mode
            self.page({'commonData':sold,'rightVO':{'btnList':[{'tradeAction':'RATE'}]}})
            order = self.post.return_value
            self.page({'merchantCommonData':rated,'rateItemVOList':[]})
            self.post.side_effect = [order,self.post.return_value]
            self.assertFalse(read_rating_target(self.api, '123')['level_selectable'])

    def test_rating_target_matches_second_page_and_exact_filtered_order(self):
        sold = {"orderId": 8, "itemId": 95, "orderStatus": "交易成功", "inRefund": False, "sellerRateStatus": "5"}
        self.page({"commonData": sold, "buyerInfoVO": {"buyerId": "11"}})
        order = self.post.return_value
        self.page({"merchantCommonData": {"orderId": "88"}}, more="true", total="21")
        first = self.post.return_value
        self.page({"merchantCommonData": dict(sold, orderStatus="TRADE_SUCCESS", finishTime="2024-01-01 08:00:00"),
                   "merchantBuyerVO": {"buyerId": 11}, "rateItemVOList": [{"seller": "false", "rate": 1}],
                   "rightVO": {"btnList": [{"name": "去评价"}]}}, total="21")
        self.post.side_effect = [order, first, self.post.return_value]
        target = read_rating_target(self.api, "8")
        self.assertEqual(target, {"order_id": "8", "item_id": "95", "buyer_id": "11", "state": "completed",
                                  "refund": "none", "seller_rating": "eligible", "buyer_rated": True,
                                  "completed_at": 1704067200, "level_selectable": True})
        calls = [json.loads(call.kwargs["data"]["data"]) for call in self.post.call_args_list]
        self.assertEqual((calls[0]["queryCode"], calls[0]["orderIds"]), ("TRADE_SUCCESS", "8"))
        self.assertEqual([payload["pageNumber"] for payload in calls[1:]], [1, 2])

    def test_order_button_can_supply_missing_permission_but_cannot_override_negative(self):
        common = {'orderId': 8, 'itemId': 95, 'orderStatus': '交易成功', 'inRefund': False, 'sellerRateStatus':5}
        self.page({'commonData':common, 'rightVO':{'btnList':[{'name':'去评价'}]}})
        sold = self.post.return_value
        self.page({'merchantCommonData':common,'rateItemVOList':[]})
        absent = self.post.return_value
        self.page({'merchantCommonData':common,'canRate':False})
        self.post.side_effect = [sold, absent, sold, self.post.return_value]
        self.assertEqual(read_rating_target(self.api, 8)['seller_rating'], 'eligible')
        self.assertEqual(read_rating_target(self.api, 8)['seller_rating'], 'ineligible')

    def test_buyer_first_requires_both_seller_permission_and_real_buyer_entry(self):
        common = {'orderId': 8, 'orderStatus': '交易成功', 'inRefund': False, 'sellerRateStatus':5}
        self.page({'commonData':common, 'rightVO':{'btnList':[{'name':'去评价'}]}})
        sold = self.post.return_value
        self.page({'merchantCommonData':common,'rateItemVOList':[{'seller':False,'rate':1}]})
        reviewed = self.post.return_value
        self.page({'merchantCommonData':common,'rateItemVOList':[{'seller':'?', 'rate':1}]})
        self.post.side_effect = [sold, reviewed, sold, self.post.return_value]
        target = read_rating_target(self.api, 8)
        self.assertIs(target['buyer_rated'], True)
        self.assertEqual(target['seller_rating'], 'eligible')
        self.assertEqual(read_rating_target(self.api, 8)['seller_rating'], 'unknown')

    def test_preflight_refuses_mismatch_duplicates_and_refund(self):
        sold = {"orderId": "7", "itemId": "42", "orderStatus": "交易成功", "inRefund": False}
        self.page({"commonData": sold})
        self.assertIsNone(read_rating_target(self.api, 6))
        order = self.post.return_value
        self.page({"commonData": sold}, {"commonData": sold}, total=2)
        with self.assertRaisesRegex(XianyuApiError, "response_invalid"):
            read_rating_target(self.api, 7)
        self.page({"merchantCommonData": dict(sold, inRefund=True), "canRate": True})
        refund = self.post.return_value
        self.page({"merchantCommonData": dict(sold, itemId=76), "canRate": True})
        self.post.side_effect = [order, refund, order, self.post.return_value]
        self.assertIsNone(read_rating_target(self.api, 7))
        with self.assertRaisesRegex(XianyuApiError, "response_invalid"):
            read_rating_target(self.api, 7)

    def test_refund_uses_data_data_and_excludes_order_price_and_refund_time(self):
        self.page({
            "commonData": {"orderId": 38, "itemId": 49, "orderStatus": "未发货退款", "refundStatus": "REFUND_APPLYING"},
            "buyerInfoVO": {"buyerId": "13"}, "itemVO": {"title": "盒子"},
            "priceVO": {"buyNum": "2", "refundFee": "5.20", "auctionPrice": "4.40"},
            "refundInfoVO": {"refundId": "484", "refundStatus": "等待卖家处理", "gmtCreate": "2024-01-05 00:00:00"},
        }, key="data", more="false", total="25")
        self.assertEqual(read_refunds(self.api, 2, 20), {
            "items": [{"order_id": "38", "item_id": "49", "buyer_id": "13", "title": "盒子",
                       "quantity": 2, "refund": "active"}], "next_page": False, "total_count": 25,
        })
        self.assertEqual(self.payload("mtop.taobao.idle.merchant.refund.list"), {
            "pageNumber": 2, "rowsPerPage": 20, "queryType": "refund", "refundSearchParam": {"queryCode": "ALL"},
        })

    def test_refund_outcome_requires_explicit_status(self):
        for label, outcome in [("退款成功", "refunded"), ("退款已撤销", "withdrawn"), ("退款关闭", "unknown")]:
            self.page({"commonData": {"orderId": 44}, "refundInfoVO": {"refundStatus": label}}, key="data")
            self.assertEqual(read_refunds(self.api, 1, 20)["items"][0]["refund"], outcome)

    def test_page_validation_and_errors(self):
        for reader in (read_orders, read_ratings, read_refunds):
            for args in [(True, 15), (0, 20), (1, 51), (10_001, 1)]:
                with self.assertRaises(ValueError):
                    reader(self.api, *args)
        self.post.assert_not_called()
        for data in ({}, {"module": {"items": {}, "nextPage": False}},
                     {"module": {"items": [], "nextPage": "no"}},
                     {"success": "false", "module": {"items": [], "nextPage": False}}):
            self.respond(data)
            with self.assertRaisesRegex(XianyuApiError, "response_invalid"):
                read_orders(self.api, 1, 20)
        self.page(key="module")
        with self.assertRaisesRegex(XianyuApiError, "response_invalid"):
            read_refunds(self.api, 1, 20)

    def test_submit_levels_and_real_boolean_anonymity(self):
        for level, number, anonymous in [("positive", 1, True), ("neutral", -1, False), ("negative", 0, True)]:
            self.respond({"module": {"success": "true", "successOrderIds": [123], "failOrderInfos": []}})
            self.assertEqual(submit_rating(self.api, "123", level, "测试!", anonymous).status, "confirmed")
            self.assertNotIn('valueType', self.post.call_args.kwargs['params'])
            self.assertEqual(self.payload("mtop.taobao.idle.merchant.rate.create"), {
                "rate": number, "anonymous": anonymous, "feedback": "测试!", "imageUrls": [], "tradeIdList": ["123"],
            })
            self.assertIs(self.post.call_args.kwargs["allow_redirects"], False)
        self.assertEqual(self.post.call_count, 3)

    def test_submit_requires_exact_uncontradicted_result(self):
        failure = {"orderId": "65", "failReason": "private"}
        for success, ids, failures, verdict in [
            (False, [], [failure], "rejected"), (True, [], [failure], "rejected"),
            (True, [65], [failure], "unknown"), (True, [651], [], "unknown"),
            (True, ["65", "66"], [], "unknown"), (False, [], [], "unknown"),
            ("false", ["65"], [], "unknown"), (True, [], [{"orderId": "1"}], "unknown"),
            (True, ["65"], None, "unknown"), (None, None, None, "unknown"),
        ]:
            self.post.reset_mock()
            self.respond({"module": {"success": success, "successOrderIds": ids, "failOrderInfos": failures}})
            self.assertEqual(submit_rating(self.api, 65, "positive", "ok", False).status, verdict)
            self.post.assert_called_once()

    def test_per_order_errors_never_store_the_raw_platform_message(self):
        oid = '7000000000000000002'
        for msg, expected in [('已超过评价期限','rating_expired'), ('不能重复评价','already_rated'),
                              ('评价内容长度不符合要求','feedback_length'),('评价内容含敏感词','feedback_invalid'),
                              ('操作频繁，请稍后再试','rating_limited'), ('当前订单不可评价','rating_not_allowed'),
                              ('错误：未知','platform_rejected')]:
            failure = {'orderId':oid, 'errorMsg':msg+' PRIVATE_1234'}
            self.respond({'module':{'success':True, 'successOrderIds':[], 'failOrderInfos':[failure]}})
            result = submit_rating(self.api,oid,'positive','仅测试',False)
            self.assertEqual((result.status,result.reason), ('rejected',expected))
            self.assertNotIn('PRIVATE', str(result))
        self.respond({'module':{'success':True,'successOrderIds':[],
                     'failOrderInfos':[{'orderId':'1','errorMsg':'已超过评价期限'}]}})
        self.assertEqual(submit_rating(self.api,oid,'positive','仅测试',False).status,'unknown')

    def test_submit_invalid_inputs_fail_before_post(self):
        for args in [(1, "other", "fine", False), (True, "positive", "fine", True),
                     (1, "neutral", "blank", "false"), (1, "neutral", "  ", False),
                     (1, "negative", "x" * 201, False), (1, 'positive', '😀'*101, False)]:
            with self.assertRaises(ValueError):
                submit_rating(self.api, *args)
        self.post.assert_not_called()

    def test_submit_transport_and_session_failures_are_never_replayed(self):
        self.api._renew_login = Mock(return_value=True)
        self.api._post_signed_rotating = Mock(side_effect=AssertionError("replay path"))
        self.respond({}, "FAIL_SYS_SESSION_EXPIRED")
        with self.assertRaisesRegex(XianyuAuthenticationError, "session_expired"):
            submit_rating(self.api, 15, "neutral", "ok", False)
        self.api._renew_login.assert_not_called()
        self.post.assert_called_once()
        self.post.reset_mock()
        self.post.side_effect = requests.Timeout("private")
        with self.assertRaisesRegex(XianyuApiError, "^network_error$"):
            submit_rating(self.api, 15, "neutral", "ok", False)
        self.post.assert_called_once()
        self.api._sleep.assert_not_called()

    def test_auth_errors_remain_protected(self):
        for func, args in [(read_orders, (1, 20)), (read_ratings, (1, 20)), (read_refunds, (1, 20)),
                           (read_metrics, (7,)), (submit_rating, (1, "positive", "ok", False))]:
            self.respond({}, "FAIL_SYS_CAPTCHA_REQUIRED")
            with self.assertRaisesRegex(XianyuAuthenticationError, "verification_required"):
                func(self.api, *args)

    def summary(self, banners):
        self.respond({"code": "success", "data": {"success": "true", "graphBannerBenchData": {
            "bannerDataList": banners, "graphDataList": [{"ipv": 3100}],
        }}})

    def test_metrics_are_current_period_product_counts(self):
        self.summary([{"name": "showPv", "data": "100", "lastData": 341}, {"name": "ipv", "data": 0.0},
                      {"name": "vstPv", "data": 456}, {"name": "showUv", "data": 40}])
        for days in (1, 7, 30):
            self.assertEqual(read_metrics(self.api, days), {"exposures": 100, "views": 0})
            self.assertEqual(self.payload(XianyuApis.SELLER_SUMMARY_API), {
                "dateType": f"recent{days}d", "dateRange": "", "selectedSellerId": "undefined", "ms": "",
            })
        with self.assertRaises(NotImplementedError):
            read_metrics(self.api, 14)
        self.assertEqual(self.post.call_count, 3)

    def test_metrics_do_not_guess_missing_or_invalid_counts(self):
        for value in (False, -1, float("nan"), 1.25, "1,000", None):
            self.summary([{"name": "ipv", "data": value}, {"name": "showPv", "data": 300}])
            with self.assertRaisesRegex(XianyuApiError, "response_invalid"):
                read_metrics(self.api, 7)
        self.summary([{"name": "showPv", "data": 300}])
        with self.assertRaisesRegex(XianyuApiError, "response_invalid"):
            read_metrics(self.api, 7)


if __name__ == "__main__":
    unittest.main()
