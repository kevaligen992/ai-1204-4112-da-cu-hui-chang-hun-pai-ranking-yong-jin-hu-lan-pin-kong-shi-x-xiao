"""Hamilton largest-remainder slot conservation (TRAP-24) & zero-eligible safe metrics (TRAP-43)."""

from __future__ import annotations

import math

from promo_slot_allocator.brand_freq_capper.contracts import (
    BrandCapSnapshot,
    CampaignPolicySpec,
)
from promo_slot_allocator.brand_freq_capper.service import BrandFreqCapperService
from promo_slot_allocator.countdown_urgency_decay.contracts import UrgencyAdjustedListing
from promo_slot_allocator.slot_constraint_solver.contracts import (
    AllocatedSlotItem,
    SolverMetrics,
)

CANONICAL_CHANNELS: tuple[str, ...] = ("organic", "sponsored_ad", "flash_deal")


def allocate_integer_quotas(
    total_slots: int,
    raw_ratios: dict[str, float],
    *,
    ad_ratio_cap: float,
    flash_ratio_target: float | None = None,
) -> dict[str, int]:
    """Allocate exact integer slot counts conserving total_slots via largest remainder (TRAP-24).

    Naive `int(total * r)` or `round(total * r)` can under-allocate or over-allocate
    by 1-2 slots (e.g. 3 channels at 1/3 each of 10 slots -> 3+3+3=9 != 10).
    Hamilton's largest-remainder method strictly guarantees `sum(quotas.values()) == total_slots`
    while clamping `sponsored_ad` to `floor(total_slots * ad_ratio_cap)`.
    """
    if total_slots <= 0:
        return {ch: 0 for ch in CANONICAL_CHANNELS}

    effective = {ch: max(0.0, float(raw_ratios.get(ch, 0.0))) for ch in CANONICAL_CHANNELS}
    if flash_ratio_target is not None:
        effective["flash_deal"] = max(0.0, float(flash_ratio_target))

    max_ad_slots = int(math.floor(total_slots * min(1.0, max(0.0, ad_ratio_cap)) + 1e-12))
    effective["sponsored_ad"] = min(effective["sponsored_ad"], ad_ratio_cap)

    weight_sum = math.fsum(effective.values())
    if weight_sum <= 1e-12:
        effective = {"organic": 1.0, "sponsored_ad": 0.0, "flash_deal": 0.0}
        weight_sum = 1.0

    normalized = {ch: effective[ch] / weight_sum for ch in CANONICAL_CHANNELS}
    exact_shares = {ch: total_slots * normalized[ch] for ch in CANONICAL_CHANNELS}
    floors = {ch: int(math.floor(exact_shares[ch])) for ch in CANONICAL_CHANNELS}
    floors["sponsored_ad"] = min(floors["sponsored_ad"], max_ad_slots)

    remainders = {ch: exact_shares[ch] - floors[ch] for ch in CANONICAL_CHANNELS}
    remaining = total_slots - sum(floors.values())

    # Distribute leftover slots strictly by largest fractional remainder with deterministic tie-break
    priority_order = {"organic": 0, "flash_deal": 1, "sponsored_ad": 2}
    while remaining > 0:
        candidates = [
            ch
            for ch in CANONICAL_CHANNELS
            if not (ch == "sponsored_ad" and floors[ch] >= max_ad_slots)
        ]
        if not candidates:
            floors["organic"] += remaining
            remaining = 0
            break
        candidates.sort(key=lambda ch: (-remainders[ch], priority_order[ch]))
        chosen = candidates[0]
        floors[chosen] += 1
        remainders[chosen] = -1.0
        remaining -= 1

    return floors


def compute_safe_solver_metrics(
    requested_slots: int,
    slots: list[AllocatedSlotItem],
    eligible_count: int,
    channel_quotas: dict[str, int],
) -> SolverMetrics:
    """Compute bounded metrics without ZeroDivisionError or NaN on empty slates (TRAP-43)."""
    allocated = len(slots)
    quota_conserved = sum(channel_quotas.values()) == requested_slots

    if requested_slots <= 0:
        return SolverMetrics(
            requested_slots=0,
            allocated_slots=0,
            fill_rate=0.0,
            ad_share=0.0,
            flash_share=0.0,
            organic_share=0.0,
            mean_utility=None,
            mean_margin_rate=None,
            ndcg_proxy=0.0,
            unique_brands=0,
            quota_conserved=quota_conserved,
            degraded_reason="ZERO_SLOTS_REQUESTED",
        )

    if allocated == 0:
        reason = "NO_ELIGIBLE_CANDIDATES" if eligible_count == 0 else "CONSTRAINTS_EXHAUSTED_POOL"
        return SolverMetrics(
            requested_slots=requested_slots,
            allocated_slots=0,
            fill_rate=0.0,
            ad_share=0.0,
            flash_share=0.0,
            organic_share=0.0,
            mean_utility=None,
            mean_margin_rate=None,
            ndcg_proxy=0.0,
            unique_brands=0,
            quota_conserved=quota_conserved,
            degraded_reason=reason,
        )

    fill_rate = allocated / float(requested_slots)
    ad_cnt = sum(1 for item in slots if item.channel == "sponsored_ad")
    flash_cnt = sum(1 for item in slots if item.channel == "flash_deal")
    org_cnt = sum(1 for item in slots if item.channel == "organic")

    utilities = [item.final_utility for item in slots]
    margins = [float(item.net_margin_rate) for item in slots]
    mean_util = math.fsum(utilities) / allocated
    mean_margin = math.fsum(margins) / allocated

    dcg = math.fsum(
        max(0.0, item.final_utility) / math.log2(idx + 2.0)
        for idx, item in enumerate(slots)
    )
    ideal_utils = sorted((max(0.0, u) for u in utilities), reverse=True)
    idcg = math.fsum(u / math.log2(idx + 2.0) for idx, u in enumerate(ideal_utils))
    ndcg = 1.0 if idcg <= 1e-12 else min(1.0, dcg / idcg)

    degraded_reason = "PARTIAL_FILL" if allocated < requested_slots else None
    return SolverMetrics(
        requested_slots=requested_slots,
        allocated_slots=allocated,
        fill_rate=fill_rate,
        ad_share=ad_cnt / float(allocated),
        flash_share=flash_cnt / float(allocated),
        organic_share=org_cnt / float(allocated),
        mean_utility=mean_util,
        mean_margin_rate=mean_margin,
        ndcg_proxy=ndcg,
        unique_brands=len({item.brand_id for item in slots}),
        quota_conserved=quota_conserved,
        degraded_reason=degraded_reason,
    )


