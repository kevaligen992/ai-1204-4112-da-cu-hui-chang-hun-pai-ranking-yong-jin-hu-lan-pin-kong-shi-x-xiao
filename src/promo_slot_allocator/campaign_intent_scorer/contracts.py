"""Data contracts for campaign user intent scoring."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

from promo_slot_allocator.core.promo_store import InvalidCandidateError

INTENT_CHANNELS: tuple[str, ...] = (
    "flash_burst",
    "coupon_hunter",
    "brand_loyal",
    "organic_browse",
)

VALID_CAMPAIGN_STAGES: tuple[str, ...] = ("preheat", "peak", "encore")


@dataclass(frozen=True)
class ChannelLogits:
    """Raw unnormalized user preference logits across promo intent channels."""

    flash_burst: float
    coupon_hunter: float
    brand_loyal: float
    organic_browse: float

    def as_dict(self) -> dict[str, float]:
        return {
            "flash_burst": self.flash_burst,
            "coupon_hunter": self.coupon_hunter,
            "brand_loyal": self.brand_loyal,
            "organic_browse": self.organic_browse,
        }

    def validate(self) -> None:
        for name, value in self.as_dict().items():
            if not isinstance(value, (int, float)) or math.isnan(value) or math.isinf(value):
                raise InvalidCandidateError(f"Non-finite logit for intent channel {name}: {value}")

    @classmethod
    def from_mapping(cls, payload: dict[str, Any]) -> "ChannelLogits":
        logits = cls(
            flash_burst=float(payload.get("flash_burst", 0.0)),
            coupon_hunter=float(payload.get("coupon_hunter", 0.0)),
            brand_loyal=float(payload.get("brand_loyal", 0.0)),
            organic_browse=float(payload.get("organic_browse", 0.0)),
        )
        logits.validate()
        return logits


@dataclass(frozen=True)
class PromoIntentFeature:
    """Session-level user signals entering the campaign intent scorer."""

    user_id: str
    flash_clicks_1h: int
    coupon_claims_24h: int
    brand_repeat_orders: int
    organic_browse_depth: int
    cart_value_cny: float
    channel_logits: ChannelLogits
    campaign_stage: str = "peak"

    def validate(self) -> None:
        if not self.user_id.strip():
            raise InvalidCandidateError("user_id must be non-empty")
        if self.campaign_stage not in VALID_CAMPAIGN_STAGES:
            raise InvalidCandidateError(f"Unsupported campaign_stage: {self.campaign_stage}")
        for field_name, value in (
            ("flash_clicks_1h", self.flash_clicks_1h),
            ("coupon_claims_24h", self.coupon_claims_24h),
            ("brand_repeat_orders", self.brand_repeat_orders),
            ("organic_browse_depth", self.organic_browse_depth),
        ):
            if value < 0:
                raise InvalidCandidateError(f"{field_name} cannot be negative: {value}")
        if self.cart_value_cny < 0.0 or math.isnan(self.cart_value_cny) or math.isinf(self.cart_value_cny):
            raise InvalidCandidateError(f"Invalid cart_value_cny: {self.cart_value_cny}")
        self.channel_logits.validate()

    @classmethod
    def from_dict(cls, payload: dict[str, Any], *, campaign_stage: str = "peak") -> "PromoIntentFeature":
        raw_logits = payload.get("channel_logits") or {}
        feature = cls(
            user_id=str(payload.get("user_id", "")),
            flash_clicks_1h=int(payload.get("flash_clicks_1h", 0)),
            coupon_claims_24h=int(payload.get("coupon_claims_24h", 0)),
            brand_repeat_orders=int(payload.get("brand_repeat_orders", 0)),
            organic_browse_depth=int(payload.get("organic_browse_depth", 0)),
            cart_value_cny=float(payload.get("cart_value_cny", 0.0)),
            channel_logits=ChannelLogits.from_mapping(raw_logits),
            campaign_stage=str(payload.get("campaign_stage", campaign_stage)),
        )
        feature.validate()
        return feature


@dataclass(frozen=True)
class IntentProfile:
    """Calibrated probability distribution over shopping intents for ranking."""

    user_id: str
    campaign_stage: str
    channel_weights: dict[str, float]
    dominant_intent: str
    flash_affinity: float
    ad_tolerance: float
    entropy: float
    log_sum_exp: float
    effective_temperature: float
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "campaign_stage": self.campaign_stage,
            "channel_weights": {k: round(v, 6) for k, v in self.channel_weights.items()},
            "dominant_intent": self.dominant_intent,
            "flash_affinity": round(self.flash_affinity, 6),
            "ad_tolerance": round(self.ad_tolerance, 6),
            "entropy": round(self.entropy, 6),
            "log_sum_exp": round(self.log_sum_exp, 6),
            "effective_temperature": round(self.effective_temperature, 4),
            "diagnostics": dict(self.diagnostics),
        }


@dataclass(frozen=True)
class IntentBatchOutput:
    """Aggregated scoring results for a batch of session intent features."""

    profiles: tuple[IntentProfile, ...]
    mean_flash_affinity: float
    mean_entropy: float
    stage_distribution: dict[str, int]
