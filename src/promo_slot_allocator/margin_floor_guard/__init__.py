"""Gross-margin and commission floor guardrail using Decimal arithmetic."""

from __future__ import annotations

from promo_slot_allocator.margin_floor_guard.contracts import (
    VALID_GUARD_VERDICTS,
    CommissionBreakdown,
    GuardAuditReport,
    GuardVerdict,
    MarginRule,
)
from promo_slot_allocator.margin_floor_guard.service import MarginFloorGuardService

__all__ = [
    "VALID_GUARD_VERDICTS",
    "CommissionBreakdown",
    "GuardAuditReport",
    "GuardVerdict",
    "MarginFloorGuardService",
    "MarginRule",
]