def solve_constrained_slate(
    eligible: list[UrgencyAdjustedListing],
    *,
    total_slots: int,
    channel_quotas: dict[str, int],
    policy: CampaignPolicySpec,
    cap_snapshot: BrandCapSnapshot,
    capper_service: BrandFreqCapperService,
) -> tuple[list[AllocatedSlotItem], dict[str, str], dict[str, int], dict[str, int]]:
    """Greedily fill slots enforcing channel quotas, ad spacing, and brand/shop caps."""
    if total_slots <= 0 or not eligible:
        return [], {}, {}, {}

    remaining_quota = dict(channel_quotas)
    max_ad_slots = channel_quotas.get("sponsored_ad", 0)
    placed: list[AllocatedSlotItem] = []
    placed_skus: set[str] = set()
    rejected: dict[str, str] = {}
    brand_inc: dict[str, int] = {}
    shop_inc: dict[str, int] = {}
    last_ad_slot = -10_000

    ordered_pool = sorted(
        eligible,
        key=lambda item: (-item.final_utility, item.verdict.listing.candidate.sku_id),
    )

    for slot_pos in range(1, total_slots + 1):
        chosen: UrgencyAdjustedListing | None = None
        fallback_candidate: UrgencyAdjustedListing | None = None

        for item in ordered_pool:
            cand = item.verdict.listing.candidate
            if cand.sku_id in placed_skus:
                continue

            cap_decision = capper_service.evaluate_brand_quota(
                cand.brand_id,
                cand.shop_id,
                policy,
                cap_snapshot,
                pending_brand_counts=brand_inc,
                pending_shop_counts=shop_inc,
            )
            if not cap_decision.allowed:
                rejected[cand.sku_id] = cap_decision.reason
                continue

            if cand.channel == "sponsored_ad":
                ads_placed = sum(1 for p in placed if p.channel == "sponsored_ad")
                if ads_placed >= max_ad_slots:
                    rejected[cand.sku_id] = "ad_quota_full"
                    continue
                if slot_pos - last_ad_slot <= policy.min_ad_gap:
                    rejected[cand.sku_id] = "ad_gap_conflict"
                    continue

            if remaining_quota.get(cand.channel, 0) > 0:
                chosen = item
                break

            # Allow non-ad fallback if a channel's quota is exhausted but slots remain open
            if fallback_candidate is None and cand.channel != "sponsored_ad":
                fallback_candidate = item

        selected = chosen or fallback_candidate
        if selected is None:
            break

        cand = selected.verdict.listing.candidate
        placed_skus.add(cand.sku_id)
        rejected.pop(cand.sku_id, None)
        if remaining_quota.get(cand.channel, 0) > 0:
            remaining_quota[cand.channel] -= 1
        if cand.channel == "sponsored_ad":
            last_ad_slot = slot_pos

        brand_inc[cand.brand_id] = brand_inc.get(cand.brand_id, 0) + 1
        shop_inc[cand.shop_id] = shop_inc.get(cand.shop_id, 0) + 1
        placed.append(
            AllocatedSlotItem(
                slot_index=slot_pos,
                sku_id=cand.sku_id,
                brand_id=cand.brand_id,
                shop_id=cand.shop_id,
                category=cand.category,
                channel=cand.channel,
                final_utility=selected.final_utility,
                net_margin_rate=str(selected.verdict.breakdown.net_margin_rate),
                urgency_multiplier=selected.urgency_multiplier,
                urgency_phase=selected.phase,
                applied_rule_id=selected.verdict.applied_rule_id,
            )
        )

    for item in ordered_pool:
        sku_id = item.verdict.listing.candidate.sku_id
        if sku_id not in placed_skus and sku_id not in rejected:
            rejected[sku_id] = "quota_full"

    return placed, rejected, brand_inc, shop_inc
