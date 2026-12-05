"""Service facade for multitask organic GMV + ad eCPM ranking."""

from __future__ import annotations

from promo_slot_allocator.campaign_intent_scorer.contracts import IntentProfile
from promo_slot_allocator.multitask_bid_ranker.contracts import (
    CandidateListing,
    RankFusionSummary,
    RankWeights,
)
from promo_slot_allocator.multitask_bid_ranker.ips_fusion_engine import (
    derive_intent_rank_weights,
    fuse_multitask_scores,
)


class MultitaskBidRankerService:
    """Validates, deduplicates, and ranks mixed organic/ad/flash promo candidates."""

    def __init__(
        self,
        *,
        ips_propensity_floor: float = 0.08,
        ips_max_weight: float = 8.0,
    ) -> None:
        if not (0.0 < ips_propensity_floor <= 1.0):
            raise ValueError("ips_propensity_floor must be in (0, 1]")
        if ips_max_weight < 1.0:
            raise ValueError("ips_max_weight must be >= 1.0")
        self.ips_propensity_floor = float(ips_propensity_floor)
        self.ips_max_weight = float(ips_max_weight)

    def deduplicate_candidates(
        self,
        candidates: list[CandidateListing],
    ) -> tuple[list[CandidateListing], tuple[str, ...]]:
        """Keep the highest predicted-CTR listing per SKU deterministically."""
        by_sku: dict[str, CandidateListing] = {}
        duplicates: list[str] = []
        for item in candidates:
            item.validate()
            existing = by_sku.get(item.sku_id)
            if existing is None:
                by_sku[item.sku_id] = item
            else:
                duplicates.append(item.sku_id)
                if (item.predicted_ctr, item.ad_bid_cpm) > (existing.predicted_ctr, existing.ad_bid_cpm):
                    by_sku[item.sku_id] = item
        ordered = [by_sku[sku] for sku in sorted(by_sku.keys())]
        return ordered, tuple(sorted(set(duplicates)))

    def rank_candidates(
        self,
        candidates: list[CandidateListing],
        intent: IntentProfile,
        *,
        override_weights: RankWeights | None = None,
    ) -> RankFusionSummary:
        """Execute multitask organic/ad rank fusion with clipped IPS debiasing."""
        unique_items, dup_skus = self.deduplicate_candidates(candidates)
        weights = override_weights or derive_intent_rank_weights(
            intent,
            propensity_floor=self.ips_propensity_floor,
            max_weight=self.ips_max_weight,
        )
        ranked = fuse_multitask_scores(unique_items, weights, intent)
        clipped_count = sum(1 for item in ranked if item.propensity_clipped)
        mean_ips = (
            sum(item.ips_weight for item in ranked) / len(ranked)
            if ranked
            else 0.0
        )
        return RankFusionSummary(
            ranked_listings=tuple(ranked),
            clipped_propensity_count=clipped_count,
            mean_ips_weight=round(mean_ips, 6),
            weights_used=weights,
            deduplicated_skus=dup_skus,
        )
