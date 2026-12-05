"""Unit tests for M5 countdown_urgency_decay (includes TRAP-54 policy-hash cache invalidation)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from promo_slot_allocator.brand_freq_capper.contracts import CampaignPolicySpec
from promo_slot_allocator.brand_freq_capper.service import BrandFreqCapperService
from promo_slot_allocator.core.promo_store import PromoSQLiteStore
from promo_slot_allocator.countdown_urgency_decay.service import CountdownUrgencyService
from promo_slot_allocator.margin_floor_guard.contracts import CommissionBreakdown, GuardVerdict
from promo_slot_allocator.multitask_bid_ranker.contracts import CandidateListing, ScoredListing


def _approved_verdict(
    sku_id: str,
    *,
    channel: str = "flash_deal",
    countdown_end_iso: str = "2026-11-11T22:55:00+00:00",
    stock_remaining: int = 20,
    stock_initial: int = 400,
    score: float = 0.75,
) -> GuardVerdict:
    cand = CandidateListing(
        sku_id=sku_id,
        brand_id="BR-URG",
        shop_id="SH-URG",
        category="beauty_skincare",
        channel=channel,
        tier="flagship",
        list_price=Decimal("300.00"),
        platform_subsidy=Decimal("20.00"),
        landed_cost=Decimal("160.00"),
        commission_rate=Decimal("0.0600"),
        ad_bid_cpm=Decimal("0.00"),
        predicted_ctr=0.14,
        predicted_cvr=0.18,
        historical_position=2,
        logged_propensity=0.70,
        stock_remaining=stock_remaining,
        stock_initial=stock_initial,
        countdown_end_iso=countdown_end_iso,
    )
    scored = ScoredListing(cand, 1.4, 0.7, False, 0.14, 10.0, 0.0, 0.7, 0.0, score, 1)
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
    return GuardVerdict(scored, "APPROVED", "MR_GLOBAL", ("MR_GLOBAL",), score, breakdown, "PASSED")


class TestCountdownUrgencyDecay(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_urgency_")
        self.store = PromoSQLiteStore(Path(self._tmp.name) / "urgency.sqlite3")
        self.capper = BrandFreqCapperService(self.store)
        self.policy_v1 = self.capper.publish_policy(
            CampaignPolicySpec.from_dict(
                {
                    "campaign_id": "cmp_d11",
                    "venue_id": "double11_main_hall",
                    "version": 1,
                    "effective_from": "2026-11-11T00:00:00+00:00",
                    "effective_to": "2026-11-12T00:00:00+00:00",
                    "ad_ratio_cap": 0.30,
                    "flash_ratio_target": 0.25,
                    "brand_window_cap": 2,
                    "shop_window_cap": 2,
                    "min_ad_gap": 2,
                    "urgency_gamma": 0.40,
                    "post_deadline_penalty": 0.15,
                }
            )
        ).policy
        self.service = CountdownUrgencyService(self.capper)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap54_policy_publish_invalidates_stale_urgency_curve_cache(self) -> None:
        """TRAP-54: Publishing policy v2 with higher urgency_gamma evicts stale v1 curve cache."""
        verdict = _approved_verdict("SKU-CACHE-1", countdown_end_iso="2026-11-11T22:55:00+00:00")
        now = "2026-11-11T22:48:00+00:00"

        rep_v1 = self.service.adjust_listings([verdict], venue_id="double11_main_hall", now_iso=now)
        rep_v1_hit = self.service.adjust_listings([verdict], venue_id="double11_main_hall", now_iso=now)
        self.assertGreaterEqual(rep_v1_hit.cache_stats.cache_hits, 1)
        self.assertEqual(rep_v1_hit.cache_stats.invalidations, 0)

        # Publish v2 superseding v1 with higher urgency_gamma (0.40 -> 0.90)
        self.capper.publish_policy(
            CampaignPolicySpec.from_dict(
                {
                    "campaign_id": "cmp_d11",
                    "venue_id": "double11_main_hall",
                    "version": 2,
                    "effective_from": "2026-11-11T00:00:00+00:00",
                    "effective_to": "2026-11-12T00:00:00+00:00",
                    "ad_ratio_cap": 0.30,
                    "flash_ratio_target": 0.25,
                    "brand_window_cap": 2,
                    "shop_window_cap": 2,
                    "min_ad_gap": 2,
                    "urgency_gamma": 0.90,
                    "post_deadline_penalty": 0.10,
                }
            ),
            supersede_same_campaign=True,
        )

        rep_v2 = self.service.adjust_listings([verdict], venue_id="double11_main_hall", now_iso=now)
        self.assertEqual(rep_v2.policy_version, 2)
        self.assertEqual(rep_v2.cache_stats.invalidations, 1)
        self.assertNotEqual(rep_v1.policy_hash, rep_v2.policy_hash)
        self.assertGreater(
            rep_v2.eligible_listings[0].urgency_multiplier,
            rep_v1.eligible_listings[0].urgency_multiplier,
        )

    def test_expired_flash_deal_is_hard_suppressed(self) -> None:
        expired = _approved_verdict("SKU-EXP", channel="flash_deal", countdown_end_iso="2026-11-11T22:00:00+00:00")
        rep = self.service.adjust_listings([expired], venue_id="double11_main_hall", now_iso="2026-11-11T22:30:00+00:00")
        self.assertEqual(len(rep.eligible_listings), 0)
        self.assertEqual(len(rep.suppressed_listings), 1)
        self.assertTrue(rep.suppressed_listings[0].suppressed_expired)
        self.assertEqual(rep.suppressed_listings[0].final_utility, 0.0)

    def test_expired_organic_listing_penalized_rather_than_hard_deleted(self) -> None:
        org = _approved_verdict("SKU-ORG-EXP", channel="organic", countdown_end_iso="2026-11-11T22:00:00+00:00", score=0.80)
        rep = self.service.adjust_listings([org], venue_id="double11_main_hall", now_iso="2026-11-11T22:30:00+00:00")
        self.assertEqual(len(rep.eligible_listings), 1)
        self.assertLess(rep.eligible_listings[0].final_utility, 0.25)

    def test_final_sprint_outscores_distant_countdown(self) -> None:
        sprint = _approved_verdict("SKU-SPRINT", countdown_end_iso="2026-11-11T22:55:00+00:00", stock_remaining=200, stock_initial=200)
        distant = _approved_verdict("SKU-FAR", countdown_end_iso="2026-11-12T10:00:00+00:00", stock_remaining=200, stock_initial=200)
        rep = self.service.adjust_listings([distant, sprint], venue_id="double11_main_hall", now_iso="2026-11-11T22:48:00+00:00")
        self.assertEqual(rep.eligible_listings[0].verdict.listing.candidate.sku_id, "SKU-SPRINT")
        self.assertEqual(rep.eligible_listings[0].phase, "final_sprint")

    def test_low_stock_scarcity_bonus_lifts_utility(self) -> None:
        scarce = _approved_verdict("SKU-SCARCE", stock_remaining=10, stock_initial=400)
        plenty = _approved_verdict("SKU-PLENTY", stock_remaining=380, stock_initial=400)
        rep = self.service.adjust_listings([plenty, scarce], venue_id="double11_main_hall", now_iso="2026-11-11T22:45:00+00:00")
        self.assertGreater(rep.eligible_listings[0].scarcity_bonus, 0.0)
        self.assertEqual(rep.eligible_listings[0].verdict.listing.candidate.sku_id, "SKU-SCARCE")

    def test_zero_stock_item_is_suppressed(self) -> None:
        oos = _approved_verdict("SKU-OOS", stock_remaining=0, stock_initial=100)
        rep = self.service.adjust_listings([oos], venue_id="double11_main_hall", now_iso="2026-11-11T22:45:00+00:00")
        self.assertEqual(len(rep.eligible_listings), 0)
        self.assertEqual(rep.suppressed_listings[0].phase, "out_of_stock")


if __name__ == "__main__":
    unittest.main()
