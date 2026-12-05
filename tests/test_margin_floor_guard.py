"""Unit tests for M3 margin_floor_guard (includes TRAP-19 Decimal & priority arbitration)."""

from __future__ import annotations

from decimal import Decimal
import unittest

from promo_slot_allocator.margin_floor_guard.commission_arbitrator import (
    arbitrate_winning_rule,
    compute_commission_breakdown,
)
from promo_slot_allocator.margin_floor_guard.contracts import MarginRule
from promo_slot_allocator.margin_floor_guard.service import MarginFloorGuardService
from promo_slot_allocator.multitask_bid_ranker.contracts import CandidateListing, ScoredListing


def _scored(
    sku_id: str,
    *,
    category: str = "consumer_electronics",
    tier: str = "standard",
    channel: str = "organic",
    price: str = "100.00",
    subsidy: str = "0.00",
    cost: str = "91.40",
    commission: str = "0.0400",
    bid: str = "0.00",
    fused: float = 0.80,
) -> ScoredListing:
    cand = CandidateListing(
        sku_id=sku_id,
        brand_id="BR-M3",
        shop_id="SH-M3",
        category=category,
        channel=channel,
        tier=tier,
        list_price=Decimal(price),
        platform_subsidy=Decimal(subsidy),
        landed_cost=Decimal(cost),
        commission_rate=Decimal(commission),
        ad_bid_cpm=Decimal(bid),
        predicted_ctr=0.12,
        predicted_cvr=0.15,
        historical_position=2,
        logged_propensity=0.70,
        stock_remaining=80,
        stock_initial=100,
        countdown_end_iso="2026-11-11T23:30:00+00:00",
    )
    return ScoredListing(
        candidate=cand,
        ips_weight=1.4,
        effective_propensity=0.7,
        propensity_clipped=False,
        debiased_ctr=0.12,
        expected_gmv=15.0,
        expected_ecpm=0.0,
        normalized_gmv=0.7,
        normalized_ecpm=0.0,
        fused_score=fused,
        initial_rank=1,
    )


class TestMarginFloorGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = [
            MarginRule("MR_GLOBAL", "global", "*", 10, Decimal("0.0800"), Decimal("0.0300"), True, Decimal("0.2500"), "DEMOTED"),
            MarginRule("MR_3C", "category", "consumer_electronics", 40, Decimal("0.0550"), Decimal("0.0250"), True, Decimal("0.2000"), "BLOCKED"),
            MarginRule("MR_LOSS_WATCH", "tier", "loss_leader_watch", 90, Decimal("0.0200"), Decimal("0.0150"), False, Decimal("0.1500"), "BLOCKED"),
        ]
        self.service = MarginFloorGuardService(self.rules, gateway_fee_rate=Decimal("0.006"))

    def test_trap19_exact_decimal_boundary_avoids_float_drift(self) -> None:
        """TRAP-19: Exact Decimal math passes candidate sitting precisely on 0.0800 floor."""
        # net_price = 100.00, gateway_fee = 0.60, cost = 91.40 -> net_contribution = 8.00 -> exact 0.0800
        item = _scored(
            "SKU-EXACT-BOUNDARY",
            category="home_appliance",
            price="100.00",
            subsidy="0.00",
            cost="91.40",
            commission="0.0300",
        )
        verdict = self.service.evaluate_single(item)
        self.assertEqual(verdict.breakdown.net_margin_rate, Decimal("0.0800"))
        self.assertEqual(verdict.verdict, "APPROVED")

    def test_trap19_priority_arbitration_picks_tier_override_over_category_and_global(self) -> None:
        """TRAP-19: Conflicting global + category + tier rules deterministically pick highest priority."""
        item = _scored(
            "SKU-CONFLICT",
            category="consumer_electronics",
            tier="loss_leader_watch",
            channel="sponsored_ad",
            price="200.00",
            subsidy="40.00",
            cost="156.00",
            commission="0.0120",
            bid="90.00",
        )
        winner, matched = arbitrate_winning_rule(self.rules, item.candidate)
        self.assertEqual(winner.rule_id, "MR_LOSS_WATCH")
        self.assertEqual(matched, ("MR_LOSS_WATCH", "MR_3C", "MR_GLOBAL"))
        verdict = self.service.evaluate_single(item)
        self.assertEqual(verdict.verdict, "BLOCKED")
        self.assertEqual(verdict.breakdown.ad_offset_credit, Decimal("0.00"))

    def test_negative_margin_always_hard_blocked_even_under_demote_rule(self) -> None:
        item = _scored(
            "SKU-NEG",
            category="home_appliance",
            price="100.00",
            subsidy="30.00",
            cost="80.00",
            commission="0.0500",
        )
        verdict = self.service.evaluate_single(item)
        self.assertEqual(verdict.verdict, "BLOCKED")
        self.assertLess(verdict.breakdown.net_contribution, Decimal("0"))

    def test_demoted_rule_scales_score_without_blocking(self) -> None:
        item = _scored(
            "SKU-DEMOTE",
            category="home_appliance",
            price="100.00",
            subsidy="0.00",
            cost="94.00",
            commission="0.0400",
            fused=0.90,
        )
        verdict = self.service.evaluate_single(item)
        self.assertEqual(verdict.verdict, "DEMOTED")
        self.assertLess(verdict.adjusted_score, item.fused_score)
        self.assertGreater(verdict.adjusted_score, 0.0)

    def test_ad_offset_credit_lifts_sponsored_ad_when_allowed(self) -> None:
        item = _scored(
            "SKU-AD-OFFSET",
            category="consumer_electronics",
            channel="sponsored_ad",
            price="100.00",
            subsidy="0.00",
            cost="94.00",
            commission="0.0300",
            bid="60.00",
        )
        breakdown = compute_commission_breakdown(item.candidate, self.rules[1], gateway_fee_rate=Decimal("0.006"))
        self.assertGreater(breakdown.ad_offset_credit, Decimal("0.00"))

    def test_batch_audit_partitions_approved_demoted_blocked(self) -> None:
        ok_item = _scored("SKU-OK", category="home_appliance", price="200.00", cost="140.00", commission="0.0500")
        dem_item = _scored("SKU-DEM", category="home_appliance", price="100.00", cost="94.00", commission="0.0400")
        blk_item = _scored("SKU-BLK", category="consumer_electronics", price="100.00", cost="96.00", commission="0.0100")
        report = self.service.evaluate_batch([ok_item, dem_item, blk_item])
        self.assertEqual(report.total_evaluated, 3)
        self.assertEqual(len(report.approved_listings), 1)
        self.assertEqual(len(report.demoted_listings), 1)
        self.assertEqual(len(report.blocked_listings), 1)


if __name__ == "__main__":
    unittest.main()
