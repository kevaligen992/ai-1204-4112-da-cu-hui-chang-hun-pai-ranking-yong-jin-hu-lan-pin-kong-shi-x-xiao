"""Unit tests for M6 slot_constraint_solver (TRAP-24 quota conservation & TRAP-43 safe metrics)."""

from __future__ import annotations

from decimal import Decimal
import math
from pathlib import Path
import tempfile
import unittest

from promo_slot_allocator.brand_freq_capper.contracts import CampaignPolicySpec
from promo_slot_allocator.brand_freq_capper.service import BrandFreqCapperService
from promo_slot_allocator.core.promo_store import PromoSQLiteStore, SlotBudgetError
from promo_slot_allocator.countdown_urgency_decay.contracts import (
    CountdownWindow,
    UrgencyAdjustedListing,
)
from promo_slot_allocator.margin_floor_guard.contracts import CommissionBreakdown, GuardVerdict
from promo_slot_allocator.multitask_bid_ranker.contracts import CandidateListing, ScoredListing
from promo_slot_allocator.slot_constraint_solver.contracts import SlotAllocationRequest
from promo_slot_allocator.slot_constraint_solver.quota_conserver import allocate_integer_quotas
from promo_slot_allocator.slot_constraint_solver.service import SlotConstraintSolverService


def _eligible(
    sku_id: str,
    brand_id: str,
    shop_id: str,
    channel: str,
    utility: float,
) -> UrgencyAdjustedListing:
    cand = CandidateListing(
        sku_id=sku_id,
        brand_id=brand_id,
        shop_id=shop_id,
        category="beauty_skincare",
        channel=channel,
        tier="flagship",
        list_price=Decimal("300.00"),
        platform_subsidy=Decimal("20.00"),
        landed_cost=Decimal("160.00"),
        commission_rate=Decimal("0.0600"),
        ad_bid_cpm=Decimal("45.00") if channel == "sponsored_ad" else Decimal("0.00"),
        predicted_ctr=0.14,
        predicted_cvr=0.18,
        historical_position=2,
        logged_propensity=0.70,
        stock_remaining=80,
        stock_initial=200,
        countdown_end_iso="2026-11-11T23:30:00+00:00",
    )
    scored = ScoredListing(cand, 1.4, 0.7, False, 0.14, 10.0, 0.01, 0.7, 0.5, utility, 1)
    breakdown = CommissionBreakdown(
        Decimal("280.00"),
        Decimal("160.00"),
        Decimal("16.80"),
        Decimal("1.68"),
        Decimal("0.00"),
        Decimal("118.32"),
        Decimal("0.4226"),
        Decimal("0.0667"),
    )
    verdict = GuardVerdict(scored, "APPROVED", "MR_GLOBAL", ("MR_GLOBAL",), utility, breakdown, "PASSED")
    window = CountdownWindow(sku_id, channel, "2026-11-11T22:40:00+00:00", "2026-11-11T23:30:00+00:00", 3000.0, 80, 200, False)
    return UrgencyAdjustedListing(verdict, window, "surge_hour", 1.15, 0.0, utility, False, "hash_v1")


