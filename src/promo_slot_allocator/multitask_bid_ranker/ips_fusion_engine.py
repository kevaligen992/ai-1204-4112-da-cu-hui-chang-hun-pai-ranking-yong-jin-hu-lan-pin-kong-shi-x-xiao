"""Heterogeneous organic GMV + ad eCPM rank fusion with clipped-IPS debiasing (TRAP-50)."""

from __future__ import annotations

import math

from promo_slot_allocator.campaign_intent_scorer.contracts import IntentProfile
from promo_slot_allocator.multitask_bid_ranker.contracts import (
    CandidateListing,
    RankWeights,
    ScoredListing,
)

POSITION_DECAY_GAMMA = 0.62


def examine_position_propensity(historical_position: int, logged_propensity: float) -> float:
    """Blend logged logging-policy propensity with position examination curve."""
    pos_curve = 1.0 / ((1.0 + max(0, historical_position - 1)) ** POSITION_DECAY_GAMMA)
    return min(1.0, max(1e-6, 0.55 * logged_propensity + 0.45 * pos_curve))


def compute_clipped_ips_weight(
    historical_position: int,
    logged_propensity: float,
    *,
    propensity_floor: float = 0.08,
    max_weight: float = 8.0,
) -> tuple[float, float, bool]:
    """Compute variance-bounded Inverse Propensity Score weight (TRAP-50).

    Deep historical slots often carry tiny propensities (e.g. 0.001..0.005).
    Naive 1/p IPS explodes by 200x-1000x and hijacks top slots with noisy items.
    We clip propensity at `propensity_floor` and cap the inverse weight at `max_weight`.
    """
    raw_propensity = min(logged_propensity, examine_position_propensity(historical_position, logged_propensity))
    clipped = raw_propensity < propensity_floor
    eff_propensity = max(raw_propensity, propensity_floor)
    raw_weight = 1.0 / eff_propensity
    if raw_weight > max_weight:
        return max_weight, eff_propensity, True
    return raw_weight, eff_propensity, clipped


def derive_intent_rank_weights(
    intent: IntentProfile,
    *,
    propensity_floor: float = 0.08,
    max_weight: float = 8.0,
) -> RankWeights:
    """Map calibrated user intent profile onto Pareto fusion weights."""
    flash_w = intent.channel_weights.get("flash_burst", 0.25)
    coupon_w = intent.channel_weights.get("coupon_hunter", 0.25)
    brand_w = intent.channel_weights.get("brand_loyal", 0.25)
    organic_w = intent.channel_weights.get("organic_browse", 0.25)

    gmv_w = 0.48 + 0.22 * brand_w + 0.14 * organic_w
    ecpm_w = 0.18 + 0.28 * intent.ad_tolerance
    engage_w = 0.24 + 0.35 * flash_w + 0.15 * coupon_w

    norm = gmv_w + ecpm_w + engage_w
    return RankWeights(
        gmv_weight=gmv_w / norm,
        ecpm_weight=ecpm_w / norm,
        engagement_weight=engage_w / norm,
        ips_propensity_floor=propensity_floor,
        ips_max_weight=max_weight,
    )


def _robust_scale(values: list[float]) -> list[float]:
    """Normalize heterogeneous revenue/bid scales into [0, 1] via log1p min-max."""
    if not values:
        return []
    logged = [math.log1p(max(0.0, v)) for v in values]
    low = min(logged)
    high = max(logged)
    span = high - low
    if span <= 1e-12:
        return [0.5 if v > 0.0 else 0.0 for v in values]
    return [(x - low) / span for x in logged]


def _self_normalize_ips(raw_weights: list[float]) -> list[float]:
    """Apply SNIPS (self-normalized IPS) scaling so average multiplier equals 1.0."""
    if not raw_weights:
        return []
    mean_w = math.fsum(raw_weights) / len(raw_weights)
    if mean_w <= 1e-12:
        return [1.0 for _ in raw_weights]
    return [w / mean_w for w in raw_weights]


