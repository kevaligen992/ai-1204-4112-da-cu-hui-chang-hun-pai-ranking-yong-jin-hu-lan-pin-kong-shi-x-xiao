"""Data contracts for M8 seckill last-slot adjudication and frequency-cap settlement."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any

from promo_slot_allocator.core.promo_store import PromoAllocatorError

# Lifecycle states of a seckill order inside the settlement ledger.
ORDER_PROCESSING = "PROCESSING"
ORDER_SETTLED = "SETTLED"
ORDER_REJECTED = "REJECTED"
ORDER_FAILED = "FAILED"

# Last-slot contention policy modes.
MODE_WAIT_CONFIRM = "WAIT_CONFIRM"
MODE_LEAVE_EMPTY = "LEAVE_EMPTY"
MODE_AUTO = "AUTO"

# Adjudicated sides for the last slot.
SIDE_HOLD_LAST_SLOT = "HOLD_LAST_SLOT"   # 末位等待确认：守住不超发
SIDE_LEAVE_EMPTY = "LEAVE_EMPTY"         # 末位留空：缓拥堵、可成交坑位放弃

TERMINAL_ORDER_STATES = frozenset({ORDER_SETTLED, ORDER_REJECTED, ORDER_FAILED})


def compute_request_fingerprint(payload: dict[str, Any]) -> str:
    """Canonical SHA-256 fingerprint of the idempotency-relevant request payload.

    The order number itself is excluded from the fingerprint: the same order number
    carrying different business parameters must be detectable as a content change.
    """
    canonical_payload = {
        key: value
        for key, value in payload.items()
        if key not in {"order_no", "request_fingerprint"}
    }
    raw = json.dumps(
        canonical_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class SeckillOrderRequest:
    """A concurrent seckill request competing for a brand's hourly last slot."""

    order_no: str
    venue_id: str
    campaign_id: str
    now_iso: str
    brand_id: str
    shop_id: str
    sku_id: str
    quantity: int = 1
    # AUTO / WAIT_CONFIRM / LEAVE_EMPTY; None falls back to service-level configuration.
    policy_mode: str | None = None
    # Free-form business metrics (queue depth, inflight count, ...) used by AUTO ruling.
    business_context: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        for field_name, value in (
            ("order_no", self.order_no),
            ("venue_id", self.venue_id),
            ("campaign_id", self.campaign_id),
            ("now_iso", self.now_iso),
            ("brand_id", self.brand_id),
            ("shop_id", self.shop_id),
            ("sku_id", self.sku_id),
        ):
            if not str(value).strip():
                raise PromoAllocatorError(
                    f"Seckill order field '{field_name}' must be non-empty",
                    code="INVALID_SECKILL_ORDER",
                )
        if self.quantity < 1 or self.quantity > 10_000:
            raise PromoAllocatorError(
                f"quantity must lie in [1, 10000], got {self.quantity}",
                code="INVALID_SECKILL_ORDER",
            )
        if self.policy_mode is not None and self.policy_mode not in {
            MODE_AUTO,
            MODE_WAIT_CONFIRM,
            MODE_LEAVE_EMPTY,
        }:
            raise PromoAllocatorError(
                f"Unknown last-slot policy_mode: {self.policy_mode}",
                code="INVALID_SECKILL_ORDER",
            )

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SeckillOrderRequest":
        try:
            req = cls(
                order_no=str(payload["order_no"]),
                venue_id=str(payload["venue_id"]),
                campaign_id=str(payload["campaign_id"]),
                now_iso=str(payload["now_iso"]),
                brand_id=str(payload["brand_id"]),
                shop_id=str(payload["shop_id"]),
                sku_id=str(payload["sku_id"]),
                quantity=int(payload.get("quantity", 1)),
                policy_mode=payload.get("policy_mode"),
                business_context=dict(payload.get("business_context") or {}),
            )
        except KeyError as exc:
            raise PromoAllocatorError(
                f"Missing required seckill order field: {exc.args[0]}",
                code="INVALID_SECKILL_ORDER",
            ) from exc
        req.validate()
        return req

    def fingerprint_input(self) -> dict[str, Any]:
        """Payload subset that participates in the idempotency fingerprint."""
        return {
            "venue_id": self.venue_id,
            "campaign_id": self.campaign_id,
            "now_iso": self.now_iso,
            "brand_id": self.brand_id,
            "shop_id": self.shop_id,
            "sku_id": self.sku_id,
            "quantity": self.quantity,
            "business_context": dict(self.business_context),
        }