class TestSlotConstraintSolver(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_solver_")
        self.store = PromoSQLiteStore(Path(self._tmp.name) / "solver.sqlite3")
        self.capper = BrandFreqCapperService(self.store)
        self.policy = self.capper.publish_policy(
            CampaignPolicySpec.from_dict(
                {
                    "campaign_id": "cmp_d11",
                    "venue_id": "double11_main_hall",
                    "version": 1,
                    "effective_from": "2026-11-11T00:00:00+00:00",
                    "effective_to": "2026-11-12T00:00:00+00:00",
                    "ad_ratio_cap": 0.30,
                    "flash_ratio_target": 0.25,
                    "brand_window_cap": 1,
                    "shop_window_cap": 1,
                    "min_ad_gap": 2,
                    "urgency_gamma": 0.45,
                    "post_deadline_penalty": 0.15,
                }
            )
        ).policy
        self.solver = SlotConstraintSolverService(self.capper)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap24_largest_remainder_strictly_conserves_total_slots(self) -> None:
        """TRAP-24: Integer slot quotas strictly sum to total_slots across tricky prime counts."""
        for total in (1, 3, 7, 10, 11, 13, 19, 25):
            quotas = allocate_integer_quotas(
                total,
                {"organic": 1 / 3, "sponsored_ad": 1 / 3, "flash_deal": 1 / 3},
                ad_ratio_cap=0.30,
                flash_ratio_target=1 / 3,
            )
            self.assertEqual(sum(quotas.values()), total)
            self.assertLessEqual(quotas["sponsored_ad"], math.floor(total * 0.30 + 1e-12))

    def test_trap43_empty_eligible_pool_returns_safe_bounded_metrics(self) -> None:
        """TRAP-43: Zero eligible candidates produce NO_ELIGIBLE_CANDIDATES without NaN or ZeroDivisionError."""
        req = SlotAllocationRequest(
            request_id="req_empty_01",
            venue_id="double11_main_hall",
            now_iso="2026-11-11T22:40:00+00:00",
            total_slots=8,
        )
        plan = self.solver.solve(req, [])
        self.assertEqual(plan.slots, ())
        self.assertEqual(plan.metrics.allocated_slots, 0)
        self.assertEqual(plan.metrics.fill_rate, 0.0)
        self.assertIsNone(plan.metrics.mean_utility)
        self.assertIsNone(plan.metrics.mean_margin_rate)
        self.assertEqual(plan.metrics.ndcg_proxy, 0.0)
        self.assertEqual(plan.metrics.degraded_reason, "NO_ELIGIBLE_CANDIDATES")
        self.assertTrue(plan.metrics.quota_conserved)

    def test_min_ad_gap_prevents_adjacent_sponsored_ads(self) -> None:
        pool = [
            _eligible("SKU-AD1", "BR-1", "SH-1", "sponsored_ad", 0.99),
            _eligible("SKU-AD2", "BR-2", "SH-2", "sponsored_ad", 0.98),
            _eligible("SKU-ORG1", "BR-3", "SH-3", "organic", 0.85),
            _eligible("SKU-ORG2", "BR-4", "SH-4", "organic", 0.82),
            _eligible("SKU-FL1", "BR-5", "SH-5", "flash_deal", 0.80),
            _eligible("SKU-FL2", "BR-6", "SH-6", "flash_deal", 0.79),
            _eligible("SKU-ORG3", "BR-7", "SH-7", "organic", 0.78),
            _eligible("SKU-ORG4", "BR-8", "SH-8", "organic", 0.76),
        ]
        req = SlotAllocationRequest(
            "req_gap",
            "double11_main_hall",
            "2026-11-11T22:40:00+00:00",
            8,
            channel_ratios={"organic": 0.45, "sponsored_ad": 0.30, "flash_deal": 0.25},
        )
        plan = self.solver.solve(req, pool)
        ad_indices = [item.slot_index for item in plan.slots if item.channel == "sponsored_ad"]
        self.assertEqual(len(ad_indices), 2)
        self.assertGreater(ad_indices[1] - ad_indices[0], self.policy.min_ad_gap)

    def test_brand_cap_blocks_second_sku_of_same_brand(self) -> None:
        pool = [
            _eligible("SKU-A1", "BR-SAME", "SH-1", "organic", 0.95),
            _eligible("SKU-A2", "BR-SAME", "SH-2", "flash_deal", 0.92),
            _eligible("SKU-B1", "BR-OTHER", "SH-3", "organic", 0.80),
        ]
        req = SlotAllocationRequest("req_cap", "double11_main_hall", "2026-11-11T22:40:00+00:00", 3)
        plan = self.solver.solve(req, pool)
        placed_skus = [item.sku_id for item in plan.slots]
        self.assertIn("SKU-A1", placed_skus)
        self.assertNotIn("SKU-A2", placed_skus)
        self.assertEqual(plan.rejected_reasons["SKU-A2"], "brand_cap_exhausted")

    def test_zero_total_slots_request_degrades_cleanly(self) -> None:
        req = SlotAllocationRequest("req_zero", "double11_main_hall", "2026-11-11T22:40:00+00:00", 0)
        plan = self.solver.solve(req, [_eligible("SKU-1", "BR-1", "SH-1", "organic", 0.90)])
        self.assertEqual(plan.metrics.degraded_reason, "ZERO_SLOTS_REQUESTED")
        self.assertEqual(plan.slots, ())

    def test_negative_total_slots_raises_slot_budget_error(self) -> None:
        req = SlotAllocationRequest("req_neg", "double11_main_hall", "2026-11-11T22:40:00+00:00", -2)
        with self.assertRaises(SlotBudgetError):
            self.solver.solve(req, [])


if __name__ == "__main__":
    unittest.main()
