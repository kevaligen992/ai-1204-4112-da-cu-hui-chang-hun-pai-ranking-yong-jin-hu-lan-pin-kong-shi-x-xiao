"""Service facade for M8 seckill last-slot settlement and freq-cap ledger recovery."""

from __future__ import annotations

from datetime import timedelta
import json
import time
from typing import Any, Callable

from promo_slot_allocator.brand_freq_capper.contracts import parse_utc_iso
from promo_slot_allocator.core.promo_store import (
    IdempotencyConflictError,
    PromoSQLiteStore,
    SeckillOrderStateError,
    load_promo_config,
)
from promo_slot_allocator.seckill_settlement.adjudication import LastSlotAdjudicator
from promo_slot_allocator.seckill_settlement.contracts import (
    ORDER_FAILED,
    ORDER_PROCESSING,
    ORDER_REJECTED,
    ORDER_SETTLED,
    SIDE_LEAVE_EMPTY,
    TERMINAL_ORDER_STATES,
    LastSlotAdjudication,
    LastSlotContext,
    QuotaReconciliationReport,
    SeckillOrderRequest,
    SeckillReceipt,
    SeckillSettlementResult,
    compute_request_fingerprint,
)
from promo_slot_allocator.seckill_settlement.ledger import (
    MV_RELEASE,
    MV_RESERVE,
    MV_SETTLE,
    SeckillSettlementLedger,
    build_receipt_digest,
    hydrate_receipt,
    utc_now_iso,
)

Hook = Callable[[str, dict[str, Any]], None]


def _noop_hook(order_no: str, context: dict[str, Any]) -> None:
    return None


