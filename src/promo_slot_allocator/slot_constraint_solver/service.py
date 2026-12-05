"""Service facade for constrained mixed-channel slot allocation."""

from __future__ import annotations

from promo_slot_allocator.brand_freq_capper.contracts import (
    BrandCapSnapshot,
    CampaignPolicySpec,
)
from promo_slot_allocator.brand_freq_capper.service import BrandFreqCapperService
from promo_slot_allocator.countdown_urgency_decay.contracts import UrgencyAdjustedListing
from promo_slot_allocator.slot_constraint_solver.contracts import (
    QuotaAllocationPlan,
    SlotAllocationRequest,
)
from promo_slot_allocator.slot_constraint_solver.quota_conserver import (
    allocate_integer_quotas,
    compute_safe_solver_metrics,
    solve_constrained_slate,
)


class SlotConstraintSolverService:
    """Solves final promo slot slates honoring integer quotas, ad spacing, and brand caps."""

    def __init__(self, capper_service: BrandFreqCapperService) -> None:
        self.capper_service = capper_service

    def compute_quotas(
        self,
        total_slots: int,
        channel_ratios: dict[str, float],
        policy: CampaignPolicySpec,
    ) -> dict[str, int]:
        """Compute exact integer channel quotas conserving total_slots."""
        return allocate_integer_quotas(
            total_slots,
            channel_ratios,
            ad_ratio_cap=policy.ad_ratio_cap,
            flash_ratio_target=policy.flash_ratio_target,
        )

    def solve(
        self,
        request: SlotAllocationRequest,
        eligible_listings: list[UrgencyAdjustedListing] | tuple[UrgencyAdjustedListing, ...],
        *,
        policy: CampaignPolicySpec | None = None,
        cap_snapshot: BrandCapSnapshot | None = None,
    ) -> QuotaAllocationPlan:
        """Produce a constrained final slot allocation plan and safe metrics."""
        request.validate()
        active_policy = policy or self.capper_service.get_active_policy(
            request.venue_id,
            request.now_iso,
        )
        snapshot = cap_snapshot or self.capper_service.get_cap_snapshot(
            active_policy,
            request.now_iso,
        )
        quotas = self.compute_quotas(
            request.total_slots,
            request.channel_ratios,
            active_policy,
        )
        eligible_list = list(eligible_listings)
        slots, rejected, brand_inc, shop_inc = solve_constrained_slate(
            eligible_list,
            total_slots=request.total_slots,
            channel_quotas=quotas,
            policy=active_policy,
            cap_snapshot=snapshot,
            capper_service=self.capper_service,
        )
        metrics = compute_safe_solver_metrics(
            request.total_slots,
            slots,
            len(eligible_list),
            quotas,
        )
        return QuotaAllocationPlan(
            request_id=request.request_id,
            venue_id=request.venue_id,
            campaign_id=active_policy.campaign_id,
            policy_version=active_policy.version,
            policy_hash=active_policy.policy_hash,
            channel_quotas=quotas,
            slots=tuple(slots),
            rejected_reasons=rejected,
            brand_increments=brand_inc,
            shop_increments=shop_inc,
            metrics=metrics,
        )
