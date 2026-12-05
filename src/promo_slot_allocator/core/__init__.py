"""Core persistence, configuration loading, and domain exception primitives."""

from __future__ import annotations

from promo_slot_allocator.core.promo_store import (
    InvalidCandidateError,
    MarginViolationError,
    PolicyOverlapError,
    PromoAllocatorError,
    PromoSQLiteStore,
    ReceiptNotFoundError,
    SlotBudgetError,
    atomic_write_json,
    load_promo_config,
)

__all__ = [
    "InvalidCandidateError",
    "MarginViolationError",
    "PolicyOverlapError",
    "PromoAllocatorError",
    "PromoSQLiteStore",
    "ReceiptNotFoundError",
    "SlotBudgetError",
    "atomic_write_json",
    "load_promo_config",
]
