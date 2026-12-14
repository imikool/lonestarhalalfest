import copy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("food_sync", Path(__file__).with_name("sync_food_vendors.py"))
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)


def recount(data):
    stores = data["stores"]
    data["counts"] = {
        "stores": len(stores),
        "restaurants": sum(s["type"] == "restaurant" for s in stores),
        "homeChefs": sum(s["type"] == "home_chef" for s in stores),
        "menuItems": sum(len(s["menu"]) for s in stores),
        "itemPhotos": sum(bool(i.get("image")) for s in stores for i in s["menu"]),
        "logos": sum(bool(s.get("logoImage")) for s in stores),
        "covers": sum(bool(s.get("bannerImage")) for s in stores),
        "setupPending": sum(s["status"] == "setup_pending" for s in stores),
    }


class SyncContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = os.environ.get("INSTAFOODS_TEST_SNAPSHOT")
        if path:
            cls.source = json.loads(Path(path).read_text())
        else:
            cls.source = {"apiVersion": 1, "readOnly": True, "dataSource": "live_shared_catalog", "generatedAt": "2026-12-14T08:28:17Z", "revision": "r-test-fixture", "stores": []}
            for number, name in enumerate(["Crypto Burger - Medical Center", "Crypto Burger - Spring", "Crypto Burger - Sugar Land", "Sample Home Chef"], 1):
                cls.source["stores"].append({"id": f"catalog_store_a{number}", "name": name, "type": "home_chef" if number == 4 else "restaurant", "country": "US", "currency": "USD", "cuisine": "Fixture cuisine", "status": "setup_pending", "orderingEnabled": False, "logoImage": "https://example.com/logo.jpg", "bannerImage": None, "categoryOrder": ["Meals"], "listingWarnings": [], "menu": [{"id": f"catalog_item_b{number}", "name": "Fixture meal", "category": "Meals", "priceMinor": None if number == 4 else 1000, "image": "https://example.com/meal.jpg", "availabilityStatus": "available", "effectiveAvailability": "available", "modifierGroups": [{"id": f"group_c{number}", "name": "Size", "minSelections": 1, "maxSelections": 1, "options": [{"id": f"option_d{number}", "name": "Regular", "priceMinor": 0}]}]}]})
            recount(cls.source)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.page = '<!doctype html><title>Existing festival</title><main id="marketplace">Current user content</main>\n' + sync.MARKER + '\n<section id="food-vendors"><strong>44</strong> food vendors <strong>4,024</strong> menu items</section>\n<footer>Existing policies</footer><script>existingMarketplace()</script>'
        (self.root / "index.html").write_text(self.page)
        (self.root / "food-vendors-sync.json").write_text(json.dumps({"enabled": True, "sourceUrl": sync.SOURCE_URL, "attempts": 3}))

    def tearDown(self):
        self.temp.cleanup()

    def apply(self, data=None):
        return sync.apply_snapshot(self.root, data or self.source, "2026-12-14T08:28:17Z")

    def test_exact_public_records_and_non_directory_preservation(self):
        result = self.apply()
        cached = json.loads((self.root / sync.CACHE_PATH).read_text())
        self.assertEqual(cached, self.source)
        self.assertEqual(result["counts"], self.source["counts"])
        self.assertEqual(sync.outside_digest(self.page), sync.outside_digest((self.root / "index.html").read_text()))
        text = (self.root / "index.html").read_text()
        self.assertEqual(text.count('data-store-id="'), len(self.source["stores"]))
        self.assertIn("$4.99", text)
        self.assertIn("0%", text)
        crypto = [s for s in cached["stores"] if s["name"].startswith("Crypto Burger")]
        self.assertEqual(len(crypto), 3)
        self.assertEqual(len({s["id"] for s in crypto}), 3)
        expected_crypto = {s["id"]: s["menu"] for s in self.source["stores"] if s["name"].startswith("Crypto Burger")}
        self.assertEqual({s["id"]: s["menu"] for s in crypto}, expected_crypto)
        self.assertTrue(all(not s["orderingEnabled"] for s in cached["stores"] if s["status"] == "setup_pending"))

    def test_same_revision_is_idempotent_despite_request_time(self):
        self.apply()
        before = [(self.root / name).read_bytes() for name in ("index.html", sync.CACHE_PATH)]
        changed = copy.deepcopy(self.source)
        changed["generatedAt"] = "2026-12-14T09:28:17Z"
        result = self.apply(changed)
        self.assertFalse(result["changed"])
        self.assertEqual(before, [(self.root / name).read_bytes() for name in ("index.html", sync.CACHE_PATH)])

    def test_removals_reconcile_by_ids_without_duplicates(self):
        self.apply()
        smaller = copy.deepcopy(self.source)
        removed = smaller["stores"].pop(0)
        removed_item = smaller["stores"][0]["menu"].pop(0)
        smaller["revision"] = "r-test-removal"
        recount(smaller)
        result = self.apply(smaller)
        self.assertEqual(result["delta"]["storesRemoved"], [removed["id"]])
        self.assertIn(removed_item["id"], result["delta"]["itemsRemoved"])
        self.assertNotIn('data-store-id="' + removed["id"] + '"', (self.root / "index.html").read_text())
        self.assertEqual((self.root / "index.html").read_text().count('data-store-id="'), len(self.source["stores"]) - 1)

    def test_duplicate_ids_reject_without_writes(self):
        self.apply()
        before = (self.root / sync.CACHE_PATH).read_bytes()
        invalid = copy.deepcopy(self.source)
        invalid["stores"].append(copy.deepcopy(invalid["stores"][0]))
        recount(invalid)
        with self.assertRaisesRegex(ValueError, "duplicate store"):
            self.apply(invalid)
        invalid = copy.deepcopy(self.source)
        invalid["stores"][1]["menu"][0]["id"] = invalid["stores"][0]["menu"][0]["id"]
        with self.assertRaisesRegex(ValueError, "duplicate menu"):
            self.apply(invalid)
        self.assertEqual(before, (self.root / sync.CACHE_PATH).read_bytes())

    def test_pending_gate_and_incomplete_counts_reject(self):
        invalid = copy.deepcopy(self.source)
        invalid["stores"][0]["orderingEnabled"] = True
        with self.assertRaisesRegex(ValueError, "setup-pending"):
            self.apply(invalid)
        invalid = copy.deepcopy(self.source)
        invalid["counts"]["menuItems"] -= 1
        with self.assertRaisesRegex(ValueError, "counts"):
            self.apply(invalid)
        self.assertEqual((self.root / "index.html").read_text(), self.page)

    def test_source_failure_retains_last_verified_catalog(self):
        self.apply()
        before = [(self.root / name).read_bytes() for name in ("index.html", sync.CACHE_PATH)]
        with patch.object(sync, "fetch_source", side_effect=RuntimeError("Canonical public feed HTTP403")):
            self.assertEqual(sync.run(self.root), 1)
        self.assertEqual(before, [(self.root / name).read_bytes() for name in ("index.html", sync.CACHE_PATH)])
        self.assertEqual(json.loads((self.root / sync.STATUS_PATH).read_text())["lastResult"], "failed")

    def test_advancing_source_revision_applies_the_latest_complete_snapshot(self):
        latest = copy.deepcopy(self.source)
        latest["revision"] = "r-later-source"
        latest["stores"][0]["menu"][0]["priceMinor"] = 1234
        with patch.object(sync, "fetch_source", side_effect=[(self.source, 1), (latest, 1), (latest, 1)]) as fetch:
            self.assertEqual(sync.run(self.root), 0)
            self.assertEqual(fetch.call_count, 3)
        self.assertEqual(json.loads((self.root / sync.CACHE_PATH).read_text()), latest)

    def test_pause_makes_no_source_request_or_catalog_change(self):
        self.apply()
        before = (self.root / sync.CACHE_PATH).read_bytes()
        config = json.loads((self.root / "food-vendors-sync.json").read_text())
        config["enabled"] = False
        (self.root / "food-vendors-sync.json").write_text(json.dumps(config))
        with patch.object(sync, "fetch_source") as fetch:
            self.assertEqual(sync.run(self.root), 0)
            fetch.assert_not_called()
        self.assertEqual(before, (self.root / sync.CACHE_PATH).read_bytes())
        status = json.loads((self.root / sync.STATUS_PATH).read_text())
        self.assertEqual(status["lastResult"], "paused")
        self.assertIsNone(status["nextExpectedRunAt"])

    def test_blocked_hourly_state_makes_no_source_request(self):
        config = json.loads((self.root / "food-vendors-sync.json").read_text())
        config.update(enabled=False, hourlySourceState="blocked", pausedReason="Source owner access repair required")
        (self.root / "food-vendors-sync.json").write_text(json.dumps(config))
        with patch.object(sync, "fetch_source") as fetch:
            self.assertEqual(sync.run(self.root), 1)
            fetch.assert_not_called()
        status = json.loads((self.root / sync.STATUS_PATH).read_text())
        self.assertEqual(status["lastResult"], "blocked")
        self.assertEqual(status["hourlySourceState"], "blocked")
        self.assertFalse((self.root / sync.CACHE_PATH).exists())

    def test_explicit_snapshot_is_separate_from_blocked_canonical_success(self):
        config = json.loads((self.root / "food-vendors-sync.json").read_text())
        config.update(enabled=False, hourlySourceState="blocked", pausedReason="Source owner access repair required")
        (self.root / "food-vendors-sync.json").write_text(json.dumps(config))
        supplied = self.root / "supplied.json"
        supplied.write_text(json.dumps(self.source))
        with patch.object(sync, "fetch_source") as fetch:
            self.assertEqual(sync.run(self.root, supplied), 0)
            fetch.assert_not_called()
        status = json.loads((self.root / sync.STATUS_PATH).read_text())
        self.assertEqual(status["lastResult"], "snapshot_updated")
        self.assertEqual(status["sourceMode"], "explicit_verified_snapshot")
        self.assertEqual(status["hourlySourceState"], "blocked")
        self.assertIsNone(status.get("lastCanonicalSuccessAt"))
        self.assertIsNone(status.get("lastSuccessAt"))
        self.assertTrue(status.get("lastSnapshotAppliedAt"))
        self.assertEqual(json.loads((self.root / sync.CACHE_PATH).read_text()), self.source)

    def test_missing_region_refuses_to_change_other_features(self):
        (self.root / "index.html").write_text("Existing marketplace without a directory")
        with self.assertRaisesRegex(ValueError, "marker"):
            self.apply()
        self.assertFalse((self.root / sync.CACHE_PATH).exists())


if __name__ == "__main__":
    unittest.main()

