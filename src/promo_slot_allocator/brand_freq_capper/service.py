"""Service facade for campaign policy registry and brand/shop frequency caps."""

from __future__ import annotations

from promo_slot_allocator.brand_freq_capper.contracts import (
    BrandCapSnapshot,
    CampaignPolicySpec,
    CapCheckDecision,
    PolicyPublishResult,
)
from promo_slot_allocator.brand_freq_capper.policy_cap_registry import (
    SQLitePolicyCapRegistry,
    compute_window_bucket,
)
from promo_slot_allocator.core.promo_store import PromoAllocatorError, PromoSQLiteStore


class BrandFreqCapperService:
    """Manages versioned campaign policies and live SQLite WAL brand/shop slot counters."""

    def __init__(self, store: PromoSQLiteStore, *, bucket_hours: int = 1) -> None:
        self.store = store
        self.bucket_hours = max(1, int(bucket_hours))
        self._registry = SQLitePolicyCapRegistry(store)

    def publish_policy(
        self,
        spec: CampaignPolicySpec,
        *,
        supersede_same_campaign: bool = False,
    ) -> PolicyPublishResult:
        """Publish a versioned policy while enforcing effective-window non-overlap."""
        return self._registry.publish_policy(
            spec,
            supersede_same_campaign=supersede_same_campaign,
        )

    def ensure_default_policy(self, spec: CampaignPolicySpec) -> CampaignPolicySpec:
        """Seed default policy if no active policy covers its start timestamp."""
        existing = self._registry.fetch_active_policy(spec.venue_id, spec.effective_from)
        if existing is not None:
            return existing
        return self.publish_policy(spec).policy

    def get_active_policy(self, venue_id: str, now_iso: str) -> CampaignPolicySpec:
        """Fetch active campaign policy for venue at timestamp or raise."""
        policy = self._registry.fetch_active_policy(venue_id, now_iso)
        if policy is None:
            raise PromoAllocatorError(
                f"No active campaign policy for venue={venue_id} at {now_iso}",
                code="POLICY_NOT_FOUND",
            )
        return policy

    def list_policy_history(self, venue_id: str) -> tuple[CampaignPolicySpec, ...]:
        """Return all historical and active policies for a venue."""
        return tuple(self._registry.list_policies(venue_id))

    def get_cap_snapshot(
        self,
        policy: CampaignPolicySpec,
        now_iso: str,
    ) -> BrandCapSnapshot:
        """Fetch current persisted brand/shop exposure counters for the current bucket."""
        bucket = compute_window_bucket(now_iso, self.bucket_hours)
        return self._registry.load_cap_snapshot(
            policy.venue_id,
            policy.campaign_id,
            policy.version,
            bucket,
        )

    def evaluate_brand_quota(
        self,
        brand_id: str,
        shop_id: str,
        policy: CampaignPolicySpec,
        snapshot: BrandCapSnapshot,
        *,
        pending_brand_counts: dict[str, int] | None = None,
        pending_shop_counts: dict[str, int] | None = None,
    ) -> CapCheckDecision:
        """Check whether placing an item violates persisted + in-flight brand/shop caps."""
        pending_b = (pending_brand_counts or {}).get(brand_id, 0)
        pending_s = (pending_shop_counts or {}).get(shop_id, 0)
        used_b = snapshot.brand_counts.get(brand_id, 0) + pending_b
        used_s = snapshot.shop_counts.get(shop_id, 0) + pending_s

        if used_b >= policy.brand_window_cap:
            return CapCheckDecision(
                allowed=False,
                brand_id=brand_id,
                shop_id=shop_id,
                brand_used=used_b,
                brand_cap=policy.brand_window_cap,
                shop_used=used_s,
                shop_cap=policy.shop_window_cap,
                reason="brand_cap_exhausted",
            )
        if used_s >= policy.shop_window_cap:
            return CapCheckDecision(
                allowed=False,
                brand_id=brand_id,
                shop_id=shop_id,
                brand_used=used_b,
                brand_cap=policy.brand_window_cap,
                shop_used=used_s,
                shop_cap=policy.shop_window_cap,
                reason="shop_cap_exhausted",
            )
        return CapCheckDecision(
            allowed=True,
            brand_id=brand_id,
            shop_id=shop_id,
            brand_used=used_b,
            brand_cap=policy.brand_window_cap,
            shop_used=used_s,
            shop_cap=policy.shop_window_cap,
            reason="within_cap",
        )

    def reserve_exposures(
        self,
        policy: CampaignPolicySpec,
        now_iso: str,
        brand_increments: dict[str, int],
        shop_increments: dict[str, int],
    ) -> BrandCapSnapshot:
        """Persist slot exposure increments into SQLite WAL for subsequent requests."""
        bucket = compute_window_bucket(now_iso, self.bucket_hours)
        return self._registry.increment_exposures(
            policy.venue_id,
            policy.campaign_id,
            policy.version,
            bucket,
            brand_increments,
            shop_increments,
        )
