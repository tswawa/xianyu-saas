"""Actual Worker fulfillment with pool-specific inventory and offline platform/ACK fixtures."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock

import test_delivery_security as fixtures
from main import XianyuLive


class CardPoolFulfillmentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="pool-fulfillment-")
        self.directory = Path(self.temporary.name)
        write = lambda name, value: fixtures.write_json(self.directory / name, value)
        write("redeem_codes.json", {"version": 2, "codes": [{"code": "ONLY-POOL-A", "pool_id": "pool-a"}, {"code": "ONLY-POOL-B", "pool_id": "pool-b"}]})
        write("card_pool.json", {"version": 2, "pools": [{"id": "pool-a", "name": "A"}, {"id": "pool-b", "name": "B"}]})
        write("pan_links.json", {"links": []})
        write("reply_rules.json", {"version": 1, "rules": []})
        write("automation_settings.json", {"version": 1, "enabled": False})
        self.config = {"types": [
            {"id": "a", "item_ids": ["1001"], "delivery": "redeem", "pool_id": "pool-a", "payload": "CUSTOM-A", "description": "NOTE-NEVER-SEND"},
            {"id": "b", "item_ids": ["1002"], "delivery": "redeem", "pool_id": "pool-b", "payload": "CUSTOM-B"},
            {"id": "fixed", "item_ids": ["1003"], "delivery": "material", "payload": "OFFLINE-FIXED-MATERIAL", "description": "NOTE-NEVER-SEND"},
        ]}
        write("products_config.json", self.config)
        self.api = fixtures.FakeApi()
        self.agent = XianyuLive("unb=seller-test; token=offline", api_client=self.api,
            data_dir=str(self.directory), products_config_path=str(self.directory / "products_config.json"), automation_mode="rules")
        self.sent = []
        async def acknowledge(chat_id, buyer_id, text, **kwargs):
            await kwargs["before_attempt"]()
            self.sent.append(text)
        self.agent.send_text_reliably = AsyncMock(side_effect=acknowledge)

    async def asyncTearDown(self):
        tasks = self.agent.message_tasks | self.agent.delivery_tasks
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.temporary.cleanup()

    async def fulfill(self, number, item_id, quantity=1):
        self.api.order_id = str(70000 + number)
        self.api.order_item_id = item_id
        self.api.order_quantity = quantity
        key = "pool-order-" + str(number)
        detail = self.agent._parse_order_detail(fixtures.FakeApi.get_order_detail(self.api, self.api.order_id))
        self.agent.delivery_store.record_verified_payment_event(key, "chat-" + str(number), time.time(), 3600,
            platform_order_id=self.api.order_id, platform_status="2", paid_amount=detail["paid_amount"], quantity=quantity)
        result = await self.agent._fulfill_order(key, self.agent.classify_item(item_id), buyer_id=self.api.order_buyer_id, item_id=item_id)
        return result, self.agent.delivery_store.get_order(key)

    async def test_two_templates_send_their_own_codes_and_messages(self):
        result_b, order_b = await self.fulfill(1, "1002")
        result_a, order_a = await self.fulfill(2, "1001")
        self.assertEqual((result_b, result_a), ("delivered", "delivered"))
        self.assertEqual(self.sent, ["CUSTOM-B\nONLY-POOL-B", "CUSTOM-A\nONLY-POOL-A"])
        self.assertEqual((order_b.pool_id, order_a.pool_id), ("pool-b", "pool-a"))
        self.assertEqual(self.agent.delivery_store.inventory_counts()["redeem"], {"delivered": 2})
        self.assertEqual(self.api.consign_calls, 2)

    async def test_material_sends_the_payload_not_the_note_without_consuming_codes(self):
        result, order = await self.fulfill(1, "1003")
        self.assertEqual(result, "delivered")
        self.assertEqual(self.sent, ["OFFLINE-FIXED-MATERIAL"])
        self.assertEqual(order.resources, ())
        self.assertEqual(self.agent.delivery_store.inventory_counts()["redeem"], {"available": 2})

    async def test_material_change_while_queued_blocks_send_and_platform_mark(self):
        acknowledge = self.agent.send_text_reliably.side_effect

        async def change_before_send(*args, **kwargs):
            self.config["types"][2]["payload"] = "REPLACEMENT"
            fixtures.write_json(self.directory / "products_config.json", self.config)
            await acknowledge(*args, **kwargs)

        self.agent.send_text_reliably.side_effect = change_before_send
        result, order = await self.fulfill(1, "1003")
        self.assertEqual((result, order.reason), ("manual_review", "material_payload_changed"))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.api.consign_calls, 0)

    async def test_material_rejection_keeps_working_socket_connected(self):
        original = self.api.get_order_detail

        def changed(order_id):
            result = original(order_id)
            self.config["types"][2]["payload"] = "CHANGED-DURING-CHECK"
            fixtures.write_json(self.directory / "products_config.json", self.config)
            return result

        self.api.get_order_detail = changed
        self.agent.send_text_reliably = XianyuLive.send_text_reliably.__get__(self.agent)
        self.agent.ws = AsyncMock()
        self.agent.connection_ready.set()
        self.agent.send_msg = AsyncMock()
        result, order = await asyncio.wait_for(self.fulfill(1, "1003"), timeout=5)
        self.assertEqual((result, order.reason), ("manual_review", "material_payload_changed"))
        self.agent.ws.close.assert_not_awaited()
        self.agent.send_msg.assert_not_awaited()
        self.assertTrue(self.agent.connection_ready.is_set())
        self.assertEqual(self.api.consign_calls, 0)

    async def test_short_pool_never_borrows_stock_or_sends_partial_quantity(self):
        result, order = await self.fulfill(1, "1001", quantity=2)
        self.assertEqual((result, order.reason), ("manual_review", "inventory_empty"))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.agent.delivery_store.inventory_counts()["redeem"], {"available": 2})
        self.assertEqual(self.api.consign_calls, 0)

    async def test_pool_change_during_platform_reverification_prevents_wire_send(self):
        original = self.api.get_order_detail
        def changed(order_id):
            result = original(order_id)
            self.config["types"][0]["pool_id"] = "pool-b"
            fixtures.write_json(self.directory / "products_config.json", self.config)
            return result
        self.api.get_order_detail = changed
        result, order = await self.fulfill(1, "1001")
        self.assertEqual((result, order.reason), ("manual_review", "inventory_pool_changed"))
        self.assertEqual(self.sent, [])
        self.assertEqual(self.api.consign_calls, 0)
        self.assertEqual(self.agent.delivery_store.inventory_counts()["redeem"].get("available"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
