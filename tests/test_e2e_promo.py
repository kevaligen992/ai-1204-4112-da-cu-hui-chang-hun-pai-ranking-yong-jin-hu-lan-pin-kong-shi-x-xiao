"""End-to-end integration tests for CLI, pure HTTP API dispatcher, and 7-module WAL propagation."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from promo_slot_allocator.api import dispatch_promo_api
from promo_slot_allocator.cli import run_degraded_workflow, run_demo_workflow
from promo_slot_allocator.promo_receipt_store.service import PromoReceiptService
from promo_slot_allocator.seckill_settlement.service import SeckillSettlementService


def _load_sample(name: str) -> dict:
    sample_path = Path(__file__).resolve().parents[1] / "sample_data" / name
    with sample_path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


class TestPromoSlotAllocatorE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_e2e_promo_")
        self.db_path = Path(self._tmp.name) / "e2e.sqlite3"
        self.service = PromoReceiptService(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_demo_workflow_runs_peak_and_encore_rollover(self) -> None:
        result = run_demo_workflow(self.db_path)
        self.assertEqual(result["mode"], "demo")
        self.assertEqual(result["journal_mode"], "wal")
        self.assertEqual(result["ledger_summary"]["total_receipts"], 2)
        self.assertEqual(result["ledger_summary"]["policy_versions_seen"], [1, 2])
        self.assertGreaterEqual(result["encore_run"]["urgency_cache_stats"]["invalidations"], 1)

    def test_cli_degraded_workflow_handles_all_dirty_traps_safely(self) -> None:
        result = run_degraded_workflow(Path(self._tmp.name) / "degraded.sqlite3")
        self.assertEqual(result["mode"], "degraded")
        self.assertTrue(result["overlap_rejected"])
        self.assertTrue(result["extreme_intent_profile"]["diagnostics"]["extreme_logit_stabilized"])
        self.assertIn("SKU-EXPIRED-02", result["suppressed_expired_skus"])
        self.assertEqual(result["degraded_receipt"]["allocated_slots"], 0)
        self.assertEqual(result["degraded_receipt"]["degraded_reason"], "NO_ELIGIBLE_CANDIDATES")

    def test_http_api_healthz_routes_and_allocate_flow(self) -> None:
        code_h, body_h = dispatch_promo_api(self.service, "GET", "/healthz")
        self.assertEqual(code_h, 200)
        self.assertEqual(body_h["status"], "ok")
        self.assertEqual(body_h["sqlite_journal_mode"], "wal")

        code_r, body_r = dispatch_promo_api(self.service, "GET", "/routes")
        self.assertEqual(code_r, 200)
        paths = {r["path"] for r in body_r["routes"]}
        self.assertTrue({"/healthz", "/routes", "/api/allocate", "/api/policy/publish", "/api/receipts"}.issubset(paths))

        req_payload = _load_sample("double11_venue_candidates.json")
        code_a, body_a = dispatch_promo_api(self.service, "POST", "/api/allocate", body=req_payload)
        self.assertEqual(code_a, 200)
        receipt_id = body_a["receipt"]["receipt_id"]

        code_q, body_q = dispatch_promo_api(self.service, "GET", f"/api/receipts?receipt_id={receipt_id}")
        self.assertEqual(code_q, 200)
        self.assertEqual(body_q["receipt"]["receipt_id"], receipt_id)

    def test_http_api_policy_publish_propagates_to_cache_and_slot_quotas(self) -> None:
        req_payload = _load_sample("double11_venue_candidates.json")
        code_1, body_1 = dispatch_promo_api(self.service, "POST", "/api/allocate", body=req_payload)
        self.assertEqual(code_1, 200)

        rollover = _load_sample("policy_cap_rollover_scenario.json")
        code_p, body_p = dispatch_promo_api(
            self.service,
            "POST",
            "/api/policy/publish",
            body=rollover["policy_v2_encore"],
        )
        self.assertEqual(code_p, 201)
        self.assertEqual(body_p["policy"]["version"], 2)

        # Overlapping policy returns 409 Conflict
        dirty = _load_sample("degraded_edge_cases.json")
        code_c, body_c = dispatch_promo_api(
            self.service,
            "POST",
            "/api/policy/publish",
            body=dirty["overlapping_policy"],
        )
        self.assertEqual(code_c, 409)
        self.assertEqual(body_c["error"], "POLICY_WINDOW_OVERLAP")

        encore_req = {
            **req_payload,
            "request_id": "req_api_v2",
            "now_iso": "2026-11-12T00:30:00+00:00",
            "candidates": [
                {**c, "countdown_end_iso": "2026-11-12T01:00:00+00:00"}
                for c in req_payload["candidates"]
            ],
        }
        code_2, body_2 = dispatch_promo_api(self.service, "POST", "/api/allocate", body=encore_req)
        self.assertEqual(code_2, 200)
        self.assertEqual(body_2["receipt"]["policy_version"], 2)
        self.assertEqual(body_2["urgency_cache_stats"]["invalidations"], 1)
        self.assertLessEqual(
            body_2["channel_quotas"]["sponsored_ad"],
            body_1["channel_quotas"]["sponsored_ad"],
        )

    def test_http_api_unknown_route_returns_404(self) -> None:
        code, body = dispatch_promo_api(self.service, "GET", "/api/nonexistent")
        self.assertEqual(code, 404)
        self.assertEqual(body["error"], "ROUTE_NOT_FOUND")


class TestSeckillHttpApiE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_e2e_seckill_")
        self.db_path = Path(self._tmp.name) / "seckill_e2e.sqlite3"
        self.promo_service = PromoReceiptService(self.db_path)
        self.seckill_service = SeckillSettlementService(
            self.promo_service.store,
            config={
                "seckill_settlement": {
                    "brand_hourly_capacity": 1,
                    "shop_hourly_capacity": 2,
                }
            },
        )
        self.order = {
            "order_no": "SK-E2E-0001",
            "venue_id": "double11_main_hall",
            "campaign_id": "cmp_2026_d11_peak",
            "now_iso": "2026-11-11T22:40:00+00:00",
            "brand_id": "BR-AURA",
            "shop_id": "SH-AURA-01",
            "sku_id": "SKU-1001",
            "policy_mode": "WAIT_CONFIRM",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _dispatch(self, method: str, path: str, body=None):
        return dispatch_promo_api(
            self.promo_service,
            method,
            path,
            body=body,
            seckill_service=self.seckill_service,
        )

    def test_seckill_routes_registered(self) -> None:
        code, body = dispatch_promo_api(self.promo_service, "GET", "/routes")
        self.assertEqual(code, 200)
        paths = {route["path"] for route in body["routes"]}
        self.assertIn("/api/seckill/settle", paths)
        self.assertIn("/api/seckill/reconcile", paths)

    def test_settle_replay_conflict_and_reconcile_endpoints(self) -> None:
        code_settle, body_settle = self._dispatch(
            "POST", "/api/seckill/settle", body=dict(self.order)
        )
        self.assertEqual(code_settle, 200)
        self.assertEqual(body_settle["state"], "SETTLED")

        # Same-parameter retry is an idempotent replay, not a second deduction.
        code_replay, body_replay = self._dispatch(
            "POST", "/api/seckill/settle", body=dict(self.order)
        )
        self.assertEqual(code_replay, 200)
        self.assertTrue(body_replay["idempotent_replay"])

        # Same order number with changed content -> 409 Conflict.
        changed = {**self.order, "sku_id": "SKU-CHANGED"}
        code_conflict, body_conflict = self._dispatch(
            "POST", "/api/seckill/settle", body=changed
        )
        self.assertEqual(code_conflict, 409)
        self.assertEqual(body_conflict["error"], "IDEMPOTENCY_CONTENT_MISMATCH")

        code_dec, body_dec = self._dispatch(
            "GET", "/api/seckill/decisions?brand_id=BR-AURA"
        )
        self.assertEqual(code_dec, 200)
        self.assertEqual(body_dec["count"], 1)
        self.assertEqual(body_dec["decisions"][0]["chosen_side"], "HOLD_LAST_SLOT")

        code_rec, body_rec = self._dispatch("GET", "/api/seckill/reconcile")
        self.assertEqual(code_rec, 200)
        self.assertTrue(body_rec["balanced"])
        self.assertEqual(body_rec["processing_orders"], [])

    def test_recover_endpoint_repairs_processing_order(self) -> None:
        def crash_hook(order_no, context):
            raise RuntimeError("simulated crash")

        crashing = SeckillSettlementService(
            self.promo_service.store,
            config={"seckill_settlement": {"brand_hourly_capacity": 1, "shop_hourly_capacity": 2}},
            crash_after_reserve_hook=crash_hook,
        )
        with self.assertRaises(RuntimeError):
            crashing.settle(dict(self.order))

        code, body = self._dispatch("POST", "/api/seckill/recover", body={})
        self.assertEqual(code, 200)
        self.assertEqual(body["recovered_count"], 1)
        self.assertEqual(body["results"][0]["state"], "SETTLED")

        code_rec, body_rec = self._dispatch("GET", "/api/seckill/reconcile")
        self.assertTrue(body_rec["balanced"])


if __name__ == "__main__":
    unittest.main()