@dataclass(frozen=True)
class LastSlotContext:
    """Business-condition snapshot presented to the last-slot adjudication engine."""

    venue_id: str
    campaign_id: str
    window_bucket: str
    brand_id: str
    shop_id: str
    remaining_before_brand: int
    remaining_before_shop: int
    requested_qty: int
    is_last_brand_slot: bool
    queue_depth: int
    inflight_requests: int
    minutes_left_in_bucket: int
    contention: bool

    def to_metrics_dict(self) -> dict[str, Any]:
        return {
            "remaining_before_brand": self.remaining_before_brand,
            "remaining_before_shop": self.remaining_before_shop,
            "requested_qty": self.requested_qty,
            "is_last_brand_slot": self.is_last_brand_slot,
            "queue_depth": self.queue_depth,
            "inflight_requests": self.inflight_requests,
            "minutes_left_in_bucket": self.minutes_left_in_bucket,
            "contention": self.contention,
        }


@dataclass(frozen=True)
class LastSlotAdjudication:
    """Deterministic, persistable ruling describing which side the system kept and why."""

    decision_id: str
    policy_mode: str
    chosen_side: str
    rule_id: str
    rationale: str
    context: LastSlotContext

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "policy_mode": self.policy_mode,
            "chosen_side": self.chosen_side,
            "rule_id": self.rule_id,
            "rationale": self.rationale,
            "context": self.context.to_metrics_dict(),
        }


@dataclass(frozen=True)
class SeckillReceipt:
    """Auditable settlement receipt whose quota impact is atomically paired with the ledger."""

    receipt_id: str
    order_no: str
    request_fingerprint: str
    venue_id: str
    campaign_id: str
    window_bucket: str
    brand_id: str
    shop_id: str
    sku_id: str
    quantity: int
    state: str
    last_slot_flag: bool
    last_slot_decision_id: str | None
    settled_brand_qty: int
    settled_shop_qty: int
    audit_digest: str
    created_at: str
    idempotent_replay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "order_no": self.order_no,
            "request_fingerprint": self.request_fingerprint,
            "venue_id": self.venue_id,
            "campaign_id": self.campaign_id,
            "window_bucket": self.window_bucket,
            "brand_id": self.brand_id,
            "shop_id": self.shop_id,
            "sku_id": self.sku_id,
            "quantity": self.quantity,
            "state": self.state,
            "last_slot_flag": self.last_slot_flag,
            "last_slot_decision_id": self.last_slot_decision_id,
            "settled_brand_qty": self.settled_brand_qty,
            "settled_shop_qty": self.settled_shop_qty,
            "audit_digest": self.audit_digest,
            "created_at": self.created_at,
            "idempotent_replay": self.idempotent_replay,
        }


@dataclass(frozen=True)
class SeckillSettlementResult:
    """Outcome of a settle/resume call, including quota view and any last-slot ruling."""

    receipt: SeckillReceipt | None
    state: str
    order_no: str
    brand_remaining: int
    shop_remaining: int
    brand_capacity: int
    shop_capacity: int
    last_slot_adjudication: LastSlotAdjudication | None
    waited_ms: float
    idempotent_replay: bool
    fail_reason: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt": None if self.receipt is None else self.receipt.to_dict(),
            "state": self.state,
            "order_no": self.order_no,
            "brand_remaining": self.brand_remaining,
            "shop_remaining": self.shop_remaining,
            "brand_capacity": self.brand_capacity,
            "shop_capacity": self.shop_capacity,
            "last_slot_adjudication": (
                None
                if self.last_slot_adjudication is None
                else self.last_slot_adjudication.to_dict()
            ),
            "waited_ms": round(self.waited_ms, 3),
            "idempotent_replay": self.idempotent_replay,
            "fail_reason": self.fail_reason,
        }


@dataclass(frozen=True)
class QuotaReconciliationReport:
    """Cross-check between quota journal movements, order states and persisted receipts."""

    venue_id: str
    campaign_id: str
    window_bucket: str
    scopes_checked: int
    journal_balances: dict[str, int]
    settled_balances: dict[str, int]
    processing_orders: tuple[str, ...]
    negative_balance_events: tuple[str, ...]
    receiptless_settled_orders: tuple[str, ...]
    balanced: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "venue_id": self.venue_id,
            "campaign_id": self.campaign_id,
            "window_bucket": self.window_bucket,
            "scopes_checked": self.scopes_checked,
            "journal_balances": dict(self.journal_balances),
            "settled_balances": dict(self.settled_balances),
            "processing_orders": list(self.processing_orders),
            "negative_balance_events": list(self.negative_balance_events),
            "receiptless_settled_orders": list(self.receiptless_settled_orders),
            "balanced": self.balanced,
        }
