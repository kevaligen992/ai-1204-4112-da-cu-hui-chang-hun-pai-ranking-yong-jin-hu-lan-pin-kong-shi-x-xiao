"""Data contracts for gross-margin and commission guardrail arbitration."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from promo_slot_allocator.core.promo_store import MarginViolationError
from promo_slot_allocator.multitask_bid_ranker.contracts import ScoredListing

VALID_SCOPE_TYPES: tuple[str, ...] = ("global", "category", "tier", "sku")
VALID_GUARD_VERDICTS: tuple[str, ...] = ("APPROVED", "DEMOTED", "BLOCKED")


def _dec(raw: Any, name: str) -> Decimal:
    try:
        val = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise MarginViolationError(f"Malformed decimal for {name}: {raw}") from exc
    if not val.is_finite():
        raise MarginViolationError(f"Non-finite decimal for {name}: {raw}")
    return val


@dataclass(frozen=True)
class MarginRule:
    """Margin and commission floor rule with explicit scope specificity and priority."""

    rule_id: str
    scope_type: str
    scope_value: str
    priority: int
    min_margin_rate: Decimal
    min_commission_rate: Decimal
    allow_ad_offset: bool
    max_subsidy_ratio: Decimal
    action_on_breach: str = "BLOCKED"

    def validate(self) -> None:
        if not self.rule_id.strip():
            raise MarginViolationError("rule_id cannot be empty")
        if self.scope_type not in VALID_SCOPE_TYPES:
            raise MarginViolationError(f"Unsupported scope_type: {self.scope_type}")
        if self.action_on_breach not in ("DEMOTED", "BLOCKED"):
            raise MarginViolationError(f"Invalid action_on_breach: {self.action_on_breach}")
        if self.min_commission_rate < Decimal("0") or self.max_subsidy_ratio < Decimal("0"):
            raise MarginViolationError(f"Negative threshold in rule {self.rule_id}")

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MarginRule":
        rule = cls(
            rule_id=str(payload["rule_id"]),
            scope_type=str(payload["scope_type"]),
            scope_value=str(payload["scope_value"]),
            priority=int(payload["priority"]),
            min_margin_rate=_dec(payload["min_margin_rate"], "min_margin_rate"),
            min_commission_rate=_dec(payload["min_commission_rate"], "min_commission_rate"),
            allow_ad_offset=bool(payload.get("allow_ad_offset", False)),
            max_subsidy_ratio=_dec(payload.get("max_subsidy_ratio", "0.3000"), "max_subsidy_ratio"),
            action_on_breach=str(payload.get("action_on_breach", "BLOCKED")),
        )
        rule.validate()
        return rule


@dataclass(frozen=True)
class CommissionBreakdown:
    """Exact Decimal profit, commission, subsidy, and gateway-fee accounting."""

    net_selling_price: Decimal
    landed_cost: Decimal
    platform_commission: Decimal
    gateway_fee: Decimal
    ad_offset_credit: Decimal
    net_contribution: Decimal
    net_margin_rate: Decimal
    subsidy_ratio: Decimal

    def to_dict(self) -> dict[str, str]:
        return {
            "net_selling_price": str(self.net_selling_price),
            "landed_cost": str(self.landed_cost),
            "platform_commission": str(self.platform_commission),
            "gateway_fee": str(self.gateway_fee),
            "ad_offset_credit": str(self.ad_offset_credit),
            "net_contribution": str(self.net_contribution),
            "net_margin_rate": str(self.net_margin_rate),
            "subsidy_ratio": str(self.subsidy_ratio),
        }


@dataclass(frozen=True)
class GuardVerdict:
    """Guardrail outcome for a single ranked candidate."""

    listing: ScoredListing
    verdict: str
    applied_rule_id: str
    matched_rule_ids: tuple[str, ...]
    adjusted_score: float
    breakdown: CommissionBreakdown
    reason: str


@dataclass(frozen=True)
class GuardAuditReport:
    """Aggregated audit output for all candidates evaluated by margin guard."""

    verdicts: tuple[GuardVerdict, ...]
    approved_listings: tuple[GuardVerdict, ...]
    demoted_listings: tuple[GuardVerdict, ...]
    blocked_listings: tuple[GuardVerdict, ...]
    total_evaluated: int
