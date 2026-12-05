"""Unit tests for M1 campaign_intent_scorer (includes TRAP-31 numerical stability)."""

from __future__ import annotations

import math
import unittest

from promo_slot_allocator.campaign_intent_scorer.contracts import (
    ChannelLogits,
    PromoIntentFeature,
)
from promo_slot_allocator.campaign_intent_scorer.intent_softmax import (
    stable_log_sum_exp,
    stabilized_softmax,
)
from promo_slot_allocator.campaign_intent_scorer.service import CampaignIntentService
from promo_slot_allocator.core.promo_store import InvalidCandidateError


class TestCampaignIntentScorer(unittest.TestCase):
    def setUp(self) -> None:
        self.service = CampaignIntentService(base_temperature=1.15)

    def test_trap31_extreme_logits_no_overflow_or_nan(self) -> None:
        """TRAP-31: Log-sum-exp shift prevents OverflowError/NaN on extreme +/-480 logits."""
        feature = PromoIntentFeature(
            user_id="u_extreme_01",
            flash_clicks_1h=18,
            coupon_claims_24h=1,
            brand_repeat_orders=0,
            organic_browse_depth=2,
            cart_value_cny=120.0,
            channel_logits=ChannelLogits(
                flash_burst=480.0,
                coupon_hunter=-460.0,
                brand_loyal=-390.0,
                organic_browse=479.0,
            ),
            campaign_stage="peak",
        )
        profile = self.service.score_intent(feature)
        self.assertTrue(profile.diagnostics["extreme_logit_stabilized"])
        total_prob = sum(profile.channel_weights.values())
        self.assertAlmostEqual(total_prob, 1.0, places=9)
        for prob in profile.channel_weights.values():
            self.assertFalse(math.isnan(prob))
            self.assertFalse(math.isinf(prob))
            self.assertGreaterEqual(prob, 0.0)
        self.assertEqual(profile.dominant_intent, "flash_burst")

    def test_trap31_all_deep_negative_logits_still_sum_to_one(self) -> None:
        """TRAP-31: All strongly negative logits (-950..-945) avoid 0/0 underflow."""
        weights, lse = stabilized_softmax(
            {
                "flash_burst": -950.0,
                "coupon_hunter": -945.0,
                "brand_loyal": -948.0,
                "organic_browse": -946.0,
            },
            temperature=1.0,
        )
        self.assertFalse(math.isnan(lse))
        self.assertAlmostEqual(sum(weights.values()), 1.0, places=9)
        self.assertGreater(weights["coupon_hunter"], weights["flash_burst"])

    def test_stage_prior_shifts_peak_vs_preheat_distribution(self) -> None:
        base_logits = ChannelLogits(1.0, 1.0, 1.0, 1.0)
        peak_prof = self.service.score_intent(
            PromoIntentFeature("u_stage", 3, 2, 1, 5, 200.0, base_logits, "peak")
        )
        preheat_prof = self.service.score_intent(
            PromoIntentFeature("u_stage", 3, 2, 1, 5, 200.0, base_logits, "preheat")
        )
        self.assertGreater(
            peak_prof.channel_weights["flash_burst"],
            preheat_prof.channel_weights["flash_burst"],
        )
        self.assertGreater(
            preheat_prof.channel_weights["coupon_hunter"],
            peak_prof.channel_weights["coupon_hunter"],
        )

    def test_adaptive_temperature_sharpens_on_intense_flash_clicks(self) -> None:
        logits = ChannelLogits(2.0, 0.5, 0.4, 0.3)
        intense = self.service.score_intent(
            PromoIntentFeature("u_fast", 15, 0, 0, 1, 50.0, logits, "peak")
        )
        broad = self.service.score_intent(
            PromoIntentFeature("u_slow", 1, 0, 0, 20, 50.0, logits, "peak")
        )
        self.assertLess(intense.effective_temperature, broad.effective_temperature)
        self.assertLess(intense.entropy, broad.entropy)

    def test_invalid_non_finite_logit_rejected(self) -> None:
        with self.assertRaises(InvalidCandidateError):
            PromoIntentFeature.from_dict(
                {
                    "user_id": "u_bad",
                    "channel_logits": {"flash_burst": float("nan")},
                }
            )

    def test_batch_scoring_and_log_sum_exp_monotonicity(self) -> None:
        self.assertGreater(stable_log_sum_exp([10.0, 10.0]), 10.0)
        batch = self.service.score_batch(
            [
                PromoIntentFeature("u1", 5, 2, 1, 3, 300.0, ChannelLogits(2.0, 1.0, 0.5, 0.2), "peak"),
                PromoIntentFeature("u2", 0, 4, 2, 12, 800.0, ChannelLogits(0.1, 1.8, 1.2, 1.5), "encore"),
            ]
        )
        self.assertEqual(len(batch.profiles), 2)
        self.assertEqual(batch.stage_distribution, {"peak": 1, "encore": 1})
        self.assertGreater(batch.mean_entropy, 0.0)


if __name__ == "__main__":
    unittest.main()
