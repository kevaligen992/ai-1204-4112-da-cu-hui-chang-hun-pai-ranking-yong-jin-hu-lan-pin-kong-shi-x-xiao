"""Unit tests for M4 brand_freq_capper (includes TRAP-25 window overlap detection)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from promo_slot_allocator.brand_freq_capper.contracts import CampaignPolicySpec
from promo_slot_allocator.brand_freq_capper.service import BrandFreqCapperService
from promo_slot_allocator.core.promo_store import PolicyOverlapError, PromoSQLiteStore


def _policy(
    campaign_id: str,
    version: int,
    start: str,
    end: str,
    *,
    brand_cap: int = 2,
    shop_cap: int = 2,
    urgency_gamma: float = 0.45,
) -> CampaignPolicySpec:
    return CampaignPolicySpec.from_dict(
        {
            "campaign_id": campaign_id,
            "venue_id": "double11_main_hall",
            "version": version,
            "effective_from": start,
            "effective_to": end,
            "ad_ratio_cap": 0.30,
            "flash_ratio_target": 0.25,
            "brand_window_cap": brand_cap,
            "shop_window_cap": shop_cap,
            "min_ad_gap": 2,
            "urgency_gamma": urgency_gamma,
            "post_deadline_penalty": 0.15,
            "gateway_fee_rate": "0.006",
        }
    )


class TestBrandFreqCapper(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_capper_")
        self.db_path = Path(self._tmp.name) / "capper.sqlite3"
        self.store = PromoSQLiteStore(self.db_path)
        self.service = BrandFreqCapperService(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_trap25_overlapping_effective_window_rejected(self) -> None:
        """TRAP-25: Publishing a policy whose [from, to) overlaps an active policy raises PolicyOverlapError."""
        v1 = _policy("cmp_peak", 1, "2026-11-11T00:00:00+00:00", "2026-11-12T00:00:00+00:00")
        self.service.publish_policy(v1)

        conflict = _policy("cmp_conflict", 1, "2026-11-11T18:00:00+00:00", "2026-11-12T06:00:00+00:00")
        with self.assertRaises(PolicyOverlapError):
            self.service.publish_policy(conflict)

    def test_trap25_adjacent_half_open_windows_allowed(self) -> None:
        """TRAP-25: Back-to-back [00:00, 24:00) and [24:00, 48:00) rollover without conflict."""
        v1 = _policy("cmp_peak", 1, "2026-11-11T00:00:00+00:00", "2026-11-12T00:00:00+00:00")
        v2 = _policy("cmp_encore", 2, "2026-11-12T00:00:00+00:00", "2026-11-13T00:00:00+00:00", urgency_gamma=0.75)
        res1 = self.service.publish_policy(v1)
        res2 = self.service.publish_policy(v2)

        self.assertNotEqual(res1.policy.policy_hash, res2.policy.policy_hash)
        active_peak = self.service.get_active_policy("double11_main_hall", "2026-11-11T23:59:59+00:00")
        active_encore = self.service.get_active_policy("double11_main_hall", "2026-11-12T00:00:00+00:00")
        self.assertEqual(active_peak.campaign_id, "cmp_peak")
        self.assertEqual(active_encore.campaign_id, "cmp_encore")

    def test_supersede_same_campaign_replaces_old_version(self) -> None:
        v1 = _policy("cmp_peak", 1, "2026-11-11T00:00:00+00:00", "2026-11-12T00:00:00+00:00", brand_cap=3)
        v2 = _policy("cmp_peak", 2, "2026-11-11T00:00:00+00:00", "2026-11-12T00:00:00+00:00", brand_cap=1)
        self.service.publish_policy(v1)
        res = self.service.publish_policy(v2, supersede_same_campaign=True)
        self.assertEqual(res.superseded_versions, (1,))
        active = self.service.get_active_policy("double11_main_hall", "2026-11-11T12:00:00+00:00")
        self.assertEqual(active.version, 2)
        self.assertEqual(active.brand_window_cap, 1)

    def test_sqlite_wal_mode_enabled_and_brand_usage_persists(self) -> None:
        self.assertEqual(self.store.journal_mode(), "wal")
        pol = self.service.publish_policy(
            _policy("cmp_peak", 1, "2026-11-11T00:00:00+00:00", "2026-11-12T00:00:00+00:00", brand_cap=2)
        ).policy
        now = "2026-11-11T20:15:00+00:00"
        self.service.reserve_exposures(pol, now, {"BR-AURA": 1}, {"SH-AURA-01": 1})
        snap = self.service.reserve_exposures(pol, now, {"BR-AURA": 1}, {"SH-AURA-01": 1})
        self.assertEqual(snap.brand_counts["BR-AURA"], 2)

        decision = self.service.evaluate_brand_quota("BR-AURA", "SH-AURA-02", pol, snap)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "brand_cap_exhausted")

    def test_shop_cap_enforced_independently_of_brand_cap(self) -> None:
        pol = self.service.publish_policy(
            _policy("cmp_peak", 1, "2026-11-11T00:00:00+00:00", "2026-11-12T00:00:00+00:00", brand_cap=5, shop_cap=1)
        ).policy
        now = "2026-11-11T21:10:00+00:00"
        snap = self.service.reserve_exposures(pol, now, {"BR-AURA": 1}, {"SH-AURA-01": 1})
        decision = self.service.evaluate_brand_quota("BR-AURA", "SH-AURA-01", pol, snap)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "shop_cap_exhausted")

    def test_policy_history_lists_all_versions_newest_first(self) -> None:
        self.service.publish_policy(_policy("cmp_p1", 1, "2026-11-11T00:00:00+00:00", "2026-11-12T00:00:00+00:00"))
        self.service.publish_policy(_policy("cmp_p2", 2, "2026-11-12T00:00:00+00:00", "2026-11-13T00:00:00+00:00"))
        history = self.service.list_policy_history("double11_main_hall")
        self.assertEqual([h.version for h in history], [2, 1])


if __name__ == "__main__":
    unittest.main()
