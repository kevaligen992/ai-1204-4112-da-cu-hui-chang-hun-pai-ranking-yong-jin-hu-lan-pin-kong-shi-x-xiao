"""Log-sum-exp numerically stabilized softmax intent projection engine (TRAP-31)."""

from __future__ import annotations

import math

from promo_slot_allocator.campaign_intent_scorer.contracts import (
    INTENT_CHANNELS,
    PromoIntentFeature,
)

STAGE_PRIOR_DELTAS: dict[str, dict[str, float]] = {
    "preheat": {
        "flash_burst": 0.15,
        "coupon_hunter": 0.45,
        "brand_loyal": 0.25,
        "organic_browse": 0.10,
    },
    "peak": {
        "flash_burst": 0.60,
        "coupon_hunter": 0.25,
        "brand_loyal": 0.15,
        "organic_browse": -0.10,
    },
    "encore": {
        "flash_burst": 0.20,
        "coupon_hunter": 0.35,
        "brand_loyal": 0.30,
        "organic_browse": 0.25,
    },
}

MIN_TEMPERATURE = 0.05
MAX_LOG_DELTA = 700.0


def stable_log_sum_exp(values: list[float]) -> float:
    """Compute log(sum(exp(x_i))) without overflow or underflow (TRAP-31)."""
    if not values:
        raise ValueError("Cannot compute log_sum_exp of empty vector")
    peak = max(values)
    shifted_sum = 0.0
    for val in values:
        delta = val - peak
        if delta < -MAX_LOG_DELTA:
            continue
        shifted_sum += math.exp(delta)
    if shifted_sum <= 0.0:
        return peak
    return peak + math.log(shifted_sum)


def stabilized_softmax(
    logits: dict[str, float],
    *,
    temperature: float = 1.0,
) -> tuple[dict[str, float], float]:
    """Compute temperature-scaled softmax via max-shift log-sum-exp (TRAP-31).

    Extreme positive or negative logits (e.g. +480, -460, or +1200) are shifted
    by the maximum scaled logit before exponentiation so math.exp never raises
    OverflowError and probabilities strictly sum to 1.0 with no NaN values.
    """
    eff_temp = max(float(temperature), MIN_TEMPERATURE)
    ordered_keys = list(logits.keys())
    scaled = [float(logits[key]) / eff_temp for key in ordered_keys]
    lse = stable_log_sum_exp(scaled)

    raw_probs: list[float] = []
    for val in scaled:
        log_prob = val - lse
        if log_prob < -MAX_LOG_DELTA:
            raw_probs.append(0.0)
        else:
            raw_probs.append(math.exp(log_prob))

    total = math.fsum(raw_probs)
    if total <= 0.0 or math.isnan(total) or math.isinf(total):
        uniform = 1.0 / len(ordered_keys)
        return ({key: uniform for key in ordered_keys}, lse)

    normalized = {key: prob / total for key, prob in zip(ordered_keys, raw_probs)}
    return normalized, lse


def project_behavior_logits(feature: PromoIntentFeature) -> dict[str, float]:
    """Combine raw model logits with bounded behavioral counters and stage priors."""
    base = feature.channel_logits.as_dict()
    stage_prior = STAGE_PRIOR_DELTAS.get(feature.campaign_stage, STAGE_PRIOR_DELTAS["peak"])

    flash_signal = 0.32 * math.log1p(feature.flash_clicks_1h)
    coupon_signal = 0.28 * math.log1p(feature.coupon_claims_24h)
    brand_signal = 0.35 * math.log1p(feature.brand_repeat_orders) + 0.08 * math.log1p(
        feature.cart_value_cny / 100.0
    )
    organic_signal = 0.24 * math.log1p(feature.organic_browse_depth)

    behavioral = {
        "flash_burst": flash_signal,
        "coupon_hunter": coupon_signal,
        "brand_loyal": brand_signal,
        "organic_browse": organic_signal,
    }
    fused: dict[str, float] = {}
    for ch in INTENT_CHANNELS:
        fused[ch] = base[ch] + behavioral[ch] + stage_prior[ch]
    return fused


def compute_shannon_entropy(weights: dict[str, float]) -> float:
    """Compute Shannon entropy (in nats) of an intent probability distribution."""
    entropy = 0.0
    for prob in weights.values():
        if prob > 1e-15:
            entropy -= prob * math.log(prob)
    return max(0.0, entropy)


def derive_ad_tolerance(weights: dict[str, float], cart_value_cny: float) -> float:
    """Estimate user tolerance for sponsored ad insertions in [0.15, 0.95]."""
    organic_share = weights.get("organic_browse", 0.0)
    brand_share = weights.get("brand_loyal", 0.0)
    flash_share = weights.get("flash_burst", 0.0)
    cart_factor = min(0.12, 0.03 * math.log1p(cart_value_cny / 200.0))
    raw = 0.42 + 0.34 * organic_share + 0.18 * brand_share - 0.22 * flash_share + cart_factor
    return min(0.95, max(0.15, raw))


def select_dominant_intent(weights: dict[str, float]) -> str:
    """Pick highest-probability intent channel with deterministic tie-breaking."""
    best_channel = INTENT_CHANNELS[0]
    best_prob = -1.0
    for channel in INTENT_CHANNELS:
        prob = weights.get(channel, 0.0)
        if prob > best_prob + 1e-12:
            best_prob = prob
            best_channel = channel
    return best_channel


def adaptive_temperature(feature: PromoIntentFeature, base_temperature: float) -> float:
    """Slightly cool temperature during intense flash bursts, warm on broad browsing."""
    temp = max(base_temperature, MIN_TEMPERATURE)
    if feature.flash_clicks_1h >= 10 and feature.organic_browse_depth <= 4:
        temp *= 0.85
    elif feature.organic_browse_depth >= 15 and feature.flash_clicks_1h <= 2:
        temp *= 1.15
    return max(temp, MIN_TEMPERATURE)