class SeckillSettlementService:
    """Coordinates idempotent seckill settlement, last-slot rulings and crash recovery."""

    def __init__(
        self,
        store: PromoSQLiteStore,
        *,
        config_path: str | None = None,
        config: dict[str, Any] | None = None,
        adjudicator: LastSlotAdjudicator | None = None,
        wait_confirm_hook: Hook | None = None,
        crash_after_reserve_hook: Hook | None = None,
    ) -> None:
        self.store = store
        self.config = config if config is not None else load_promo_config(config_path)
        section = self.config.get("seckill_settlement", {}) if isinstance(self.config, dict) else {}
        self.default_brand_capacity = int(section.get("brand_hourly_capacity", 1))
        self.default_shop_capacity = int(section.get("shop_hourly_capacity", 2))
        self.adjudicator = adjudicator or LastSlotAdjudicator.from_config(self.config)
        self.ledger = SeckillSettlementLedger(
            store,
            bucket_hours=int(section.get("bucket_hours", 1)),
        )
        self._wait_confirm_hook = wait_confirm_hook or _noop_hook
        self._crash_after_reserve_hook = crash_after_reserve_hook or _noop_hook

    # ------------------------------------------------------------- public -- #
    def settle(
        self,
        payload: dict[str, Any],
        *,
        brand_capacity: int | None = None,
        shop_capacity: int | None = None,
    ) -> SeckillSettlementResult:
        """Settle one seckill order: idempotency -> reserve -> last-slot ruling -> receipt."""
        request = SeckillOrderRequest.from_dict(payload)
        fingerprint = compute_request_fingerprint(request.fingerprint_input())
        window_bucket = self.ledger.bucket_for(request.now_iso)

        existing = self.ledger.get_order(request.order_no)
        if existing is not None:
            return self._handle_existing_order(request, fingerprint, existing)

        started = time.perf_counter()
        reservation = self._reserve(
            request,
            fingerprint,
            window_bucket,
            brand_capacity=brand_capacity,
            shop_capacity=shop_capacity,
        )
        waited_ms = (time.perf_counter() - started) * 1000.0

        # Simulated process crash AFTER quota reservation but BEFORE receipt confirmation.
        # The transaction already committed the reservation, so resume() must repair it.
        self._crash_after_reserve_hook(
            request.order_no,
            {"window_bucket": window_bucket, **reservation},
        )

        confirmation = self._confirm(request, window_bucket, reservation)
        result = self._build_result(
            request,
            window_bucket,
            state=confirmation["state"],
            receipt=confirmation["receipt"],
            adjudication=confirmation.get("adjudication"),
            waited_ms=waited_ms,
            idempotent_replay=False,
            fail_reason=confirmation.get("fail_reason"),
        )
        return result

    def resume(self, order_no: str) -> SeckillSettlementResult:
        """Resume an interrupted PROCESSING order and align quota with its receipt."""
        existing = self.ledger.get_order(order_no)
        if existing is None:
            raise SeckillOrderStateError(
                f"Cannot resume unknown order {order_no}",
            )
        state = str(existing["state"])
        if state in TERMINAL_ORDER_STATES:
            receipt_row = self.ledger.get_receipt_by_order(order_no)
            receipt = hydrate_receipt(receipt_row) if receipt_row is not None else None
            return self._build_result_from_row(
                existing,
                receipt=receipt,
                adjudication=self._load_adjudication(existing),
                waited_ms=0.0,
                idempotent_replay=True,
            )

        request = self._request_from_row(existing)
        reservation = {
            "reserved_brand_qty": int(existing["reserved_brand_qty"]),
            "reserved_shop_qty": int(existing["reserved_shop_qty"]),
            "last_slot_flag": bool(existing["last_slot_flag"]),
            "remaining_before_brand": None,
            "remaining_before_shop": None,
        }
        confirmation = self._confirm(request, str(existing["window_bucket"]), reservation)
        return self._build_result(
            request,
            str(existing["window_bucket"]),
            state=confirmation["state"],
            receipt=confirmation["receipt"],
            adjudication=confirmation.get("adjudication"),
            waited_ms=0.0,
            idempotent_replay=False,
            fail_reason=confirmation.get("fail_reason"),
        )

    def recover_pending(self, **filters: Any) -> list[SeckillSettlementResult]:
        """Recover every stuck PROCESSING order (e.g. on service startup after a crash)."""
        rows = self.ledger.list_processing_orders(**filters)
        return [self.resume(str(row["order_no"])) for row in rows]

    def reconcile(
        self,
        *,
        venue_id: str | None = None,
        campaign_id: str | None = None,
        window_bucket: str | None = None,
    ) -> QuotaReconciliationReport:
        """Verify quota journal movements match settled orders and every deduction has a receipt."""
        scopes = self.ledger.list_scopes()
        journal_balances: dict[str, int] = {}
        settled_balances: dict[str, int] = {}
        processing_orders: list[str] = []
        negative_balance_events: list[str] = []
        receiptless_settled: list[str] = []

        for scope in scopes:
            key = (
                f"{scope['window_bucket']}|{scope['brand_id']}|{scope['shop_id']}"
            )
            if venue_id and scope["venue_id"] != venue_id:
                continue
            if campaign_id and scope["campaign_id"] != campaign_id:
                continue
            if window_bucket and scope["window_bucket"] != window_bucket:
                continue
            orders = self.ledger.list_orders_in_scope(
                str(scope["venue_id"]),
                str(scope["campaign_id"]),
                str(scope["window_bucket"]),
                str(scope["brand_id"]),
                str(scope["shop_id"]),
            )
            settled_brand = 0
            settled_shop = 0
            for order in orders:
                order_no = str(order["order_no"])
                if str(order["state"]) == ORDER_PROCESSING:
                    processing_orders.append(order_no)
                if str(order["state"]) == ORDER_SETTLED:
                    settled_brand += int(order["reserved_brand_qty"])
                    settled_shop += int(order["reserved_shop_qty"])
                    if self.ledger.get_receipt_by_order(order_no) is None:
                        receiptless_settled.append(order_no)
                for mv in self.ledger.list_journal_for_order(order_no):
                    if int(mv["balance_after"]) < 0:
                        negative_balance_events.append(
                            f"{order_no}:{mv['movement_type']}:{mv['entity_type']}"
                        )
            with self.store.read_session() as conn:
                journal_balances[f"{key}|brand"] = self.ledger.consumed_balance(
                    conn,
                    str(scope["venue_id"]),
                    str(scope["campaign_id"]),
                    str(scope["window_bucket"]),
                    "brand",
                    str(scope["brand_id"]),
                )
                journal_balances[f"{key}|shop"] = self.ledger.consumed_balance(
                    conn,
                    str(scope["venue_id"]),
                    str(scope["campaign_id"]),
                    str(scope["window_bucket"]),
                    "shop",
                    str(scope["shop_id"]),
                )
            settled_balances[f"{key}|brand"] = settled_brand
            settled_balances[f"{key}|shop"] = settled_shop

        balanced = (
            journal_balances == settled_balances
            and not negative_balance_events
            and not receiptless_settled
            and not processing_orders
        )
        return QuotaReconciliationReport(
            venue_id=venue_id or "*",
            campaign_id=campaign_id or "*",
            window_bucket=window_bucket or "*",
            scopes_checked=len(scopes),
            journal_balances=journal_balances,
            settled_balances=settled_balances,
            processing_orders=tuple(processing_orders),
            negative_balance_events=tuple(negative_balance_events),
            receiptless_settled_orders=tuple(receiptless_settled),
            balanced=balanced,
        )

    def list_decisions(self, **filters: Any) -> list[dict[str, Any]]:
        rows = self.ledger.list_decisions(**filters)
        return [
            {
                "decision_id": str(row["decision_id"]),
                "venue_id": str(row["venue_id"]),
                "campaign_id": str(row["campaign_id"]),
                "window_bucket": str(row["window_bucket"]),
                "brand_id": str(row["brand_id"]),
                "shop_id": str(row["shop_id"]),
                "order_no": str(row["order_no"]),
                "remaining_before_brand": int(row["remaining_before_brand"]),
                "remaining_before_shop": int(row["remaining_before_shop"]),
                "requested_qty": int(row["requested_qty"]),
                "contended": bool(row["contended"]),
                "policy_mode": str(row["policy_mode"]),
                "chosen_side": str(row["chosen_side"]),
                "rule_id": str(row["rule_id"]),
                "metrics": json.loads(str(row["metrics_json"])),
                "rationale": str(row["rationale"]),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]

    # ------------------------------------------------------------ reserve -- #
    def _reserve(
        self,
        request: SeckillOrderRequest,
        fingerprint: str,
        window_bucket: str,
        *,
        brand_capacity: int | None,
        shop_capacity: int | None,
    ) -> dict[str, Any]:
        brand_cap = self._resolve_capacity(brand_capacity, self.default_brand_capacity)
        shop_cap = self._resolve_capacity(shop_capacity, self.default_shop_capacity)

        with self.store.transaction() as conn:
            # Inline upsert: opening a second write connection here would self-deadlock
            # against the BEGIN IMMEDIATE lock already held by this transaction.
            # Capacity is immutable once registered for a bucket: a later call carrying
            # different capacity parameters must never shrink/rewrite an existing ledger.
            ts = utc_now_iso()
            conn.execute(
                """
                INSERT INTO seckill_hourly_plans (
                    venue_id, campaign_id, window_bucket, brand_id, shop_id,
                    brand_capacity, shop_capacity, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(venue_id, campaign_id, window_bucket, brand_id, shop_id)
                DO NOTHING
                """,
                (
                    request.venue_id,
                    request.campaign_id,
                    window_bucket,
                    request.brand_id,
                    request.shop_id,
                    brand_cap,
                    shop_cap,
                    ts,
                ),
            )
            plan = self.ledger.get_plan(
                conn,
                request.venue_id,
                request.campaign_id,
                window_bucket,
                request.brand_id,
                request.shop_id,
            )
            brand_consumed = self.ledger.consumed_balance(
                conn,
                request.venue_id,
                request.campaign_id,
                window_bucket,
                "brand",
                request.brand_id,
            )
            shop_consumed = self.ledger.consumed_balance(
                conn,
                request.venue_id,
                request.campaign_id,
                window_bucket,
                "shop",
                request.shop_id,
            )
            remaining_brand = int(plan["brand_capacity"]) - brand_consumed
            remaining_shop = int(plan["shop_capacity"]) - shop_consumed

            self.ledger.insert_order(
                conn,
                order_no=request.order_no,
                request_fingerprint=fingerprint,
                venue_id=request.venue_id,
                campaign_id=request.campaign_id,
                window_bucket=window_bucket,
                brand_id=request.brand_id,
                shop_id=request.shop_id,
                sku_id=request.sku_id,
                quantity=request.quantity,
                request_payload_json=json.dumps(
                    request.fingerprint_input(), sort_keys=True, ensure_ascii=False
                ),
            )

            # Capacity is checked inside the write lock: over-issuance is impossible even
            # under a concurrent last-slot race; the loser simply fails the check.
            if remaining_brand < request.quantity or remaining_shop < request.quantity:
                self.ledger.update_order_state(
                    conn,
                    request.order_no,
                    state=ORDER_FAILED,
                    fail_reason="quota_exhausted_at_reserve",
                )
                return {
                    "reserved_brand_qty": 0,
                    "reserved_shop_qty": 0,
                    "last_slot_flag": False,
                    "remaining_before_brand": remaining_brand,
                    "remaining_before_shop": remaining_shop,
                    "exhausted": True,
                }

            last_slot_flag = remaining_brand <= request.quantity
            reserve_brand = request.quantity
            reserve_shop = request.quantity
            self.ledger.append_journal(
                conn,
                order_no=request.order_no,
                venue_id=request.venue_id,
                campaign_id=request.campaign_id,
                window_bucket=window_bucket,
                entity_type="brand",
                entity_id=request.brand_id,
                movement_type=MV_RESERVE,
                delta=reserve_brand,
            )
            self.ledger.append_journal(
                conn,
                order_no=request.order_no,
                venue_id=request.venue_id,
                campaign_id=request.campaign_id,
                window_bucket=window_bucket,
                entity_type="shop",
                entity_id=request.shop_id,
                movement_type=MV_RESERVE,
                delta=reserve_shop,
            )
            self.ledger.update_order_state(
                conn,
                request.order_no,
                state=ORDER_PROCESSING,
                reserved_brand_qty=reserve_brand,
                reserved_shop_qty=reserve_shop,
                last_slot_flag=last_slot_flag,
            )
            return {
                "reserved_brand_qty": reserve_brand,
                "reserved_shop_qty": reserve_shop,
                "last_slot_flag": last_slot_flag,
                "remaining_before_brand": remaining_brand,
                "remaining_before_shop": remaining_shop,
                "exhausted": False,
            }

    # ------------------------------------------------------------ confirm -- #
    def _confirm(
        self,
        request: SeckillOrderRequest,
        window_bucket: str,
        reservation: dict[str, Any],
    ) -> dict[str, Any]:
        if reservation.get("exhausted"):
            return self._confirm_failed(request, window_bucket, reservation)

        if not reservation["last_slot_flag"]:
            return self._confirm_settled(
                request,
                window_bucket,
                reservation,
                adjudication=None,
            )

        context = self._build_last_slot_context(request, window_bucket, reservation)
        adjudication = self.adjudicator.adjudicate(
            context,
            order_no=request.order_no,
            requested_mode=request.policy_mode,
        )

        if adjudication.chosen_side == SIDE_LEAVE_EMPTY:
            return self._confirm_rejected(
                request,
                window_bucket,
                reservation,
                adjudication=adjudication,
            )

        # WAIT_CONFIRM: the tail request blocks on confirmation while holding the slot,
        # guaranteeing no over-issuance at the cost of peak latency.
        self._wait_confirm_hook(
            request.order_no,
            {"adjudication": adjudication.to_dict()},
        )
        return self._confirm_settled(
            request,
            window_bucket,
            reservation,
            adjudication=adjudication,
        )

    def _confirm_settled(
        self,
        request: SeckillOrderRequest,
        window_bucket: str,
        reservation: dict[str, Any],
        *,
        adjudication: LastSlotAdjudication | None,
    ) -> dict[str, Any]:
        decision_id = adjudication.decision_id if adjudication is not None else None
        with self.store.transaction() as conn:
            if adjudication is not None:
                self.ledger.insert_decision(
                    conn,
                    adjudication.to_dict(),
                    order_no=request.order_no,
                    venue_id=request.venue_id,
                    campaign_id=request.campaign_id,
                    window_bucket=window_bucket,
                    brand_id=request.brand_id,
                    shop_id=request.shop_id,
                )
            order_row = self.ledger.get_order_conn(conn, request.order_no)
            settled_brand = int(reservation["reserved_brand_qty"])
            settled_shop = int(reservation["reserved_shop_qty"])
            digest = build_receipt_digest(
                order_row,
                settled_brand_qty=settled_brand,
                settled_shop_qty=settled_shop,
                state=ORDER_SETTLED,
                last_slot_decision_id=decision_id,
            )
            receipt_id = f"skr_{digest[:16]}"
            self.ledger.append_journal(
                conn,
                order_no=request.order_no,
                venue_id=request.venue_id,
                campaign_id=request.campaign_id,
                window_bucket=window_bucket,
                entity_type="brand",
                entity_id=request.brand_id,
                movement_type=MV_SETTLE,
                delta=0,
                receipt_id=receipt_id,
            )
            self.ledger.append_journal(
                conn,
                order_no=request.order_no,
                venue_id=request.venue_id,
                campaign_id=request.campaign_id,
                window_bucket=window_bucket,
                entity_type="shop",
                entity_id=request.shop_id,
                movement_type=MV_SETTLE,
                delta=0,
                receipt_id=receipt_id,
            )
            receipt = SeckillReceipt(
                receipt_id=receipt_id,
                order_no=request.order_no,
                request_fingerprint=str(order_row["request_fingerprint"]),
                venue_id=request.venue_id,
                campaign_id=request.campaign_id,
                window_bucket=window_bucket,
                brand_id=request.brand_id,
                shop_id=request.shop_id,
                sku_id=request.sku_id,
                quantity=request.quantity,
                state=ORDER_SETTLED,
                last_slot_flag=bool(reservation["last_slot_flag"]),
                last_slot_decision_id=decision_id,
                settled_brand_qty=settled_brand,
                settled_shop_qty=settled_shop,
                audit_digest=digest,
                created_at=utc_now_iso(),
            )
            self.ledger.insert_receipt(conn, receipt)
            self.ledger.update_order_state(
                conn,
                request.order_no,
                state=ORDER_SETTLED,
                receipt_id=receipt_id,
            )
        return {
            "state": ORDER_SETTLED,
            "receipt": receipt,
            "adjudication": adjudication,
            "fail_reason": None,
        }

    def _confirm_rejected(
        self,
        request: SeckillOrderRequest,
        window_bucket: str,
        reservation: dict[str, Any],
        *,
        adjudication: LastSlotAdjudication,
    ) -> dict[str, Any]:
        with self.store.transaction() as conn:
            self.ledger.insert_decision(
                conn,
                adjudication.to_dict(),
                order_no=request.order_no,
                venue_id=request.venue_id,
                campaign_id=request.campaign_id,
                window_bucket=window_bucket,
                brand_id=request.brand_id,
                shop_id=request.shop_id,
            )
            order_row = self.ledger.get_order_conn(conn, request.order_no)
            digest = build_receipt_digest(
                order_row,
                settled_brand_qty=0,
                settled_shop_qty=0,
                state=ORDER_REJECTED,
                last_slot_decision_id=adjudication.decision_id,
            )
            receipt_id = f"skr_{digest[:16]}"
            # Release the previously reserved quota; the slot stays empty (LEAVE_EMPTY).
            self.ledger.append_journal(
                conn,
                order_no=request.order_no,
                venue_id=request.venue_id,
                campaign_id=request.campaign_id,
                window_bucket=window_bucket,
                entity_type="brand",
                entity_id=request.brand_id,
                movement_type=MV_RELEASE,
                delta=-int(reservation["reserved_brand_qty"]),
                receipt_id=receipt_id,
            )
            self.ledger.append_journal(
                conn,
                order_no=request.order_no,
                venue_id=request.venue_id,
                campaign_id=request.campaign_id,
                window_bucket=window_bucket,
                entity_type="shop",
                entity_id=request.shop_id,
                movement_type=MV_RELEASE,
                delta=-int(reservation["reserved_shop_qty"]),
                receipt_id=receipt_id,
            )
            receipt = SeckillReceipt(
                receipt_id=receipt_id,
                order_no=request.order_no,
                request_fingerprint=str(order_row["request_fingerprint"]),
                venue_id=request.venue_id,
                campaign_id=request.campaign_id,
                window_bucket=window_bucket,
                brand_id=request.brand_id,
                shop_id=request.shop_id,
                sku_id=request.sku_id,
                quantity=request.quantity,
                state=ORDER_REJECTED,
                last_slot_flag=True,
                last_slot_decision_id=adjudication.decision_id,
                settled_brand_qty=0,
                settled_shop_qty=0,
                audit_digest=digest,
                created_at=utc_now_iso(),
            )
            self.ledger.insert_receipt(conn, receipt)
            self.ledger.update_order_state(
                conn,
                request.order_no,
                state=ORDER_REJECTED,
                reserved_brand_qty=0,
                reserved_shop_qty=0,
                receipt_id=receipt_id,
                fail_reason="last_slot_left_empty",
            )
        return {
            "state": ORDER_REJECTED,
            "receipt": receipt,
            "adjudication": adjudication,
            "fail_reason": "last_slot_left_empty",
        }

    def _confirm_failed(
        self,
        request: SeckillOrderRequest,
        window_bucket: str,
        reservation: dict[str, Any],
    ) -> dict[str, Any]:
        with self.store.transaction() as conn:
            order_row = self.ledger.get_order_conn(conn, request.order_no)
            digest = build_receipt_digest(
                order_row,
                settled_brand_qty=0,
                settled_shop_qty=0,
                state=ORDER_FAILED,
                last_slot_decision_id=None,
            )
            receipt_id = f"skr_{digest[:16]}"
            receipt = SeckillReceipt(
                receipt_id=receipt_id,
                order_no=request.order_no,
                request_fingerprint=str(order_row["request_fingerprint"]),
                venue_id=request.venue_id,
                campaign_id=request.campaign_id,
                window_bucket=window_bucket,
                brand_id=request.brand_id,
                shop_id=request.shop_id,
                sku_id=request.sku_id,
                quantity=request.quantity,
                state=ORDER_FAILED,
                last_slot_flag=False,
                last_slot_decision_id=None,
                settled_brand_qty=0,
                settled_shop_qty=0,
                audit_digest=digest,
                created_at=utc_now_iso(),
            )
            self.ledger.insert_receipt(conn, receipt)
            self.ledger.update_order_state(
                conn,
                request.order_no,
                state=ORDER_FAILED,
                receipt_id=receipt_id,
                fail_reason="quota_exhausted_at_reserve",
            )
        return {
            "state": ORDER_FAILED,
            "receipt": receipt,
            "adjudication": None,
            "fail_reason": "quota_exhausted_at_reserve",
        }

    # -------------------------------------------------------- idempotency -- #
    def _handle_existing_order(
        self,
        request: SeckillOrderRequest,
        fingerprint: str,
        existing: Any,
    ) -> SeckillSettlementResult:
        stored_fingerprint = str(existing["request_fingerprint"])
        if stored_fingerprint != fingerprint:
            raise IdempotencyConflictError(
                f"订单号 {request.order_no} 重试请求参数与首次请求不一致 "
                f"(stored={stored_fingerprint[:12]}..., incoming={fingerprint[:12]}...)，"
                "拒绝以同一单号承载不同业务内容。"
            )
        window_bucket = str(existing["window_bucket"])
        state = str(existing["state"])

        if state == ORDER_PROCESSING:
            # Parameter-identical retry of an in-flight order: resume rather than double-charge.
            return self.resume(request.order_no)

        receipt_row = self.ledger.get_receipt_by_order(request.order_no)
        receipt = hydrate_receipt(receipt_row, idempotent_replay=True) if receipt_row else None
        return self._build_result_from_row(
            existing,
            receipt=receipt,
            adjudication=self._load_adjudication(existing),
            waited_ms=0.0,
            idempotent_replay=True,
        )

    # -------------------------------------------------------------- helpers -- #
    def _build_last_slot_context(
        self,
        request: SeckillOrderRequest,
        window_bucket: str,
        reservation: dict[str, Any],
    ) -> LastSlotContext:
        bc = request.business_context
        queue_depth = int(bc.get("queue_depth", 0))
        inflight = int(
            bc.get(
                "inflight_requests",
                len(self.ledger.list_processing_orders(venue_id=request.venue_id)),
            )
        )
        minutes_left = int(bc.get("minutes_left_in_bucket", self._minutes_left(request.now_iso)))
        remaining_brand = reservation.get("remaining_before_brand")
        remaining_shop = reservation.get("remaining_before_shop")
        if remaining_brand is None:
            with self.store.read_session() as conn:
                plan = self.ledger.get_plan(
                    conn,
                    request.venue_id,
                    request.campaign_id,
                    window_bucket,
                    request.brand_id,
                    request.shop_id,
                )
                brand_consumed = self.ledger.consumed_balance(
                    conn,
                    request.venue_id,
                    request.campaign_id,
                    window_bucket,
                    "brand",
                    request.brand_id,
                )
                shop_consumed = self.ledger.consumed_balance(
                    conn,
                    request.venue_id,
                    request.campaign_id,
                    window_bucket,
                    "shop",
                    request.shop_id,
                )
                remaining_brand = int(plan["brand_capacity"]) - brand_consumed
                remaining_shop = int(plan["shop_capacity"]) - shop_consumed
        return LastSlotContext(
            venue_id=request.venue_id,
            campaign_id=request.campaign_id,
            window_bucket=window_bucket,
            brand_id=request.brand_id,
            shop_id=request.shop_id,
            remaining_before_brand=int(remaining_brand),
            remaining_before_shop=int(remaining_shop),
            requested_qty=request.quantity,
            is_last_brand_slot=bool(reservation["last_slot_flag"]),
            queue_depth=queue_depth,
            inflight_requests=inflight,
            minutes_left_in_bucket=minutes_left,
            contention=queue_depth > 0 or inflight > 1,
        )

    def _minutes_left(self, now_iso: str) -> int:
        dt = parse_utc_iso(now_iso)
        bucket_end = dt.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        return max(0, int((bucket_end - dt).total_seconds() // 60))

    def _resolve_capacity(self, explicit: int | None, default: int) -> int:
        value = default if explicit is None else int(explicit)
        if value < 1:
            raise ValueError("capacity must be >= 1")
        return value

    def _request_from_row(self, row: Any) -> SeckillOrderRequest:
        payload = json.loads(str(row["request_payload_json"]))
        return SeckillOrderRequest(
            order_no=str(row["order_no"]),
            venue_id=str(row["venue_id"]),
            campaign_id=str(row["campaign_id"]),
            now_iso=payload["now_iso"],
            brand_id=str(row["brand_id"]),
            shop_id=str(row["shop_id"]),
            sku_id=str(row["sku_id"]),
            quantity=int(row["quantity"]),
            business_context=dict(payload.get("business_context") or {}),
        )

    def _load_adjudication(self, order_row: Any) -> LastSlotAdjudication | None:
        decision_id = order_row["last_slot_decision_id"] if "last_slot_decision_id" in order_row.keys() else None
        if not decision_id:
            return None
        for item in self.list_decisions(limit=200):
            if item["decision_id"] == decision_id:
                context = LastSlotContext(
                    venue_id=item["venue_id"],
                    campaign_id=item["campaign_id"],
                    window_bucket=item["window_bucket"],
                    brand_id=item["brand_id"],
                    shop_id=item["shop_id"],
                    remaining_before_brand=item["remaining_before_brand"],
                    remaining_before_shop=item["remaining_before_shop"],
                    requested_qty=item["requested_qty"],
                    is_last_brand_slot=True,
                    queue_depth=int(item["metrics"]["queue_depth"]),
                    inflight_requests=int(item["metrics"]["inflight_requests"]),
                    minutes_left_in_bucket=int(item["metrics"]["minutes_left_in_bucket"]),
                    contention=bool(item["contended"]),
                )
                return LastSlotAdjudication(
                    decision_id=item["decision_id"],
                    policy_mode=item["policy_mode"],
                    chosen_side=item["chosen_side"],
                    rule_id=item["rule_id"],
                    rationale=item["rationale"],
                    context=context,
                )
        return None

    def _build_result(
        self,
        request: SeckillOrderRequest,
        window_bucket: str,
        *,
        state: str,
        receipt: SeckillReceipt | None,
        adjudication: LastSlotAdjudication | None,
        waited_ms: float,
        idempotent_replay: bool,
        fail_reason: str | None,
    ) -> SeckillSettlementResult:
        with self.store.read_session() as conn:
            plan = self.ledger.get_plan(
                conn,
                request.venue_id,
                request.campaign_id,
                window_bucket,
                request.brand_id,
                request.shop_id,
            )
            brand_consumed = self.ledger.consumed_balance(
                conn,
                request.venue_id,
                request.campaign_id,
                window_bucket,
                "brand",
                request.brand_id,
            )
            shop_consumed = self.ledger.consumed_balance(
                conn,
                request.venue_id,
                request.campaign_id,
                window_bucket,
                "shop",
                request.shop_id,
            )
        return SeckillSettlementResult(
            receipt=receipt,
            state=state,
            order_no=request.order_no,
            brand_remaining=int(plan["brand_capacity"]) - brand_consumed,
            shop_remaining=int(plan["shop_capacity"]) - shop_consumed,
            brand_capacity=int(plan["brand_capacity"]),
            shop_capacity=int(plan["shop_capacity"]),
            last_slot_adjudication=adjudication,
            waited_ms=waited_ms,
            idempotent_replay=idempotent_replay,
            fail_reason=fail_reason,
        )

    def _build_result_from_row(
        self,
        order_row: Any,
        *,
        receipt: SeckillReceipt | None,
        adjudication: LastSlotAdjudication | None,
        waited_ms: float,
        idempotent_replay: bool,
    ) -> SeckillSettlementResult:
        request = self._request_from_row(order_row)
        return self._build_result(
            request,
            str(order_row["window_bucket"]),
            state=str(order_row["state"]),
            receipt=receipt,
            adjudication=adjudication,
            waited_ms=waited_ms,
            idempotent_replay=idempotent_replay,
            fail_reason=order_row["fail_reason"],
        )
