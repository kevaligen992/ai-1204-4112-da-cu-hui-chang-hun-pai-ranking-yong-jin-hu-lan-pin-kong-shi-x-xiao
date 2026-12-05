"""Data contracts for campaign countdown urgency decay and cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass

from promo_slot_allocator.margin_floor_guard.contracts import GuardVerdict


@dataclass(frozen=True)
class CountdownWindow:
    """Remaining time and stock scarcity descriptor for a promo listing."""

    sku_id: str
    channel: str
    now_iso: str
    countdown_end_iso: str
    remaining_seconds: float
    stock_remaining: int
    stock_initial: int
    is_expired: bool


@dataclass(frozen=True)
class UrgencyCurvePoint:
    """Cached multiplier entry bound to a specific policy hash and minute bucket."""

    campaign_id: str
    policy_hash: str
    bucket_minute: int
    phase: str
    base_multiplier: float
    urgency_gamma: float


@dataclass(frozen=True)
class UrgencyAdjustedListing:
    """Margin-approved listing re-weighted by countdown urgency & scarcity."""

    verdict: GuardVerdict
    countdown: CountdownWindow
    phase: str
    urgency_multiplier: float
    scarcity_bonus: float
    final_utility: float
    suppressed_expired: bool
    policy_hash: str


@dataclass(frozen=True)
class CurveCacheStats:
    """Observability counters for policy-hash keyed urgency curve cache."""

    active_policy_hash: str
    cache_entries: int
    cache_hits: int
    cache_misses: int
    invalidations: int

    def to_dict(self) -> dict[str, int | str]:
        return {
            "active_policy_hash": self.active_policy_hash,
            "cache_entries": self.cache_entries,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "invalidations": self.invalidations,
        }


@dataclass(frozen=True)
class UrgencyBatchReport:
    """Batch urgency adjustment output including expired suppression counts."""

    eligible_listings: tuple[UrgencyAdjustedListing, ...]
    suppressed_listings: tuple[UrgencyAdjustedListing, ...]
    policy_hash: str
    policy_version: int
    cache_stats: CurveCacheStats
