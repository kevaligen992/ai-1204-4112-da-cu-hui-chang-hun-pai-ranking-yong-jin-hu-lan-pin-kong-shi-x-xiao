"""Service facade for gross-margin and commission guardrail evaluation."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from promo_slot_allocator.margin_floor_guard.commission_arbitrator import (
    evaluate_listing_guard,
)
from promo_slot_allocator.margin_floor_guard.contracts import (
    GuardAuditReport,
    GuardVerdict,
    MarginRule,
)
from promo_slot_allocator.multitask_bid_ranker.contracts import ScoredListing


class MarginFloorGuardService:
    """Evaluates ranked listings against hierarchical Decimal margin & commission rules."""

    def __init__(
        self,
        rules: list[MarginRule],
        *,
        gateway_fee_rate: Decimal = Decimal("0.006"),
    ) -> None:
        for rule in rules:
            rule.validate()
        self._rules: list[MarginRule] = list(rules)
        self.gateway_fee_rate = Decimal(str(gateway_fee_rate))

    @classmethod
    def from_config_dicts(
        cls,
        rule_dicts: list[dict[str, Any]],
        *,
        gateway_fee_rate: str = "0.006",
    ) -> "MarginFloorGuardService":
        parsed = [MarginRule.from_dict(item) for item in rule_dicts]
        return cls(parsed, gateway_fee_rate=Decimal(gateway_fee_rate))

    @property
    def rules(self) -> tuple[MarginRule, ...]:
        return tuple(self._rules)

    def register_rule(self, rule: MarginRule) -> None:
        """Add or replace a margin guardrail rule by rule_id."""
        rule.validate()
        self._rules = [r for r in self._rules if r.rule_id != rule.rule_id]
        self._rules.append(rule)

    def evaluate_single(
        self,
        listing: ScoredListing,
        *,
        gateway_fee_rate: Decimal | None = None,
    ) -> GuardVerdict:
        """Evaluate a single scored listing."""
        fee_rate = self.gateway_fee_rate if gateway_fee_rate is None else gateway_fee_rate
        return evaluate_listing_guard(listing, self._rules, gateway_fee_rate=fee_rate)

    def evaluate_batch(
        self,
        listings: list[ScoredListing] | tuple[ScoredListing, ...],
        *,
        gateway_fee_rate: Decimal | None = None,
    ) -> GuardAuditReport:
        """Evaluate all ranked candidates and partition into approved, demoted, blocked."""
        fee_rate = self.gateway_fee_rate if gateway_fee_rate is None else gateway_fee_rate
        verdicts: list[GuardVerdict] = []
        approved: list[GuardVerdict] = []
        demoted: list[GuardVerdict] = []
        blocked: list[GuardVerdict] = []

        for item in listings:
            outcome = evaluate_listing_guard(item, self._rules, gateway_fee_rate=fee_rate)
            verdicts.append(outcome)
            if outcome.verdict == "APPROVED":
                approved.append(outcome)
            elif outcome.verdict == "DEMOTED":
                demoted.append(outcome)
            else:
                blocked.append(outcome)

        approved.sort(key=lambda v: (-v.adjusted_score, v.listing.candidate.sku_id))
        demoted.sort(key=lambda v: (-v.adjusted_score, v.listing.candidate.sku_id))
        blocked.sort(key=lambda v: v.listing.candidate.sku_id)

        return GuardAuditReport(
            verdicts=tuple(verdicts),
            approved_listings=tuple(approved),
            demoted_listings=tuple(demoted),
            blocked_listings=tuple(blocked),
            total_evaluated=len(verdicts),
        )
