"""Exact Decimal margin/commission accounting and rule priority arbitrator (TRAP-19)."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

from promo_slot_allocator.margin_floor_guard.contracts import (
    CommissionBreakdown,
    GuardVerdict,
    MarginRule,
)
from promo_slot_allocator.multitask_bid_ranker.contracts import CandidateListing, ScoredListing

MONEY_QUANT = Decimal("0.01")
RATE_QUANT = Decimal("0.0001")
ZERO = Decimal("0")
THOUSAND = Decimal("1000")

SCOPE_SPECIFICITY_RANK: dict[str, int] = {
    "global": 1,
    "category": 2,
    "tier": 3,
    "sku": 4,
}


def quantize_money(value: Decimal) -> Decimal:
    return value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def quantize_rate(value: Decimal) -> Decimal:
    return value.quantize(RATE_QUANT, rounding=ROUND_HALF_UP)


def rule_matches_candidate(rule: MarginRule, candidate: CandidateListing) -> bool:
    """Determine if a MarginRule applies to the candidate."""
    if rule.scope_type == "global":
        return rule.scope_value in {"*", "all"}
    if rule.scope_type == "category":
        return rule.scope_value == candidate.category
    if rule.scope_type == "tier":
        return rule.scope_value == candidate.tier
    if rule.scope_type == "sku":
        return rule.scope_value == candidate.sku_id
    return False


def arbitrate_winning_rule(
    rules: list[MarginRule],
    candidate: CandidateListing,
) -> tuple[MarginRule, tuple[str, ...]]:
    """Resolve conflicting rules via strict priority, specificity, and action severity (TRAP-19).

    Deterministic ordering guarantees that when multiple rules match a candidate
    (for instance global vs category vs loss_leader tier), the winner is selected by:
      1. Highest explicit `priority`
      2. Highest scope specificity (`sku` > `tier` > `category` > `global`)
      3. Stricter breach action (`BLOCKED` > `DEMOTED`)
      4. Higher `min_margin_rate`
      5. Lexicographical `rule_id` tie-breaker
    """
    matched = [rule for rule in rules if rule_matches_candidate(rule, candidate)]
    if not matched:
        fallback = MarginRule(
            rule_id="MR_FALLBACK_DEFAULT",
            scope_type="global",
            scope_value="*",
            priority=0,
            min_margin_rate=Decimal("0.0500"),
            min_commission_rate=Decimal("0.0200"),
            allow_ad_offset=False,
            max_subsidy_ratio=Decimal("0.3000"),
            action_on_breach="BLOCKED",
        )
        return fallback, (fallback.rule_id,)

    def sort_key(rule: MarginRule) -> tuple[int, int, int, Decimal, str]:
        severity = 1 if rule.action_on_breach == "BLOCKED" else 0
        spec = SCOPE_SPECIFICITY_RANK.get(rule.scope_type, 0)
        return (rule.priority, spec, severity, rule.min_margin_rate, rule.rule_id)

    matched_sorted = sorted(matched, key=sort_key, reverse=True)
    return matched_sorted[0], tuple(r.rule_id for r in matched_sorted)


def compute_commission_breakdown(
    candidate: CandidateListing,
    rule: MarginRule,
    *,
    gateway_fee_rate: Decimal = Decimal("0.006"),
) -> CommissionBreakdown:
    """Compute exact Decimal gross margin and commission breakdown (TRAP-19).

    Using Decimal avoids binary float drift (e.g. 0.1 + 0.2 != 0.3) right on
    category floor boundaries such as exact 0.0550 or 0.0800 thresholds.
    """
    net_price = quantize_money(candidate.list_price - candidate.platform_subsidy)
    if net_price <= ZERO:
        return CommissionBreakdown(
            net_selling_price=net_price,
            landed_cost=quantize_money(candidate.landed_cost),
            platform_commission=ZERO.quantize(MONEY_QUANT),
            gateway_fee=ZERO.quantize(MONEY_QUANT),
            ad_offset_credit=ZERO.quantize(MONEY_QUANT),
            net_contribution=quantize_money(-candidate.landed_cost),
            net_margin_rate=Decimal("-1.0000"),
            subsidy_ratio=Decimal("1.0000"),
        )

    commission = quantize_money(net_price * candidate.commission_rate)
    gateway_fee = quantize_money(net_price * gateway_fee_rate)

    ad_offset = ZERO
    if rule.allow_ad_offset and candidate.channel == "sponsored_ad" and candidate.ad_bid_cpm > ZERO:
        # Expected ad fee amortized per converted order, capped at 3% of net price
        ctr_dec = Decimal(str(round(candidate.predicted_ctr, 6)))
        cvr_dec = max(Decimal("0.01"), Decimal(str(round(candidate.predicted_cvr, 6))))
        raw_credit = (candidate.ad_bid_cpm / THOUSAND) * ctr_dec / cvr_dec
        credit_cap = net_price * Decimal("0.03")
        ad_offset = quantize_money(min(raw_credit, credit_cap))

    net_contribution = quantize_money(
        net_price - candidate.landed_cost - gateway_fee + ad_offset
    )
    net_margin_rate = quantize_rate(net_contribution / net_price)
    subsidy_ratio = quantize_rate(candidate.platform_subsidy / candidate.list_price)

    return CommissionBreakdown(
        net_selling_price=net_price,
        landed_cost=quantize_money(candidate.landed_cost),
        platform_commission=commission,
        gateway_fee=gateway_fee,
        ad_offset_credit=ad_offset,
        net_contribution=net_contribution,
        net_margin_rate=net_margin_rate,
        subsidy_ratio=subsidy_ratio,
    )


def evaluate_listing_guard(
    listing: ScoredListing,
    rules: list[MarginRule],
    *,
    gateway_fee_rate: Decimal = Decimal("0.006"),
) -> GuardVerdict:
    """Evaluate a ranked candidate against arbitrated margin and commission floors."""
    candidate = listing.candidate
    winning_rule, matched_ids = arbitrate_winning_rule(rules, candidate)
    breakdown = compute_commission_breakdown(
        candidate,
        winning_rule,
        gateway_fee_rate=gateway_fee_rate,
    )

    breaches: list[str] = []
    if breakdown.net_contribution < ZERO:
        breaches.append(f"negative_margin({breakdown.net_margin_rate})")
    if breakdown.net_margin_rate < winning_rule.min_margin_rate:
        breaches.append(
            f"margin_below_floor({breakdown.net_margin_rate}<{winning_rule.min_margin_rate})"
        )
    if candidate.commission_rate < winning_rule.min_commission_rate:
        breaches.append(
            f"commission_below_floor({candidate.commission_rate}<{winning_rule.min_commission_rate})"
        )
    if breakdown.subsidy_ratio > winning_rule.max_subsidy_ratio:
        breaches.append(
            f"subsidy_above_cap({breakdown.subsidy_ratio}>{winning_rule.max_subsidy_ratio})"
        )

    if not breaches:
        return GuardVerdict(
            listing=listing,
            verdict="APPROVED",
            applied_rule_id=winning_rule.rule_id,
            matched_rule_ids=matched_ids,
            adjusted_score=listing.fused_score,
            breakdown=breakdown,
            reason="PASSED_ALL_GUARDRAILS",
        )

    # Hard block negative net contribution regardless of demote-level rules
    if breakdown.net_contribution < ZERO or winning_rule.action_on_breach == "BLOCKED":
        return GuardVerdict(
            listing=listing,
            verdict="BLOCKED",
            applied_rule_id=winning_rule.rule_id,
            matched_rule_ids=matched_ids,
            adjusted_score=0.0,
            breakdown=breakdown,
            reason="; ".join(breaches),
        )

    demoted_score = round(listing.fused_score * 0.62, 6)
    return GuardVerdict(
        listing=listing,
        verdict="DEMOTED",
        applied_rule_id=winning_rule.rule_id,
        matched_rule_ids=matched_ids,
        adjusted_score=demoted_score,
        breakdown=breakdown,
        reason="; ".join(breaches),
    )
