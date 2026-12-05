"""Data contracts for multitask organic/ad rank fusion and IPS debiasing."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import math
from typing import Any

from promo_slot_allocator.core.promo_store import InvalidCandidateError

VALID_CHANNELS: tuple[str, ...] = ("organic", "sponsored_ad", "flash_deal")


def _parse_decimal(raw: Any, field_name: str) -> Decimal:
    try:
        val = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise InvalidCandidateError(f"Invalid decimal for {field_name}: {raw}") from exc
    if not val.is_finite():
        raise InvalidCandidateError(f"Non-finite decimal for {field_name}: {raw}")
    return val


@dataclass(frozen=True)
class CandidateListing:
    """Unified organic, sponsored ad, or flash-deal promo candidate."""

    sku_id: str
    brand_id: str
    shop_id: str
    category: str
    channel: str
    tier: str
    list_price: Decimal
    platform_subsidy: Decimal
    landed_cost: Decimal
    commission_rate: Decimal
    ad_bid_cpm: Decimal
    predicted_ctr: float
    predicted_cvr: float
    historical_position: int
    logged_propensity: float
    stock_remaining: int
    stock_initial: int
    countdown_end_iso: str

    def validate(self) -> None:
        if not self.sku_id.strip() or not self.brand_id.strip() or not self.shop_id.strip():
            raise InvalidCandidateError("sku_id, brand_id, and shop_id must be non-empty")
        if self.channel not in VALID_CHANNELS:
            raise InvalidCandidateError(f"Unsupported channel {self.channel} for {self.sku_id}")
        if self.list_price <= Decimal("0"):
            raise InvalidCandidateError(f"list_price must be positive for {self.sku_id}")
        if self.platform_subsidy < Decimal("0") or self.landed_cost < Decimal("0"):
            raise InvalidCandidateError(f"Negative subsidy or cost for {self.sku_id}")
        if self.commission_rate < Decimal("0") or self.ad_bid_cpm < Decimal("0"):
            raise InvalidCandidateError(f"Negative commission or bid for {self.sku_id}")
        for name, prob in (("predicted_ctr", self.predicted_ctr), ("predicted_cvr", self.predicted_cvr)):
            if not (0.0 <= prob <= 1.0) or math.isnan(prob):
                raise InvalidCandidateError(f"{name} out of [0, 1] for {self.sku_id}: {prob}")
        if self.historical_position < 1:
            raise InvalidCandidateError(f"historical_position must be >= 1 for {self.sku_id}")
        if self.logged_propensity <= 0.0 or self.logged_propensity > 1.0 or math.isnan(self.logged_propensity):
            raise InvalidCandidateError(f"logged_propensity out of (0, 1] for {self.sku_id}")
        if self.stock_remaining < 0 or self.stock_initial < 1:
            raise InvalidCandidateError(f"Invalid stock counters for {self.sku_id}")

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CandidateListing":
        listing = cls(
            sku_id=str(payload["sku_id"]),
            brand_id=str(payload["brand_id"]),
            shop_id=str(payload["shop_id"]),
            category=str(payload["category"]),
            channel=str(payload["channel"]),
            tier=str(payload.get("tier", "standard")),
            list_price=_parse_decimal(payload["list_price"], "list_price"),
            platform_subsidy=_parse_decimal(payload.get("platform_subsidy", "0.00"), "platform_subsidy"),
            landed_cost=_parse_decimal(payload["landed_cost"], "landed_cost"),
            commission_rate=_parse_decimal(payload["commission_rate"], "commission_rate"),
            ad_bid_cpm=_parse_decimal(payload.get("ad_bid_cpm", "0.00"), "ad_bid_cpm"),
            predicted_ctr=float(payload["predicted_ctr"]),
            predicted_cvr=float(payload["predicted_cvr"]),
            historical_position=int(payload.get("historical_position", 1)),
            logged_propensity=float(payload.get("logged_propensity", 1.0)),
            stock_remaining=int(payload.get("stock_remaining", 1)),
            stock_initial=int(payload.get("stock_initial", 1)),
            countdown_end_iso=str(payload["countdown_end_iso"]),
        )
        listing.validate()
        return listing


@dataclass(frozen=True)
class RankWeights:
    """Scalarization weights fusing organic GMV, ad eCPM, and flash engagement."""

    gmv_weight: float
    ecpm_weight: float
    engagement_weight: float
    ips_propensity_floor: float = 0.08
    ips_max_weight: float = 8.0


@dataclass(frozen=True)
class ScoredListing:
    """Candidate augmented with IPS-debiased multitask fusion score."""

    candidate: CandidateListing
    ips_weight: float
    effective_propensity: float
    propensity_clipped: bool
    debiased_ctr: float
    expected_gmv: float
    expected_ecpm: float
    normalized_gmv: float
    normalized_ecpm: float
    fused_score: float
    initial_rank: int


@dataclass(frozen=True)
class RankFusionSummary:
    """Output bundle from multitask rank fusion."""

    ranked_listings: tuple[ScoredListing, ...]
    clipped_propensity_count: int
    mean_ips_weight: float
    weights_used: RankWeights
    deduplicated_skus: tuple[str, ...]
