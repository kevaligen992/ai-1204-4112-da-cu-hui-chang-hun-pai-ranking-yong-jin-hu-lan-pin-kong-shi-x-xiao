"""Deterministic last-slot contention adjudication engine with auditable rule evidence.

业务取舍（由系统按当时业务条件裁定保留哪一侧并留依据）：

- ``WAIT_CONFIRM``：末位请求多等确认，守住品牌/店铺不超发，峰值响应变慢；
- ``LEAVE_EMPTY``：末位留空先回响应，拥堵缓解，但丢掉可成交坑位；
- ``AUTO``：按队列深度、在途请求数、小时桶剩余分钟等可复核指标走有序规则裁决。

每条裁决都生成稳定 ``decision_id`` 并完整持久化输入指标、命中规则与理由。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from promo_slot_allocator.seckill_settlement.contracts import (
    MODE_AUTO,
    MODE_LEAVE_EMPTY,
    MODE_WAIT_CONFIRM,
    SIDE_HOLD_LAST_SLOT,
    SIDE_LEAVE_EMPTY,
    LastSlotAdjudication,
    LastSlotContext,
)

# Ordered AUTO rules: first match wins, so rulings are deterministic and reviewable.
RULE_FORCED_WAIT = "LSR-01_FORCED_HOLD_WHEN_BUCKET_CLOSING"
RULE_CONGESTION = "LSR-02_LEAVE_EMPTY_UNDER_PEAK_CONGESTION"
RULE_DEEP_QUEUE = "LSR-03_LEAVE_EMPTY_WHEN_QUEUE_DEEP"
RULE_DEFAULT_HOLD = "LSR-04_DEFAULT_HOLD_LAST_SLOT"

RULE_FORCED_WAIT_MANUAL = "LSR-00_MANUAL_WAIT_CONFIRM_OVERRIDE"
RULE_LEAVE_EMPTY_MANUAL = "LSR-00_MANUAL_LEAVE_EMPTY_OVERRIDE"


class LastSlotAdjudicator:
    """Pure, side-effect-free policy engine for brand hourly last-slot contention."""

    def __init__(
        self,
        *,
        default_mode: str = MODE_AUTO,
        congestion_inflight_threshold: int = 16,
        congestion_queue_threshold: int = 8,
        deep_queue_threshold: int = 16,
        closing_bucket_minutes: int = 5,
    ) -> None:
        self.default_mode = default_mode
        self.congestion_inflight_threshold = int(congestion_inflight_threshold)
        self.congestion_queue_threshold = int(congestion_queue_threshold)
        self.deep_queue_threshold = int(deep_queue_threshold)
        self.closing_bucket_minutes = int(closing_bucket_minutes)

    @classmethod
    def from_config(cls, config: dict[str, Any] | None) -> "LastSlotAdjudicator":
        cfg = config or {}
        section = cfg.get("seckill_settlement", {}) if isinstance(cfg, dict) else {}
        return cls(
            default_mode=str(section.get("last_slot_default_mode", MODE_AUTO)),
            congestion_inflight_threshold=int(
                section.get("congestion_inflight_threshold", 16)
            ),
            congestion_queue_threshold=int(section.get("congestion_queue_threshold", 8)),
            deep_queue_threshold=int(section.get("deep_queue_threshold", 16)),
            closing_bucket_minutes=int(section.get("closing_bucket_minutes", 5)),
        )

    def adjudicate(
        self,
        context: LastSlotContext,
        *,
        order_no: str,
        requested_mode: str | None = None,
    ) -> LastSlotAdjudication:
        mode = requested_mode or self.default_mode
        if mode not in {MODE_AUTO, MODE_WAIT_CONFIRM, MODE_LEAVE_EMPTY}:
            mode = MODE_AUTO

        if mode == MODE_WAIT_CONFIRM:
            chosen_side = SIDE_HOLD_LAST_SLOT
            rule_id = RULE_FORCED_WAIT_MANUAL
            rationale = (
                "请求显式/配置指定 WAIT_CONFIRM：末位请求进入等待确认，"
                "优先保证品牌与店铺本小时额度不超发，接受峰值响应变慢。"
            )
        elif mode == MODE_LEAVE_EMPTY:
            chosen_side = SIDE_LEAVE_EMPTY
            rule_id = RULE_LEAVE_EMPTY_MANUAL
            rationale = (
                "请求显式/配置指定 LEAVE_EMPTY：末位留空立即返回以缓解拥堵，"
                "放弃该可成交坑位且不预占任何额度。"
            )
        else:
            chosen_side, rule_id, rationale = self._auto_rule(context)

        decision_id = self._build_decision_id(
            context, mode, chosen_side, rule_id, order_no
        )
        return LastSlotAdjudication(
            decision_id=decision_id,
            policy_mode=mode,
            chosen_side=chosen_side,
            rule_id=rule_id,
            rationale=rationale,
            context=context,
        )

    def _auto_rule(
        self, context: LastSlotContext
    ) -> tuple[str, str, str]:
        # LSR-01: bucket about to roll over -> held slot would be wasted; confirm now.
        if context.minutes_left_in_bucket <= self.closing_bucket_minutes:
            return (
                SIDE_HOLD_LAST_SLOT,
                RULE_FORCED_WAIT,
                f"距小时桶结束仅 {context.minutes_left_in_bucket} 分钟 "
                f"(<= {self.closing_bucket_minutes})，留空将必然浪费末位坑位，"
                "裁定等待确认守住成交。",
            )
        # LSR-02: simultaneous congestion on both inflight and queue dimensions.
        if (
            context.inflight_requests >= self.congestion_inflight_threshold
            and context.queue_depth >= self.congestion_queue_threshold
        ):
            return (
                SIDE_LEAVE_EMPTY,
                RULE_CONGESTION,
                f"在途请求 {context.inflight_requests} >= {self.congestion_inflight_threshold} "
                f"且等待队列 {context.queue_depth} >= {self.congestion_queue_threshold}，"
                "峰值拥堵优先，末位留空先回响应。",
            )
        # LSR-03: deep queue alone also threatens peak latency.
        if context.queue_depth >= self.deep_queue_threshold:
            return (
                SIDE_LEAVE_EMPTY,
                RULE_DEEP_QUEUE,
                f"等待队列深度 {context.queue_depth} >= {self.deep_queue_threshold}，"
                "末位等待确认会进一步放大尾延迟，裁定末位留空。",
            )
        # LSR-04: default to protecting brand/shop from over-issuance.
        return (
            SIDE_HOLD_LAST_SLOT,
            RULE_DEFAULT_HOLD,
            "未触发拥堵阈值，默认裁定等待确认，守住品牌与店铺本小时不超发。",
        )

    @staticmethod
    def _build_decision_id(
        context: LastSlotContext,
        mode: str,
        chosen_side: str,
        rule_id: str,
        order_no: str,
    ) -> str:
        # Bind the deterministic id to both the business metrics and the order number so
        # that distinct orders adjudicated against identical metrics never collide, while
        # re-adjudicating the same order with the same inputs still reproduces the same id.
        canonical = {
            "scope": [
                context.venue_id,
                context.campaign_id,
                context.window_bucket,
                context.brand_id,
                context.shop_id,
            ],
            "order_no": order_no,
            "order_metrics": context.to_metrics_dict(),
            "mode": mode,
            "side": chosen_side,
            "rule_id": rule_id,
        }
        raw = json.dumps(
            canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return f"lsd_{hashlib.sha256(raw).hexdigest()[:20]}"
