"""Service facade for countdown urgency adjustment and expired suppression."""

from __future__ import annotations

from promo_slot_allocator.brand_freq_capper.contracts import CampaignPolicySpec
from promo_slot_allocator.brand_freq_capper.service import BrandFreqCapperService
from promo_slot_allocator.countdown_urgency_decay.contracts import (
    CurveCacheStats,
    UrgencyAdjustedListing,
    UrgencyBatchReport,
)
from promo_slot_allocator.countdown_urgency_decay.urgency_curve_cache import (
    PolicyHashCurveCache,
    build_countdown_window,
    compute_scarcity_bonus,
)
from promo_slot_allocator.margin_floor_guard.contracts import GuardVerdict


class CountdownUrgencyService:
    """Applies campaign countdown urgency curves and suppresses expired flash deals."""

    def __init__(
        self,
        capper_service: BrandFreqCapperService | None = None,
        *,
        max_cache_entries: int = 512,
    ) -> None:
        self.capper_service = capper_service
        self._cache = PolicyHashCurveCache(max_entries=max_cache_entries)

    def cache_stats(self, venue_id: str) -> CurveCacheStats:
        """Expose current policy-hash cache hit/miss/invalidation metrics."""
        return self._cache.snapshot_stats(venue_id)

    def adjust_listings(
        self,
        verdicts: list[GuardVerdict] | tuple[GuardVerdict, ...],
        *,
        venue_id: str,
        now_iso: str,
        policy: CampaignPolicySpec | None = None,
    ) -> UrgencyBatchReport:
        """Re-weight non-blocked listings using the active policy's urgency curve."""
        active_policy = policy
        if active_policy is None:
            if self.capper_service is None:
                raise ValueError("Either policy or capper_service must be provided")
            active_policy = self.capper_service.get_active_policy(venue_id, now_iso)

        self._cache.sync_policy_epoch(active_policy.venue_id, active_policy.policy_hash)

        eligible: list[UrgencyAdjustedListing] = []
        suppressed: list[UrgencyAdjustedListing] = []

        for verdict in verdicts:
            if verdict.verdict == "BLOCKED":
                continue
            cand = verdict.listing.candidate
            window = build_countdown_window(
                sku_id=cand.sku_id,
                channel=cand.channel,
                now_iso=now_iso,
                countdown_end_iso=cand.countdown_end_iso,
                stock_remaining=cand.stock_remaining,
                stock_initial=cand.stock_initial,
            )
            curve_pt = self._cache.get_or_compute(active_policy, window.remaining_seconds)
            scarcity = compute_scarcity_bonus(
                cand.stock_remaining,
                cand.stock_initial,
                is_expired=window.is_expired,
            )

            # Expired flash-deal items or zero-stock items are hard-suppressed from slots
            hard_suppressed = (
                cand.stock_remaining <= 0
                or (window.is_expired and cand.channel == "flash_deal")
            )

            channel_urgency = curve_pt.base_multiplier
            if not window.is_expired and cand.channel == "organic":
                # Organic listings receive gentler countdown uplift than flash deals
                channel_urgency = 1.0 + 0.35 * (curve_pt.base_multiplier - 1.0)
            elif not window.is_expired and cand.channel == "sponsored_ad":
                channel_urgency = 1.0 + 0.65 * (curve_pt.base_multiplier - 1.0)

            effective_mult = round(channel_urgency + scarcity, 6)
            final_utility = 0.0 if hard_suppressed else round(verdict.adjusted_score * effective_mult, 6)

            adjusted = UrgencyAdjustedListing(
                verdict=verdict,
                countdown=window,
                phase="out_of_stock" if cand.stock_remaining <= 0 else curve_pt.phase,
                urgency_multiplier=effective_mult,
                scarcity_bonus=scarcity,
                final_utility=final_utility,
                suppressed_expired=hard_suppressed,
                policy_hash=active_policy.policy_hash,
            )
            if hard_suppressed:
                suppressed.append(adjusted)
            else:
                eligible.append(adjusted)

        eligible.sort(key=lambda item: (-item.final_utility, item.verdict.listing.candidate.sku_id))
        suppressed.sort(key=lambda item: item.verdict.listing.candidate.sku_id)

        return UrgencyBatchReport(
            eligible_listings=tuple(eligible),
            suppressed_listings=tuple(suppressed),
            policy_hash=active_policy.policy_hash,
            policy_version=active_policy.version,
            cache_stats=self._cache.snapshot_stats(active_policy.venue_id),
        )
