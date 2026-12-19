"""Offline shop-scoped HTTP contract for SKU delivery, using real account storage."""
import copy
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from account_storage import AccountStorage
from advanced_delivery import router, statuses
from fulfillment_config import FulfillmentConfig, FulfillmentConfigError, has_enabled_delivery

PATH = "/api/bot/advanced-delivery"


class Contract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.service = FulfillmentConfig(AccountStorage(tmp.name))
        self.account = {"id": 12, "account_key": "shop-a", "generation": 1}
        self.snapshot = {"products": [{"id": "101", "skuList": [{"skuId": 9, "propertyList": [{"valueText": "专业版"}]}]},
                                      {"id": "102"}, {"id": "103"}, {"id": "104"}]}
        self.doc = {"version": 1, "extra": 17, "types": [
            {"id": "fixed", "name": "Material", "payload": "PRIVATE", "delivery": "material", "item_ids": ["101"]},
            {"id": "pins", "name": "PINs", "delivery": "redeem", "pool_id": "pool-b", "item_ids": []}]}
        self.service.write_products(5, "shop-a", self.doc)
        self.ctx = SimpleNamespace(Auth=SimpleNamespace(current_user=lambda: {"id": 5}), current_shop_account=lambda: self.account,
            _require_permission=Mock(), load_verified_snapshot=lambda *args: self.snapshot,
            _read_products_document=self.service.read_products, fulfillment_config=self.service,
            _acquire_account_lease=Mock(return_value=("lease", "owner")), _release_account_lease=Mock(),
            _ensure_fulfillment_write=Mock(return_value=True))
        app = FastAPI()
        app.include_router(router(self.ctx))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.profile = {"enabled": True, "match": "sku_id", "rules": [
            {"sku": "9", "delivery": "template", "template_id": "pins"},
            {"sku": "10", "delivery": "api", "url": "https://example.com/token?secret=redacted"}]}

    def get(self):
        res = self.client.get(PATH)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.headers["Cache-Control"], "no-store")
        self.assertNotIn("PRIVATE", res.text)
        self.assertNotIn("secret", res.text)
        return res.json()

    def save(self, item="102", **changes):
        body = {"item_id": item, "revision": self.get()["revision"], **changes}
        return self.client.put(PATH, json=body)

    def read(self):
        return self.service.read_products(5, "shop-a")

    def test_select_save_copy_restore_and_legacy_write(self):
        self.assertEqual(self.client.get(PATH + "/skus/101").json(), {"skus": [{"sku_id": "9", "sku_name": "专业版"}]})
        self.assertEqual(self.client.get(PATH + "/skus/999").status_code, 400)
        self.assertEqual(self.save(profile=self.profile).status_code, 200)
        public = self.get()["profiles"]["102"]
        self.assertNotIn("url", public["rules"][1])
        self.assertEqual(self.save(profile=public).status_code, 200)
        self.assertEqual(self.save(targets=["103", "104"], overwrite=False).json()["count"], 2)
        updated = self.read()
        self.assertEqual(updated["types"], self.doc["types"])
        self.assertEqual(updated["extra"], 17)
        self.assertEqual(updated["advanced_delivery"], {k: self.profile for k in ("102", "103", "104")})
        self.assertTrue(has_enabled_delivery(updated, {"products": [{"id": "102"}]}))
        self.assertEqual(self.save("101", targets=["102"], overwrite=False).status_code, 409)
        self.assertEqual(self.save("101", targets=["102"], overwrite=True).status_code, 200)
        self.assertEqual(self.get()["profiles"]["102"]["rules"][0]["template_id"], "fixed")
        self.assertEqual(self.save(profile=None).status_code, 200)
        self.service.write_products(5, "shop-a", self.doc)
        self.assertEqual(set(self.read()["advanced_delivery"]), {"103", "104"})
        with self.assertRaises(FulfillmentConfigError):
            self.service.write_products(5, "shop-a", {**self.doc, "advanced_delivery": {}})
        self.account.update(id=13, account_key="shop-b")
        self.assertEqual(self.get()["profiles"], {})
        self.assertEqual(self.get()["templates"], [])

    def test_advanced_status_masks_old_binding_and_keeps_secrets_private(self):
        self.assertEqual(self.save('101', profile=self.profile).status_code, 200)
        status = statuses(self.read(), {'101'})['101']
        self.assertEqual(status['delivery'], 'sku')
        self.assertTrue(status['advanced'] and status['enabled'])
        self.assertNotIn('secret', str(status))
        self.assertEqual(self.save('101', profile={**self.profile, 'enabled': False}).status_code, 200)
        self.assertFalse(statuses(self.read(), {'101'})['101']['enabled'])
        self.assertEqual(statuses(self.read(), {'104'}), {})

    def test_reject_cross_shop_unsafe_duplicate_stale_or_unprivileged_changes(self):
        for url in ["http://example.com", "https://127.0.0.1", "https://[::1]", "https://localhost", "https://1.2.3.4/",
                    "https://foo.local", "https://user@example.org", "https://example.org:8080", "https://example.org/\r\nx"]:
            profile = copy.deepcopy(self.profile)
            profile["rules"][1]["url"] = url
            self.assertEqual(self.save(profile=profile).status_code, 400)
        self.assertEqual(self.save("999", profile=self.profile).status_code, 400)
        self.assertEqual(self.save("101", targets=["102", "999"], overwrite=True).status_code, 400)
        self.assertEqual(self.save(profile={**self.profile, "rules": self.profile["rules"] * 2}).status_code, 400)
        self.profile["rules"][0]["template_id"] = "foreign"
        self.assertEqual(self.save(profile=self.profile).status_code, 400)
        self.assertEqual(self.save(profile=None, revision="stale").status_code, 409)
        self.ctx._ensure_fulfillment_write.return_value = False
        self.assertEqual(self.save("101", targets=["102"], overwrite=True).status_code, 409)
        self.assertEqual(self.ctx._release_account_lease.call_count, self.ctx._acquire_account_lease.call_count)
        self.ctx._require_permission.side_effect = HTTPException(403)
        self.assertEqual(self.client.get(PATH).status_code, 403)
        self.assertEqual(self.client.put(PATH, json={}).status_code, 403)
        self.assertEqual(self.read(), self.doc)


if __name__ == "__main__":
    unittest.main()
