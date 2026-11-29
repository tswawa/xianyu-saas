"""Offline pool ownership, legacy migration and durable reservation contracts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "worker")]
from account_storage import AccountStorage
from card_pools import (CardPoolError, registry_document, manifest_rows, manifest_document,
                        merge_codes, inventory_projection)
from fulfillment_config import FulfillmentConfig, FulfillmentConfigError, configure_target
from delivery_store import DeliveryStore, DeliveryStoreError


class PoolsContract(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="card-pools-contract-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / "codes.json"
        self.store = DeliveryStore(str(self.root / "delivery.db"))
        self.registry = registry_document({"version": 2, "pools": [
            {"id": "redeem", "name": "Legacy", "note": ""},
            {"id": "pool-a", "name": "A", "note": ""},
            {"id": "pool-b", "name": "B", "note": ""}]})

    def inventory(self, rows):
        self.path.write_text(json.dumps({"version": 2, "codes": rows}), encoding="utf-8")
        self.store.import_inventory(str(self.path), "redeem")

    def verified(self, number, quantity=1):
        key = "offline-" + str(number)
        self.store.record_verified_payment_event(key, "chat-" + str(number), time.time(), 3600,
            platform_order_id=str(100000 + number), platform_status="2", paid_amount="10.00", quantity=quantity)
        return key

    def reserve(self, number, pool="pool-a", quantity=1, store=None, message=None):
        return (store or self.store).prepare_order("offline-" + str(number), "chat-" + str(number), "buyer", "item",
            "redeem", quantity=quantity, pool_id=pool, delivery_payload=message)

    def test_legacy_documents_and_extensions(self):
        raw = {"name": "Old", "note": "kept", "extension": {"owner": True}}
        registry = registry_document(raw)
        self.assertEqual(registry["pools"][0]["id"], "redeem")
        registry["pools"][0]["extension"]["owner"] = False
        self.assertTrue(raw["extension"]["owner"])
        rows = manifest_rows([{"code": "OLD", "used": True, "value": 8}])
        self.assertEqual(rows[0]["pool_id"], "redeem")
        self.assertEqual(manifest_document(rows, []), [{"code": "OLD", "used": True, "value": 8}])
        named = manifest_rows([{"code": "A", "pool_id": "pool-a"}])
        self.assertEqual(manifest_document(named, [])["version"], 2)

    def test_duplicate_import_is_monotonic_and_cannot_move_pools(self):
        rows = manifest_rows([{"code": "OLD", "used": True}, {"code": "A", "pool_id": "pool-a"}])
        merged = merge_codes(rows, [{"code": "OLD", "used": False}], "redeem", {})
        self.assertTrue(merged[0]["used"])
        with self.assertRaises(CardPoolError):
            merge_codes(rows, [{"code": "A"}], "pool-b", {})
        with self.assertRaises(CardPoolError):
            merge_codes([], [{"code": "RETIRED"}], "pool-b", {"RETIRED": {"status": "delivered", "pool_id": "pool-a"}})
        used = merge_codes([], [{"code": "RETIRED"}], "pool-a", {"RETIRED": {"status": "quarantined", "pool_id": "pool-a"}})
        self.assertTrue(used[0]["used"])

    def test_invalid_documents_fail_without_normalizing_away_errors(self):
        for raw in [[], {"version": 3, "pools": []}, {"version": 2, "pools": [{"id": "../escape", "name": "A"}]},
                    {"version": 2, "pools": [{"id": "a", "name": "Same"}, {"id": "b", "name": "same"}]}]:
            with self.assertRaises(CardPoolError):
                registry_document(raw)
        for raw in [[{"code": "A", "used": "false"}], [{"code": "A"}, {"code": " A "}], {"version": 3, "codes": []}]:
            with self.assertRaises(CardPoolError):
                manifest_rows(raw)

    def test_projection_uses_durable_states_even_while_stopped(self):
        rows = manifest_rows([{"code": "A", "pool_id": "pool-a"}, {"code": "B", "pool_id": "pool-b"},
                              {"code": "NEW", "pool_id": "pool-a"}])
        durable = {"A": {"pool_id": "pool-a", "status": "delivered"}, "B": {"pool_id": "pool-b", "status": "reserved"},
                   "REMOVED": {"pool_id": "pool-a", "status": "available"}}
        pools, stats = inventory_projection(self.registry, rows, durable)
        self.assertEqual(stats, {"pools": 3, "total": 4, "available": 1, "reserved": 1, "used": 1, "quarantined": 1})
        self.assertEqual(next(row for row in pools if row["id"] == "pool-b")["available"], 0)
        durable["A"]["pool_id"] = "pool-b"
        with self.assertRaises(CardPoolError):
            inventory_projection(self.registry, rows, durable)

    def test_legacy_used_and_revoked_states_are_unavailable_without_hiding_new_stock(self):
        rows = manifest_rows([{"code": "USED", "pool_id": "pool-a"}, {"code": "REVOKED", "pool_id": "pool-a"}, {"code": "NEW", "pool_id": "pool-a"}])
        durable = {"USED": {"pool_id": "pool-a", "status": "used"}, "REVOKED": {"pool_id": "pool-a", "status": "revoked"}}
        _, stats = inventory_projection(self.registry, rows, durable)
        self.assertEqual((stats["available"], stats["used"], stats["quarantined"]), (1, 1, 1))
        imported = merge_codes(rows, [{"code": "USED", "used": False}], "pool-a", durable)
        self.assertTrue(next(row for row in imported if row["code"] == "USED")["used"])

    def test_reservations_select_only_the_bound_pool(self):
        self.inventory([{"code": "A1", "pool_id": "pool-a"}, {"code": "B1", "pool_id": "pool-b"}])
        self.verified(1)
        self.verified(2)
        first = self.reserve(1, "pool-b", message="Offline custom introduction")
        second = self.reserve(2, "pool-a")
        self.assertEqual(first.resources, ("B1",))
        self.assertEqual(second.resources, ("A1",))
        self.assertEqual(first.payload, "Offline custom introduction")
        self.assertEqual(self.store.get_order(first.key).pool_id, "pool-b")

    def test_shortage_does_not_borrow_another_pool_or_partially_reserve(self):
        self.inventory([{"code": "A1", "pool_id": "pool-a"}, {"code": "B1", "pool_id": "pool-b"}, {"code": "B2", "pool_id": "pool-b"}])
        self.verified(1, quantity=2)
        order = self.reserve(1, quantity=2)
        self.assertEqual((order.status, order.reason, order.resources), ("manual_review", "inventory_empty", ()))
        self.assertEqual(self.store.inventory_counts()["redeem"], {"available": 3})

    def test_independent_stores_cannot_double_reserve(self):
        self.inventory([{"code": "A1", "pool_id": "pool-a"}, {"code": "B1", "pool_id": "pool-b"}])
        peer = DeliveryStore(self.store.db_path)
        for number in [1, 2, 3]:
            self.verified(number)
        with ThreadPoolExecutor(max_workers=3) as executor:
            orders = list(executor.map(lambda number: self.reserve(number, "pool-b" if number == 3 else "pool-a", store=peer if number == 2 else None), [1, 2, 3]))
        self.assertEqual(sum(order.status == "reserved" for order in orders), 2)
        self.assertEqual(sum(order.status == "manual_review" for order in orders), 1)
        self.assertEqual(orders[2].resources, ("B1",))

    def test_import_pool_conflict_rolls_back_the_entire_batch(self):
        self.inventory([{"code": "A1", "pool_id": "pool-a"}])
        with self.assertRaises(DeliveryStoreError):
            self.inventory([{"code": "NEW", "pool_id": "pool-b"}, {"code": "A1", "pool_id": "pool-b"}])
        self.assertEqual(self.store.inventory_counts()["redeem"], {"available": 1})
        self.verified(1)
        self.assertEqual(self.reserve(1).resources, ("A1",))

    def test_reimport_cannot_revive_delivered_or_quarantined_stock(self):
        rows = [{"code": "A1", "pool_id": "pool-a"}, {"code": "A2", "pool_id": "pool-a"}]
        self.inventory(rows)
        self.verified(1)
        self.verified(2)
        self.reserve(1)
        self.store.claim_order_for_send("offline-1")
        self.store.mark_order_delivered("offline-1")
        self.reserve(2)
        self.inventory([rows[0]])
        self.assertEqual(self.store.get_order("offline-2").status, "manual_review")
        self.inventory(rows)
        self.assertEqual(self.store.inventory_counts()["redeem"], {"delivered": 1, "quarantined": 1})

    def test_pending_order_cannot_switch_pool(self):
        self.inventory([{"code": "A1", "pool_id": "pool-a"}, {"code": "B1", "pool_id": "pool-b"}])
        self.verified(1)
        self.reserve(1)
        with self.assertRaises(DeliveryStoreError):
            self.reserve(1, "pool-b")
        self.assertEqual(self.store.get_order("offline-1").resources, ("A1",))

    def test_additive_schema_migration_preserves_existing_reservations(self):
        self.path.write_text(json.dumps([{"code": "OLD"}]), encoding="utf-8")
        self.store.import_inventory(str(self.path), "redeem")
        self.verified(1)
        before = self.reserve(1, "redeem")
        with closing(sqlite3.connect(self.store.db_path)) as con, con:
            con.execute("DROP INDEX idx_inventory_pool_available")
            con.execute("ALTER TABLE inventory DROP COLUMN pool_id")
            con.execute("ALTER TABLE delivery_events DROP COLUMN pool_id")
        migrated = DeliveryStore(self.store.db_path)
        after = migrated.get_order(before.key)
        self.assertEqual((after.status, after.resources, after.pool_id), (before.status, before.resources, "redeem"))
        self.assertEqual(after.platform_order_id, before.platform_order_id)

    def test_resources_bind_the_selected_pool_and_do_not_expose_codes(self):
        storage = AccountStorage(self.root / "tenants")
        directory = storage.ensure_account_dir(7, "default")
        storage.write_text(7, "default", "card_pool.json", json.dumps(self.registry))
        storage.write_text(7, "default", "redeem_codes.json", json.dumps({"version": 2, "codes": [{"code": "PRIVATE-A", "pool_id": "pool-a"}, {"code": "PRIVATE-B", "pool_id": "pool-b"}]}))
        config = FulfillmentConfig(storage)
        resources = config.resources(7, "default")
        selected = next(row for row in resources if row.get("pool_id") == "pool-b")
        document, saved = configure_target({"types": []}, "100001", "Offline", "redeem", enabled=True, stable_id="binding", resource=selected)
        self.assertEqual(saved["pool_id"], "pool-b")
        self.assertNotIn("PRIVATE-", json.dumps(resources))
        protected = (directory / "redeem_codes.json").read_bytes()
        storage.write_text(7, "default", "card_pool.json", "{broken")
        with self.assertRaises(FulfillmentConfigError):
            config.read_cards(7, "default")
        self.assertEqual((directory / "redeem_codes.json").read_bytes(), protected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
