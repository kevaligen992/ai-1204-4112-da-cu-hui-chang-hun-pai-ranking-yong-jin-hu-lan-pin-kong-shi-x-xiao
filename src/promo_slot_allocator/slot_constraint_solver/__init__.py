"""Slot constraint solver with largest-remainder quota conservation and safe metrics."""

from __future__ import annotations

from promo_slot_allocator.slot_constraint_solver.contracts import (
    AllocatedSlotItem,
    QuotaAllocationPlan,
    SlotAllocationRequest,
    SolverMetrics,
)
from promo_slot_allocator.slot_constraint_solver.service import SlotConstraintSolverService

__all__ = [
    "AllocatedSlotItem",
    "QuotaAllocationPlan",
    "SlotAllocationRequest",
    "SlotConstraintSolverService",
    "SolverMetrics",
]
