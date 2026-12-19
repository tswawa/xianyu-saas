"""Offline order and transport acceptance for advanced fulfillment."""
import asyncio
import base64
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import advanced_https as remote
import test_delivery_security as fixture
from delivery_store import DeliveryStore
from main import XianyuLive


class AdvancedOrders(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.config = root / "products_config.json"
        self.profile = {"enabled": True, "match": "sku_id", "rules": [
            {"sku": "10", "delivery": "template", "template_id": "code"},
            {"sku": "20", "delivery": "template", "template_id": "text"},
            {"sku": "30", "delivery": "api", "url": "https://supplier.example.com/code?private=1"},
            {"sku": "40", "delivery": "image", "url": "https://img.example.com/file.png"}]}
        self.document = {"types": [
            {"id": "legacy", "delivery": "material", "item_ids": ["1001"], "payload": "wrong"},
            {"id": "text", "delivery": "material", "item_ids": [], "payload": "fixed"},
            {"id": "code", "delivery": "redeem", "item_ids": [], "pool_id": "dedicated", "payload": "PIN"}],
            "advanced_delivery": {"1001": self.profile}}
        fixture.write_json(self.config, self.document)
        fixture.write_json(root / "redeem_codes.json", {"version": 2, "codes": [
            {"code": "OTHER", "pool_id": "redeem"}, {"code": "C1", "pool_id": "dedicated"}, {"code": "C2", "pool_id": "dedicated"}]})
        fixture.write_json(root / "card_pool.json", {"version": 2, "pools": [{"id": "redeem"}, {"id": "dedicated"}]})
        self.api = fixture.FakeApi()
        self.sku = "10"
        self.sent = []
        self.api.get_order_detail = self.detail
        self.agent = XianyuLive("unb=test-seller; token=offline", api_client=self.api, data_dir=str(root),
                               products_config_path=str(self.config), automation_mode="rules")
        self.agent.delivery_store.record_chat_binding("3003", "4004", "1001")
        self.event = fixture.paid_event("3003", int(time.time() * 1000))
        self.agent.send_text_reliably = AsyncMock(side_effect=self.ack)
        request = patch.object(remote, "_request", new_callable=AsyncMock)
        self.request = request.start()
        self.addCleanup(request.stop)
        self.request.return_value = (b"application/json", b'{"text":"issued"}')

    def detail(self, order_id):
        d = fixture.FakeApi.get_order_detail(self.api, order_id)
        d["data"]["components"][0]["data"]["itemInfo"].update(skuId=self.sku, skuName="高级版")
        return d

    async def ack(self, chat, buyer, text, **kwargs):
        await kwargs["before_attempt"]()
        self.sent.append((text, kwargs.get("prepared_image")))

    def order(self):
        return self.agent.delivery_store.get_order(self.agent._canonical_order_key(self.api.order_id))

    async def test_duplicate_reminder_and_scan_share_stock_and_ship_once(self):
        self.api.order_quantity = 2
        self.api.sold_items = [{"commonData": {"orderId": "5005", "itemId": "1001", "skuId": "10"},
                                "buyerInfoVO": {"buyerId": "4004"}, "priceVO": {"buyNum": 2}}]
        await asyncio.gather(self.agent.handle_paid_order(self.event), self.agent.scan_pending_orders())
        self.assertEqual(self.order().resources, ("C1", "C2"))
        self.assertEqual(self.sent, [("PIN\n1. C1\n2. C2", None)])
        self.assertEqual(self.api.consign_calls, 1)
        self.assertEqual(self.agent.delivery_store.inventory_counts()["redeem"], {"available": 1, "delivered": 2})

    async def test_exact_name_match_and_no_fallback(self):
        self.profile.update(match="sku_name", rules=[{"sku": "高级版", "delivery": "template", "template_id": "text"}])
        fixture.write_json(self.config, self.document)
        await self.agent.handle_paid_order(self.event)
        self.assertEqual(self.sent, [("fixed", None)])
        self.api.head_order_id = self.api.order_id = "6006"
        self.profile["rules"][0]["sku"] = "高级"
        fixture.write_json(self.config, self.document)
        await self.agent.handle_paid_order(self.event)
        self.assertEqual(self.order().reason, "sku_unmatched")
        self.assertEqual(self.api.consign_calls, 1)

    async def test_unknown_missing_or_disabled_does_not_use_legacy_binding(self):
        self.document["types"][1]["enabled"] = False
        fixture.write_json(self.config, self.document)
        for index, self.sku in enumerate(("99", None, "20")):
            self.api.head_order_id = self.api.order_id = str(6010 + index)
            await self.agent.handle_paid_order(self.event)
            self.assertEqual(self.order().reason, "sku_unmatched")
        self.assertFalse(self.sent)
        self.request.assert_not_awaited()

    async def test_preflight_sku_change_blocks_supplier(self):
        def change(order_id):
            result = self.detail(order_id)
            self.sku = "20"
            return result
        self.sku = "30"
        self.api.get_order_detail = change
        await self.agent.handle_paid_order(self.event)
        self.assertEqual(self.order().reason, "delivery_route_changed")
        self.request.assert_not_awaited()
        self.assertFalse(self.sent)

    async def test_api_reuses_private_result_and_uuid_after_restart(self):
        self.sku = "30"
        self.agent.send_text_reliably.side_effect = ConnectionError()
        with self.assertRaises(ConnectionError):
            await self.agent.handle_paid_order(self.event)
        self.assertEqual(self.order().payload, "issued")
        self.agent.delivery_store = DeliveryStore(self.agent.delivery_db_file)
        self.agent.send_text_reliably.side_effect = self.ack
        await self.agent.retry_pending_deliveries()
        await self.agent.handle_paid_order(self.event)
        self.request.assert_awaited_once()
        params = self.request.await_args.kwargs
        body = json.loads(params["body"])
        self.assertEqual(body["order_key"], params["key"])
        self.assertEqual(set(body), {"order_key", "item_id", "sku_id", "sku_name", "quantity"})
        self.assertEqual(self.sent, [("issued", None)])
        self.assertEqual(self.api.consign_calls, 1)
        self.assertEqual(len({call.kwargs["message_key"] for call in self.agent.send_text_reliably.await_args_list}), 1)

    async def test_supplier_uncertain_result_fails_closed(self):
        self.sku = "30"
        self.request.side_effect = TimeoutError("secret")
        await self.agent.handle_paid_order(self.event)
        await self.agent.retry_pending_deliveries()
        self.assertEqual(self.order().reason, "remote_delivery_unavailable")
        self.request.assert_awaited_once()
        self.assertFalse(self.sent)

    async def test_revoke_while_fetching_blocks_send(self):
        self.sku = "30"
        async def revoke(*args, **kwargs):
            self.profile["enabled"] = False
            fixture.write_json(self.config, self.document)
            return b"text/plain", b"issued"
        self.request.side_effect = revoke
        await self.agent.handle_paid_order(self.event)
        self.assertEqual(self.order().status, "manual_review")
        self.assertFalse(self.sent)
        self.assertEqual(self.api.consign_calls, 0)

    async def test_image_upload_precedes_final_check_and_sends_one_image(self):
        self.sku = "40"
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        self.request.return_value = b"image/png", png
        def upload(path):
            self.assertEqual(Path(path).read_bytes(), png)
            self.assertEqual(self.api.detail_calls, 2)
            return {"object": {"url": "https://cdn.example.com/uploaded.png", "pix": "1x1"}}
        self.api.upload_media = Mock(side_effect=upload)
        await self.agent.handle_paid_order(self.event)
        self.assertEqual(self.api.detail_calls, 3)
        self.assertEqual(self.sent[0][0], "")
        self.assertEqual(self.sent[0][1]["contentType"], 2)
        self.assertFalse(Path(self.api.upload_media.call_args.args[0]).exists())
        self.assertEqual(self.api.consign_calls, 1)


class RemoteTransport(unittest.IsolatedAsyncioTestCase):
    async def test_private_or_mixed_dns_never_connects(self):
        loop = asyncio.get_running_loop()
        for addr in ("127.0.0.1", "169.254.169.254", "10.0.0.1", "::1", "::ffff:127.0.0.1", "64:ff9b::a00:1", "224.0.0.1"):
            records = [(0, 0, 0, "", (ip, 443)) for ip in ("8.8.8.8", addr)]
            with patch.object(loop, "getaddrinfo", AsyncMock(return_value=records)), patch.object(asyncio, "open_connection") as connect:
                with self.assertRaises(ValueError):
                    await remote._request("https://example.com/key")
                connect.assert_not_called()

    async def test_pin_host_and_bound_response(self):
        for wire in [b"302 Found\r\nLocation: https://example.com", b"200 OK\r\nContent-Length: 99999999",
                     b"200 OK\r\nTransfer-Encoding: chunked\r\n\r\nffffffff", b"200 OK\r\nContent-Encoding: gzip"]:
            reader = asyncio.StreamReader()
            reader.feed_data(b"HTTP/1.1 " + wire + b"\r\n\r\n")
            reader.feed_eof()
            with self.assertRaises(ValueError):
                await remote._response(reader, 16)
        reader = asyncio.StreamReader()
        reader.feed_data(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nok")
        writer = Mock(drain=AsyncMock())
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=[(0, 0, 0, "", ("8.8.8.8", 443))])), \
                patch.object(asyncio, "open_connection", AsyncMock(return_value=(reader, writer))) as connect:
            self.assertEqual(await remote._request("https://example.com/x"), (b"text/plain", b"ok"))
            self.assertEqual(connect.await_args.args[0], "8.8.8.8")
            self.assertEqual(connect.await_args.kwargs["server_hostname"], "example.com")

    def test_content_rejections(self):
        for mime, data in ((b"text/html", b"x"), (b"application/json", b'{"error":"oops"}'),
                           (b"application/json", b'{"text":"1","text":"2"}'), (b"text/plain", b"x" * 4097)):
            with self.assertRaises(ValueError):
                remote.response_text(mime, data)
        with self.assertRaises(ValueError):
            remote.image_suffix(b"image/jpeg", b"<html>")
