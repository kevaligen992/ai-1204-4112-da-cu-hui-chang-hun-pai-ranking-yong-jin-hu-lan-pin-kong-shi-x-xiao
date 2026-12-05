"""Data contracts for campaign policy versioning and brand/shop frequency caps."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from typing import Any

from promo_slot_allocator.core.promo_store import PromoAllocatorError


def parse_utc_iso(ts: str) -> datetime:
    """Parse ISO-8601 timestamp and normalize to UTC timezone-aware datetime."""
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PromoAllocatorError(f"Invalid ISO timestamp: {ts}", code="INVALID_TIMESTAMP") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class CampaignPolicySpec:
    """Versioned campaign slot allocation & frequency-cap policy."""

    campaign_id: str
    venue_id: str
    version: int
    effective_from: str
    effective_to: str
    ad_ratio_cap: float
    flash_ratio_target: float
    brand_window_cap: int
    shop_window_cap: int
    min_ad_gap: int
    urgency_gamma: float
    post_deadline_penalty: float
    gateway_fee_rate: str = "0.006"
    status: str = "active"
    policy_hash: str = ""

    def validate(self) -> None:
        if not self.campaign_id.strip() or not self.venue_id.strip():
            raise PromoAllocatorError("campaign_id and venue_id are required", code="INVALID_POLICY")
        if self.version < 1:
            raise PromoAllocatorError(f"version must be >= 1, got {self.version}", code="INVALID_POLICY")
        start_dt = parse_utc_iso(self.effective_from)
        end_dt = parse_utc_iso(self.effective_to)
        if end_dt <= start_dt:
            raise PromoAllocatorError(
                f"effective_to ({self.effective_to}) must be after effective_from ({self.effective_from})",
                code="INVALID_POLICY_WINDOW",
            )
        if not (0.0 <= self.ad_ratio_cap <= 1.0) or not (0.0 <= self.flash_ratio_target <= 1.0):
            raise PromoAllocatorError("ad_ratio_cap and flash_ratio_target must lie in [0, 1]", code="INVALID_POLICY")
        if self.brand_window_cap < 1 or self.shop_window_cap < 1 or self.min_ad_gap < 0:
            raise PromoAllocatorError("Invalid cap or min_ad_gap values", code="INVALID_POLICY")
        if self.urgency_gamma < 0.0 or not (0.0 <= self.post_deadline_penalty <= 1.0):
            raise PromoAllocatorError("Invalid urgency_gamma or post_deadline_penalty", code="INVALID_POLICY")
        Decimal(self.gateway_fee_rate)

    def compute_hash(self) -> str:
        """Deterministic SHA-256 fingerprint over all behavioral policy parameters."""
        canonical = {
            "campaign_id": self.campaign_id,
            "venue_id": self.venue_id,
            "version": self.version,
            "effective_from": parse_utc_iso(self.effective_from).isoformat(),
            "effective_to": parse_utc_iso(self.effective_to).isoformat(),
            "ad_ratio_cap": round(self.ad_ratio_cap, 6),
            "flash_ratio_target": round(self.flash_ratio_target, 6),
            "brand_window_cap": self.brand_window_cap,
            "shop_window_cap": self.shop_window_cap,
            "min_ad_gap": self.min_ad_gap,
            "urgency_gamma": round(self.urgency_gamma, 6),
            "post_deadline_penalty": round(self.post_deadline_penalty, 6),
            "gateway_fee_rate": str(Decimal(self.gateway_fee_rate)),
        }
        raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:24]

    def to_dict(self) -> dict[str, Any]:
        return {
            "campaign_id": self.campaign_id,
            "venue_id": self.venue_id,
            "version": self.version,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "ad_ratio_cap": self.ad_ratio_cap,
            "flash_ratio_target": self.flash_ratio_target,
            "brand_window_cap": self.brand_window_cap,
            "shop_window_cap": self.shop_window_cap,
            "min_ad_gap": self.min_ad_gap,
            "urgency_gamma": self.urgency_gamma,
            "post_deadline_penalty": self.post_deadline_penalty,
            "gateway_fee_rate": self.gateway_fee_rate,
            "status": self.status,
            "policy_hash": self.policy_hash or self.compute_hash(),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CampaignPolicySpec":
        spec = cls(
            campaign_id=str(payload["campaign_id"]),
            venue_id=str(payload["venue_id"]),
            version=int(payload["version"]),
            effective_from=str(payload["effective_from"]),
            effective_to=str(payload["effective_to"]),
            ad_ratio_cap=float(payload["ad_ratio_cap"]),
            flash_ratio_target=float(payload["flash_ratio_target"]),
            brand_window_cap=int(payload["brand_window_cap"]),
            shop_window_cap=int(payload["shop_window_cap"]),
            min_ad_gap=int(payload["min_ad_gap"]),
            urgency_gamma=float(payload["urgency_gamma"]),
            post_deadline_penalty=float(payload.get("post_deadline_penalty", 0.15)),
            gateway_fee_rate=str(payload.get("gateway_fee_rate", "0.006")),
            status=str(payload.get("status", "active")),
            policy_hash=str(payload.get("policy_hash", "")),
        )
        spec.validate()
        if not spec.policy_hash:
            spec = cls(**{**spec.to_dict(), "policy_hash": spec.compute_hash()})
        return spec


@dataclass(frozen=True)
class PolicyPublishResult:
    """Result returned when publishing a campaign slot policy version."""

    policy: CampaignPolicySpec
    superseded_versions: tuple[int, ...]
    published_at: str


@dataclass(frozen=True)
class BrandCapSnapshot:
    """Live persisted brand and shop usage counts within a rolling window bucket."""

    venue_id: str
    campaign_id: str
    policy_version: int
    window_bucket: str
    brand_counts: dict[str, int]
    shop_counts: dict[str, int]


@dataclass(frozen=True)
class CapCheckDecision:
    """Frequency-cap evaluation result for a single candidate entity pair."""

    allowed: bool
    brand_id: str
    shop_id: str
    brand_used: int
    brand_cap: int
    shop_used: int
    shop_cap: int
    reason: str
