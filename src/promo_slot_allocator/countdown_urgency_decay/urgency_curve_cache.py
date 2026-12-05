"""Countdown urgency boost/decay curve with policy-hash cache invalidation (TRAP-54)."""

from __future__ import annotations

import math

from promo_slot_allocator.brand_freq_capper.contracts import CampaignPolicySpec, parse_utc_iso
from promo_slot_allocator.countdown_urgency_decay.contracts import (
    CountdownWindow,
    CurveCacheStats,
    UrgencyCurvePoint,
)

PEAK_WINDOW_MINUTES = 60
FINAL_SPRINT_MINUTES = 10
PREHEAT_HORIZON_MINUTES = 360


def build_countdown_window(
    sku_id: str,
    channel: str,
    now_iso: str,
    countdown_end_iso: str,
    stock_remaining: int,
    stock_initial: int,
) -> CountdownWindow:
    """Parse timestamps into a normalized CountdownWindow."""
    now_dt = parse_utc_iso(now_iso)
    end_dt = parse_utc_iso(countdown_end_iso)
    remaining_sec = (end_dt - now_dt).total_seconds()
    return CountdownWindow(
        sku_id=sku_id,
        channel=channel,
        now_iso=now_dt.isoformat(),
        countdown_end_iso=end_dt.isoformat(),
        remaining_seconds=remaining_sec,
        stock_remaining=stock_remaining,
        stock_initial=max(1, stock_initial),
        is_expired=remaining_sec <= 0.0,
    )


def compute_curve_point(
    policy: CampaignPolicySpec,
    bucket_minute: int,
) -> UrgencyCurvePoint:
    """Evaluate piecewise countdown urgency multiplier for a minute bucket.

    Phases:
      - `expired` (<= 0 min): hard suppression down to `policy.post_deadline_penalty`
      - `final_sprint` (1..10 min): plateau near peak boost `1 + 1.15 * gamma`
      - `surge_hour` (11..60 min): hyperbolic rise as deadline approaches
      - `preheat_ramp` (61..360 min): gentle log ramp above 1.0
      - `steady` (> 360 min): neutral multiplier 1.0
    """
    gamma = max(0.0, policy.urgency_gamma)
    if bucket_minute <= 0:
        return UrgencyCurvePoint(
            campaign_id=policy.campaign_id,
            policy_hash=policy.policy_hash,
            bucket_minute=bucket_minute,
            phase="expired",
            base_multiplier=max(0.0, policy.post_deadline_penalty),
            urgency_gamma=gamma,
        )

    if bucket_minute <= FINAL_SPRINT_MINUTES:
        mult = 1.0 + 1.15 * gamma
        phase = "final_sprint"
    elif bucket_minute <= PEAK_WINDOW_MINUTES:
        proximity = (PEAK_WINDOW_MINUTES - bucket_minute) / float(
            PEAK_WINDOW_MINUTES - FINAL_SPRINT_MINUTES
        )
        mult = 1.0 + gamma * (0.35 + 0.80 * (proximity ** 1.25))
        phase = "surge_hour"
    elif bucket_minute <= PREHEAT_HORIZON_MINUTES:
        frac = (PREHEAT_HORIZON_MINUTES - bucket_minute) / float(
            PREHEAT_HORIZON_MINUTES - PEAK_WINDOW_MINUTES
        )
        mult = 1.0 + gamma * 0.35 * math.sqrt(max(0.0, frac))
        phase = "preheat_ramp"
    else:
        mult = 1.0
        phase = "steady"

    return UrgencyCurvePoint(
        campaign_id=policy.campaign_id,
        policy_hash=policy.policy_hash,
        bucket_minute=bucket_minute,
        phase=phase,
        base_multiplier=round(mult, 6),
        urgency_gamma=gamma,
    )


def compute_scarcity_bonus(stock_remaining: int, stock_initial: int, *, is_expired: bool) -> float:
    """Reward low remaining stock ratio during active promo windows; zero if expired or out of stock."""
    if is_expired or stock_remaining <= 0:
        return 0.0
    ratio = min(1.0, max(0.0, stock_remaining / float(max(1, stock_initial))))
    depletion = 1.0 - ratio
    if depletion < 0.40:
        return 0.0
    return round(0.18 * ((depletion - 0.40) / 0.60) ** 1.2, 6)


class PolicyHashCurveCache:
    """Urgency curve cache that evicts stale entries on policy_hash change (TRAP-54).

    Whenever `BrandFreqCapperService` publishes a new policy version, its `policy_hash`
    changes. Caching purely by `(campaign_id, bucket_minute)` would serve stale urgency
    curves from v1 after v2 updates `urgency_gamma` or `post_deadline_penalty`.
    Keying by `(venue_id, policy_hash, bucket_minute)` and purging old hashes per venue
    guarantees immediate cache invalidation across modules.
    """

    def __init__(self, max_entries: int = 512) -> None:
        self.max_entries = max(16, int(max_entries))
        self._entries: dict[tuple[str, str, int], UrgencyCurvePoint] = {}
        self._venue_active_hash: dict[str, str] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0

    def sync_policy_epoch(self, venue_id: str, policy_hash: str) -> bool:
        """Invalidate cached curve points for venue whenever policy_hash changes (TRAP-54)."""
        previous = self._venue_active_hash.get(venue_id)
        if previous is not None and previous != policy_hash:
            stale_keys = [
                key for key in self._entries if key[0] == venue_id and key[1] != policy_hash
            ]
            for key in stale_keys:
                del self._entries[key]
            self._invalidations += 1
            self._venue_active_hash[venue_id] = policy_hash
            return True
        self._venue_active_hash[venue_id] = policy_hash
        return False

    def get_or_compute(
        self,
        policy: CampaignPolicySpec,
        remaining_seconds: float,
    ) -> UrgencyCurvePoint:
        """Fetch curve point for current policy_hash or compute and cache it."""
        self.sync_policy_epoch(policy.venue_id, policy.policy_hash)
        bucket_minute = 0 if remaining_seconds <= 0.0 else int(math.ceil(remaining_seconds / 60.0))
        bucket_minute = min(bucket_minute, PREHEAT_HORIZON_MINUTES + 1)

        cache_key = (policy.venue_id, policy.policy_hash, bucket_minute)
        cached = self._entries.get(cache_key)
        if cached is not None:
            self._hits += 1
            return cached

        self._misses += 1
        point = compute_curve_point(policy, bucket_minute)
        if len(self._entries) >= self.max_entries:
            oldest_key = next(iter(self._entries))
            del self._entries[oldest_key]
        self._entries[cache_key] = point
        return point

    def snapshot_stats(self, venue_id: str) -> CurveCacheStats:
        return CurveCacheStats(
            active_policy_hash=self._venue_active_hash.get(venue_id, ""),
            cache_entries=len(self._entries),
            cache_hits=self._hits,
            cache_misses=self._misses,
            invalidations=self._invalidations,
        )