def fuse_multitask_scores(
    candidates: list[CandidateListing],
    weights: RankWeights,
    intent: IntentProfile,
) -> list[ScoredListing]:
    """Compute IPS-debiased GMV + eCPM + engagement scores and sort deterministically."""
    if not candidates:
        return []

    raw_ips: list[float] = []
    eff_props: list[float] = []
    clip_flags: list[bool] = []

    for item in candidates:
        w, eff_p, is_clipped = compute_clipped_ips_weight(
            item.historical_position,
            item.logged_propensity,
            propensity_floor=weights.ips_propensity_floor,
            max_weight=weights.ips_max_weight,
        )
        raw_ips.append(w)
        eff_props.append(eff_p)
        clip_flags.append(is_clipped)

    snips_factors = _self_normalize_ips(raw_ips)

    debiased_ctrs: list[float] = []
    exp_gmvs: list[float] = []
    exp_ecpms: list[float] = []

    for item, snips in zip(candidates, snips_factors):
        # Dampened SNIPS correction prevents over-boosting weak CTR estimates
        ctr_multiplier = 0.65 + 0.35 * snips
        adj_ctr = min(0.99, max(1e-5, item.predicted_ctr * ctr_multiplier))
        net_price = float(max(item.list_price - item.platform_subsidy, item.list_price * 0))
        gmv = adj_ctr * item.predicted_cvr * net_price
        ecpm = adj_ctr * float(item.ad_bid_cpm) / 1000.0
        if item.channel == "sponsored_ad":
            ecpm *= 1.0 + 0.15 * intent.ad_tolerance
        debiased_ctrs.append(adj_ctr)
        exp_gmvs.append(gmv)
        exp_ecpms.append(ecpm)

    norm_gmvs = _robust_scale(exp_gmvs)
    norm_ecpms = _robust_scale(exp_ecpms)
    norm_ctrs = _robust_scale(debiased_ctrs)

    scored: list[ScoredListing] = []
    for idx, item in enumerate(candidates):
        channel_bonus = 0.0
        if item.channel == "flash_deal":
            channel_bonus = 0.12 * intent.flash_affinity
        elif item.channel == "sponsored_ad":
            channel_bonus = 0.06 * intent.ad_tolerance
        else:
            channel_bonus = 0.05 * intent.channel_weights.get("organic_browse", 0.25)

        fused = (
            weights.gmv_weight * norm_gmvs[idx]
            + weights.ecpm_weight * norm_ecpms[idx]
            + weights.engagement_weight * norm_ctrs[idx]
            + channel_bonus
        )
        scored.append(
            ScoredListing(
                candidate=item,
                ips_weight=round(raw_ips[idx], 6),
                effective_propensity=round(eff_props[idx], 6),
                propensity_clipped=clip_flags[idx],
                debiased_ctr=round(debiased_ctrs[idx], 6),
                expected_gmv=round(exp_gmvs[idx], 4),
                expected_ecpm=round(exp_ecpms[idx], 6),
                normalized_gmv=round(norm_gmvs[idx], 6),
                normalized_ecpm=round(norm_ecpms[idx], 6),
                fused_score=round(fused, 6),
                initial_rank=0,
            )
        )

    scored.sort(key=lambda s: (-s.fused_score, -s.expected_gmv, s.candidate.sku_id))
    return [
        ScoredListing(
            candidate=s.candidate,
            ips_weight=s.ips_weight,
            effective_propensity=s.effective_propensity,
            propensity_clipped=s.propensity_clipped,
            debiased_ctr=s.debiased_ctr,
            expected_gmv=s.expected_gmv,
            expected_ecpm=s.expected_ecpm,
            normalized_gmv=s.normalized_gmv,
            normalized_ecpm=s.normalized_ecpm,
            fused_score=s.fused_score,
            initial_rank=rank_idx,
        )
        for rank_idx, s in enumerate(scored, start=1)
    ]
