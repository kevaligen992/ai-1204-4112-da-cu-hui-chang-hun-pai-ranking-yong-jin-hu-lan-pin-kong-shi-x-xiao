"""Service facade for campaign intent scoring."""

from __future__ import annotations

from promo_slot_allocator.campaign_intent_scorer.contracts import (
    INTENT_CHANNELS,
    IntentBatchOutput,
    IntentProfile,
    PromoIntentFeature,
)
from promo_slot_allocator.campaign_intent_scorer.intent_softmax import (
    adaptive_temperature,
    compute_shannon_entropy,
    derive_ad_tolerance,
    project_behavior_logits,
    select_dominant_intent,
    stabilized_softmax,
)


class CampaignIntentService:
    """Scores session-level traffic into calibrated promo channel weights."""

    def __init__(self, base_temperature: float = 1.15) -> None:
        if base_temperature <= 0.0:
            raise ValueError("base_temperature must be strictly positive")
        self.base_temperature = float(base_temperature)

    def score_intent(self, feature: PromoIntentFeature) -> IntentProfile:
        """Compute stabilized intent profile for a single user session."""
        feature.validate()
        fused_logits = project_behavior_logits(feature)
        eff_temp = adaptive_temperature(feature, self.base_temperature)
        weights, lse = stabilized_softmax(fused_logits, temperature=eff_temp)

        dominant = select_dominant_intent(weights)
        entropy = compute_shannon_entropy(weights)
        flash_affinity = min(
            1.0,
            max(0.0, weights["flash_burst"] + 0.35 * weights["coupon_hunter"]),
        )
        ad_tolerance = derive_ad_tolerance(weights, feature.cart_value_cny)

        max_raw_logit = max(feature.channel_logits.as_dict().values())
        min_raw_logit = min(feature.channel_logits.as_dict().values())
        extreme_span = (max_raw_logit - min_raw_logit) > 100.0

        diagnostics = {
            "fused_logits": {k: round(fused_logits[k], 4) for k in INTENT_CHANNELS},
            "logit_span": round(max_raw_logit - min_raw_logit, 4),
            "extreme_logit_stabilized": extreme_span,
            "probability_sum": round(sum(weights.values()), 8),
        }
        return IntentProfile(
            user_id=feature.user_id,
            campaign_stage=feature.campaign_stage,
            channel_weights=weights,
            dominant_intent=dominant,
            flash_affinity=flash_affinity,
            ad_tolerance=ad_tolerance,
            entropy=entropy,
            log_sum_exp=lse,
            effective_temperature=eff_temp,
            diagnostics=diagnostics,
        )

    def score_batch(self, features: list[PromoIntentFeature]) -> IntentBatchOutput:
        """Score a batch of user sessions and summarize stage mix and entropy."""
        profiles = tuple(self.score_intent(item) for item in features)
        stage_counts: dict[str, int] = {}
        for prof in profiles:
            stage_counts[prof.campaign_stage] = stage_counts.get(prof.campaign_stage, 0) + 1

        if not profiles:
            return IntentBatchOutput(
                profiles=(),
                mean_flash_affinity=0.0,
                mean_entropy=0.0,
                stage_distribution={},
            )

        mean_flash = sum(p.flash_affinity for p in profiles) / len(profiles)
        mean_entropy = sum(p.entropy for p in profiles) / len(profiles)
        return IntentBatchOutput(
            profiles=profiles,
            mean_flash_affinity=round(mean_flash, 6),
            mean_entropy=round(mean_entropy, 6),
            stage_distribution=stage_counts,
        )
