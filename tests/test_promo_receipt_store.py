"""Unit tests for M7 promo_receipt_store (SQLite WAL ledger, idempotency, manifest export)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from promo_slot_allocator.core.promo_store import ReceiptNotFoundError
from promo_slot_allocator.promo_receipt_store.contracts import ReceiptQueryFilter
from promo_slot_allocator.promo_receipt_store.service import PromoReceiptService


def _load_sample(name: str) -> dict:
    sample_path = Path(__file__).resolve().parents[1] / "sample_data" / name
    with sample_path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


class TestPromoReceiptStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_receipts_")
        self.db_path = Path(self._tmp.name) / "receipts.sqlite3"
        self.service = PromoReceiptService(self.db_path)
        self.sample_req = _load_sample("double11_venue_candidates.json")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_allocation_persists_receipt_slots_and_guard_blocks_in_wal(self) -> None:
        bundle = self.service.allocate_venue_slots(self.sample_req)
        rcpt = bundle.receipt
        self.assertFalse(rcpt.idempotent_replay)
        self.assertGreater(rcpt.allocated_slots, 0)
        self.assertGreaterEqual(rcpt.blocked_count, 1)

        reloaded = self.service.get_receipt(rcpt.receipt_id)
        self.assertEqual(reloaded.payload_digest, rcpt.payload_digest)
        self.assertEqual(len(reloaded.slots), rcpt.allocated_slots)
        self.assertEqual(len(reloaded.guard_blocks), rcpt.blocked_count)
        self.assertEqual(reloaded.policy_version, 1)

    def test_idempotent_replay_does_not_double_increment_brand_usage(self) -> None:
        first = self.service.allocate_venue_slots(self.sample_req)
        second = self.service.allocate_venue_slots(self.sample_req)
        self.assertTrue(second.receipt.idempotent_replay)
        self.assertEqual(first.receipt.receipt_id, second.receipt.receipt_id)
        self.assertEqual(first.brand_usage_after, second.brand_usage_after)

    def test_cross_request_brand_cap_persists_via_sqlite_wal(self) -> None:
        first = self.service.allocate_venue_slots(self.sample_req)
        self.assertGreaterEqual(first.brand_usage_after.get("BR-AURA", 0), 1)

        req2 = {**self.sample_req, "request_id": "req_d11_peak_002"}
        second = self.service.allocate_venue_slots(req2)
        # BR-AURA reached cap=2 across requests so remaining BR-AURA SKUs get rejected
        self.assertLessEqual(second.brand_usage_after.get("BR-AURA", 0), 2)

    def test_query_receipts_filters_by_policy_version(self) -> None:
        self.service.allocate_venue_slots(self.sample_req)
        rollover = _load_sample("policy_cap_rollover_scenario.json")
        self.service.publish_campaign_policy(rollover["policy_v2_encore"])
        encore_req = {
            **self.sample_req,
            "request_id": "req_v2_001",
            "now_iso": "2026-11-12T00:25:00+00:00",
            "candidates": [
                {**c, "countdown_end_iso": "2026-11-12T01:25:00+00:00"}
                for c in self.sample_req["candidates"]
            ],
        }
        self.service.allocate_venue_slots(encore_req)

        v2_only = self.service.list_receipts(ReceiptQueryFilter(policy_version=2))
        self.assertEqual(len(v2_only), 1)
        self.assertEqual(v2_only[0].request_id, "req_v2_001")

        summary = self.service.ledger_summary("double11_main_hall")
        self.assertEqual(summary.total_receipts, 2)
        self.assertEqual(summary.policy_versions_seen, (1, 2))

    def test_atomic_manifest_export_writes_valid_json(self) -> None:
        self.service.allocate_venue_slots(self.sample_req)
        export_path = Path(self._tmp.name) / "manifest.json"
        written = self.service.export_receipts_manifest(export_path)
        self.assertTrue(written.is_file())
        data = json.loads(written.read_text(encoding="utf-8"))
        self.assertEqual(data["exported_count"], 1)

    def test_missing_receipt_id_raises_not_found(self) -> None:
        with self.assertRaises(ReceiptNotFoundError):
            self.service.get_receipt("rcpt_does_not_exist")


if __name__ == "__main__":
    unittest.main()
