"""Unit tests for M2 multitask_bid_ranker (includes TRAP-50 clipped IPS debiasing)."""

from __future__ import annotations

from decimal import Decimal
import unittest

from promo_slot_allocator.campaign_intent_scorer.contracts import (
    ChannelLogits,
    PromoIntentFeature,
)
from promo_slot_allocator.campaign_intent_scorer.service import CampaignIntentService
from promo_slot_allocator.core.promo_store import InvalidCandidateError
from promo_slot_allocator.multitask_bid_ranker.contracts import CandidateListing
from promo_slot_allocator.multitask_bid_ranker.ips_fusion_engine import (
    compute_clipped_ips_weight,
)
from promo_slot_allocator.multitask_bid_ranker.service import MultitaskBidRankerService


def _make_candidate(
    sku_id: str,
    *,
    channel: str = "organic",
    price: str = "300.00",
    bid: str = "0.00",
    ctr: float = 0.12,
    cvr: float = 0.15,
    pos: int = 2,
    propensity: float = 0.70,
) -> CandidateListing:
    return CandidateListing(
        sku_id=sku_id,
        brand_id=f"BR-{sku_id}",
        shop_id=f"SH-{sku_id}",
        category="beauty_skincare",
        channel=channel,
        tier="flagship",
        list_price=Decimal(price),
        platform_subsidy=Decimal("20.00"),
        landed_cost=Decimal("150.00"),
        commission_rate=Decimal("0.0600"),
        ad_bid_cpm=Decimal(bid),
        predicted_ctr=ctr,
        predicted_cvr=cvr,
        historical_position=pos,
        logged_propensity=propensity,
        stock_remaining=100,
        stock_initial=200,
        countdown_end_iso="2026-11-11T23:30:00+00:00",
    )


class TestMultitaskBidRanker(unittest.TestCase):
    def setUp(self) -> None:
        self.intent = CampaignIntentService().score_intent(
            PromoIntentFeature(
                user_id="u_rank_1",
                flash_clicks_1h=5,
                coupon_claims_24h=3,
                brand_repeat_orders=2,
                organic_browse_depth=10,
                cart_value_cny=450.0,
                channel_logits=ChannelLogits(1.8, 1.2, 1.1, 1.6),
                campaign_stage="peak",
            )
        )
        self.ranker = MultitaskBidRankerService(ips_propensity_floor=0.08, ips_max_weight=8.0)

    def test_trap50_clipped_ips_prevents_deep_slot_variance_explosion(self) -> None:
        """TRAP-50: Tiny logged propensity (0.001 at pos=25) is clipped instead of 1000x explosion."""
        weight, eff_p, clipped = compute_clipped_ips_weight(
            historical_position=25,
            logged_propensity=0.001,
            propensity_floor=0.08,
            max_weight=8.0,
        )
        self.assertTrue(clipped)
        self.assertGreaterEqual(eff_p, 0.08)
        self.assertLessEqual(weight, 8.0)

        strong_top = _make_candidate("SKU-STRONG", ctr=0.18, cvr=0.22, price="500.00", pos=1, propensity=0.85)
        noisy_deep = _make_candidate("SKU-NOISY", ctr=0.04, cvr=0.05, price="120.00", pos=25, propensity=0.001)
        summary = self.ranker.rank_candidates([noisy_deep, strong_top], self.intent)
        self.assertEqual(summary.clipped_propensity_count, 1)
        self.assertEqual(summary.ranked_listings[0].candidate.sku_id, "SKU-STRONG")

    def test_heterogeneous_ad_ecpm_and_organic_gmv_fusion(self) -> None:
        organic_item = _make_candidate("SKU-ORG", channel="organic", price="420.00", bid="0.00", ctr=0.11, cvr=0.14)
        high_bid_ad = _make_candidate("SKU-AD-HI", channel="sponsored_ad", price="420.00", bid="85.00", ctr=0.11, cvr=0.14)
        low_bid_ad = _make_candidate("SKU-AD-LO", channel="sponsored_ad", price="420.00", bid="12.00", ctr=0.11, cvr=0.14)

        summary = self.ranker.rank_candidates([organic_item, high_bid_ad, low_bid_ad], self.intent)
        scores = {item.candidate.sku_id: item.fused_score for item in summary.ranked_listings}
        self.assertGreater(scores["SKU-AD-HI"], scores["SKU-AD-LO"])
        self.assertGreater(scores["SKU-AD-HI"], scores["SKU-ORG"])

    def test_deduplication_keeps_higher_ctr_listing(self) -> None:
        low = _make_candidate("SKU-DUP", ctr=0.08)
        high = _make_candidate("SKU-DUP", ctr=0.19)
        summary = self.ranker.rank_candidates([low, high], self.intent)
        self.assertEqual(len(summary.ranked_listings), 1)
        self.assertEqual(summary.deduplicated_skus, ("SKU-DUP",))
        self.assertAlmostEqual(summary.ranked_listings[0].candidate.predicted_ctr, 0.19)

    def test_empty_candidate_list_returns_empty_summary(self) -> None:
        summary = self.ranker.rank_candidates([], self.intent)
        self.assertEqual(summary.ranked_listings, ())
        self.assertEqual(summary.mean_ips_weight, 0.0)
        self.assertEqual(summary.clipped_propensity_count, 0)

    def test_deterministic_tie_breaking_by_sku_id(self) -> None:
        c_b = _make_candidate("SKU-B", ctr=0.12, cvr=0.15, price="300.00")
        c_a = _make_candidate("SKU-A", ctr=0.12, cvr=0.15, price="300.00")
        summary = self.ranker.rank_candidates([c_b, c_a], self.intent)
        self.assertEqual([s.candidate.sku_id for s in summary.ranked_listings], ["SKU-A", "SKU-B"])

    def test_invalid_propensity_or_ctr_raises_error(self) -> None:
        with self.assertRaises(InvalidCandidateError):
            _make_candidate("SKU-BAD", propensity=0.0).validate()
        with self.assertRaises(InvalidCandidateError):
            _make_candidate("SKU-BAD2", ctr=1.5).validate()


if __name__ == "__main__":
    unittest.main()
