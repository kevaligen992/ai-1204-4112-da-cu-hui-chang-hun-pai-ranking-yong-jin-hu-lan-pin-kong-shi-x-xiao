"""Data contracts for constrained mixed-channel slot allocation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from promo_slot_allocator.core.promo_store import SlotBudgetError


@dataclass(frozen=True)
class SlotAllocationRequest:
    """Constraint specification for solving a venue slot slate."""

    request_id: str
    venue_id: str
    now_iso: str
    total_slots: int
    channel_ratios: dict[str, float] = field(
        default_factory=lambda: {
            "organic": 0.55,
            "sponsored_ad": 0.25,
            "flash_deal": 0.20,
        }
    )

    def validate(self) -> None:
        if not self.request_id.strip() or not self.venue_id.strip():
            raise SlotBudgetError("request_id and venue_id must be non-empty")
        if self.total_slots < 0 or self.total_slots > 200:
            raise SlotBudgetError(f"total_slots out of [0, 200]: {self.total_slots}")
        for channel, ratio in self.channel_ratios.items():
            if ratio < 0.0:
                raise SlotBudgetError(f"Negative channel ratio for {channel}: {ratio}")
        if self.total_slots > 0 and sum(self.channel_ratios.values()) <= 0.0:
            raise SlotBudgetError("Sum of channel_ratios must be positive when total_slots > 0")


@dataclass(frozen=True)
class AllocatedSlotItem:
    """Single item placed onto a concrete 1-indexed venue slot."""

    slot_index: int
    sku_id: str
    brand_id: str
    shop_id: str
    category: str
    channel: str
    final_utility: float
    net_margin_rate: str
    urgency_multiplier: float
    urgency_phase: str
    applied_rule_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_index": self.slot_index,
            "sku_id": self.sku_id,
            "brand_id": self.brand_id,
            "shop_id": self.shop_id,
            "category": self.category,
            "channel": self.channel,
            "final_utility": round(self.final_utility, 6),
            "net_margin_rate": self.net_margin_rate,
            "urgency_multiplier": round(self.urgency_multiplier, 6),
            "urgency_phase": self.urgency_phase,
            "applied_rule_id": self.applied_rule_id,
        }


@dataclass(frozen=True)
class SolverMetrics:
    """Safe allocation quality metrics (TRAP-43 compliant on empty slates)."""

    requested_slots: int
    allocated_slots: int
    fill_rate: float
    ad_share: float
    flash_share: float
    organic_share: float
    mean_utility: float | None
    mean_margin_rate: float | None
    ndcg_proxy: float
    unique_brands: int
    quota_conserved: bool
    degraded_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_slots": self.requested_slots,
            "allocated_slots": self.allocated_slots,
            "fill_rate": round(self.fill_rate, 6),
            "ad_share": round(self.ad_share, 6),
            "flash_share": round(self.flash_share, 6),
            "organic_share": round(self.organic_share, 6),
            "mean_utility": None if self.mean_utility is None else round(self.mean_utility, 6),
            "mean_margin_rate": None
            if self.mean_margin_rate is None
            else round(self.mean_margin_rate, 6),
            "ndcg_proxy": round(self.ndcg_proxy, 6),
            "unique_brands": self.unique_brands,
            "quota_conserved": self.quota_conserved,
            "degraded_reason": self.degraded_reason,
        }


@dataclass(frozen=True)
class QuotaAllocationPlan:
    """Complete solved venue slot slate, quotas, rejections, and safe metrics."""

    request_id: str
    venue_id: str
    campaign_id: str
    policy_version: int
    policy_hash: str
    channel_quotas: dict[str, int]
    slots: tuple[AllocatedSlotItem, ...]
    rejected_reasons: dict[str, str]
    brand_increments: dict[str, int]
    shop_increments: dict[str, int]
    metrics: SolverMetrics
