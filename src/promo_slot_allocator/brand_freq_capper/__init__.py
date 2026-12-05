"""Brand/shop slot frequency capper and campaign policy version registry."""

from __future__ import annotations

from promo_slot_allocator.brand_freq_capper.contracts import (
    BrandCapSnapshot,
    CampaignPolicySpec,
    CapCheckDecision,
    PolicyPublishResult,
)
from promo_slot_allocator.brand_freq_capper.service import BrandFreqCapperService

__all__ = [
    "BrandCapSnapshot",
    "BrandFreqCapperService",
    "CampaignPolicySpec",
    "CapCheckDecision",
    "PolicyPublishResult",
]
