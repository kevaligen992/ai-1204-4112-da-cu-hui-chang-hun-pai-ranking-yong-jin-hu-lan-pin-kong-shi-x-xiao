"""Unit & concurrency tests for M8 seckill last-slot adjudication and freq-cap settlement.

覆盖用户诉求：
1. 并发秒杀争抢同一品牌本小时末位，品牌/店铺绝不超发，结果可复核；
2. 末位等待确认 vs 末位留空两侧的延迟/成交取舍及留痕；
3. 同一单号重试改内容可识别（409 语义），参数一致重试不重复扣减；
4. 分配中途失败（预留后、回执前崩溃）重新发起可恢复，额度与回执严格对上。
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import time
import unittest

from promo_slot_allocator.core.promo_store import (
    IdempotencyConflictError,
    PromoSQLiteStore,
)
from promo_slot_allocator.seckill_settlement.adjudication import (
    LastSlotAdjudicator,
    RULE_CONGESTION,
    RULE_DEFAULT_HOLD,
    RULE_DEEP_QUEUE,
    RULE_FORCED_WAIT,
)
from promo_slot_allocator.seckill_settlement.contracts import (
    MODE_AUTO,
    MODE_LEAVE_EMPTY,
    MODE_WAIT_CONFIRM,
    ORDER_FAILED,
    ORDER_PROCESSING,
    ORDER_REJECTED,
    ORDER_SETTLED,
    SIDE_HOLD_LAST_SLOT,
    SIDE_LEAVE_EMPTY,
    LastSlotContext,
    SeckillOrderRequest,
    compute_request_fingerprint,
)
from promo_slot_allocator.seckill_settlement.service import SeckillSettlementService

NOW = "2026-11-11T22:40:00+00:00"
BUCKET = "2026-11-11T22"


def _base_order(**overrides: object) -> dict:
    payload = {
        "order_no": "SK-0001",
        "venue_id": "double11_main_hall",
        "campaign_id": "cmp_2026_d11_peak",
        "now_iso": NOW,
        "brand_id": "BR-AURA",
        "shop_id": "SH-AURA-01",
        "sku_id": "SKU-1001",
        "quantity": 1,
    }
    payload.update(overrides)
    return payload


def _context(**overrides: int) -> LastSlotContext:
    defaults = {
        "venue_id": "v",
        "campaign_id": "c",
        "window_bucket": BUCKET,
        "brand_id": "B",
        "shop_id": "S",
        "remaining_before_brand": 1,
        "remaining_before_shop": 2,
        "requested_qty": 1,
        "is_last_brand_slot": True,
        "queue_depth": 0,
        "inflight_requests": 0,
        "minutes_left_in_bucket": 20,
        "contention": False,
    }
    defaults.update(overrides)
    return LastSlotContext(**defaults)  # type: ignore[arg-type]


class TestLastSlotAdjudicator(unittest.TestCase):
    def setUp(self) -> None:
        self.adjudicator = LastSlotAdjudicator()

    def test_manual_modes_are_deterministic(self) -> None:
        ctx = _context(queue_depth=20, inflight_requests=20)
        wait = self.adjudicator.adjudicate(
            ctx, order_no="O1", requested_mode=MODE_WAIT_CONFIRM
        )
        leave = self.adjudicator.adjudicate(
            ctx, order_no="O2", requested_mode=MODE_LEAVE_EMPTY
        )
        self.assertEqual(wait.chosen_side, SIDE_HOLD_LAST_SLOT)
        self.assertEqual(leave.chosen_side, SIDE_LEAVE_EMPTY)
        # Deterministic ids reproduce for identical inputs incl. order_no.
        wait_again = self.adjudicator.adjudicate(
            ctx, order_no="O1", requested_mode=MODE_WAIT_CONFIRM
        )
        self.assertEqual(wait.decision_id, wait_again.decision_id)
        # Distinct orders never collide even under identical metrics.
        self.assertNotEqual(wait.decision_id, leave.decision_id)

    def test_auto_rules_prioritize_closing_bucket_then_congestion_then_queue(self) -> None:
        closing = self.adjudicator.adjudicate(
            _context(queue_depth=20, inflight_requests=20, minutes_left_in_bucket=2),
            order_no="O1",
            requested_mode=MODE_AUTO,
        )
        self.assertEqual((closing.rule_id, closing.chosen_side), (RULE_FORCED_WAIT, SIDE_HOLD_LAST_SLOT))

        congestion = self.adjudicator.adjudicate(
            _context(queue_depth=10, inflight_requests=20, minutes_left_in_bucket=20),
            order_no="O2",
            requested_mode=MODE_AUTO,
        )
        self.assertEqual((congestion.rule_id, congestion.chosen_side), (RULE_CONGESTION, SIDE_LEAVE_EMPTY))

        deep_queue = self.adjudicator.adjudicate(
            _context(queue_depth=20, inflight_requests=1, minutes_left_in_bucket=20),
            order_no="O3",
            requested_mode=MODE_AUTO,
        )
        self.assertEqual((deep_queue.rule_id, deep_queue.chosen_side), (RULE_DEEP_QUEUE, SIDE_LEAVE_EMPTY))

        quiet = self.adjudicator.adjudicate(
            _context(queue_depth=1, inflight_requests=2, minutes_left_in_bucket=20),
            order_no="O4",
            requested_mode=MODE_AUTO,
        )
        self.assertEqual((quiet.rule_id, quiet.chosen_side), (RULE_DEFAULT_HOLD, SIDE_HOLD_LAST_SLOT))


class TestRequestFingerprint(unittest.TestCase):
    def test_fingerprint_ignores_order_no_but_captures_business_fields(self) -> None:
        payload_a = _base_order()
        payload_b = _base_order(order_no="SK-0002")
        # Different order number, identical business content -> identical fingerprint.
        self.assertEqual(
            compute_request_fingerprint(
                SeckillOrderRequest.from_dict(payload_a).fingerprint_input()
            ),
            compute_request_fingerprint(
                SeckillOrderRequest.from_dict(payload_b).fingerprint_input()
            ),
        )
        changed = _base_order(sku_id="SKU-9999")
        self.assertNotEqual(
            compute_request_fingerprint(
                SeckillOrderRequest.from_dict(payload_a).fingerprint_input()
            ),
            compute_request_fingerprint(
                SeckillOrderRequest.from_dict(changed).fingerprint_input()
            ),
        )


class TestSeckillSettlementService(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_seckill_")
        self.db_path = Path(self._tmp.name) / "seckill.sqlite3"
        self.store = PromoSQLiteStore(self.db_path)
        self.service = SeckillSettlementService(
            self.store,
            config={
                "seckill_settlement": {
                    "brand_hourly_capacity": 1,
                    "shop_hourly_capacity": 2,
                }
            },
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wait_confirm_holds_last_slot_and_persists_auditable_decision(self) -> None:
        result = self.service.settle(
            _base_order(policy_mode=MODE_WAIT_CONFIRM),
            brand_capacity=1,
            shop_capacity=2,
        )
        self.assertEqual(result.state, ORDER_SETTLED)
        self.assertEqual(result.brand_remaining, 0)
        self.assertEqual(result.shop_remaining, 1)
        self.assertIsNotNone(result.receipt)
        adjudication = result.last_slot_adjudication
        self.assertIsNotNone(adjudication)
        self.assertEqual(adjudication.chosen_side, SIDE_HOLD_LAST_SLOT)
        decisions = self.service.list_decisions(brand_id="BR-AURA")
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["decision_id"], adjudication.decision_id)
        self.assertEqual(decisions[0]["remaining_before_brand"], 1)

    def test_leave_EMPTY_releases_quota_and_keeps_slot_sellable_later(self) -> None:
        result = self.service.settle(
            _base_order(
                order_no="SK-LEAVE",
                policy_mode=MODE_LEAVE_EMPTY,
                business_context={"queue_depth": 20, "inflight_requests": 20},
            )
        )
        self.assertEqual(result.state, ORDER_REJECTED)
        self.assertEqual(result.fail_reason, "last_slot_left_empty")
        # Reserved quota must be fully released: capacity available again.
        self.assertEqual(result.brand_remaining, 1)
        self.assertEqual(result.shop_remaining, 2)
        self.assertEqual(result.receipt.state, ORDER_REJECTED)
        self.assertEqual(result.receipt.settled_brand_qty, 0)

    def test_same_order_same_params_replay_does_not_double_deduct(self) -> None:
        first = self.service.settle(_base_order(policy_mode=MODE_WAIT_CONFIRM))
        second = self.service.settle(_base_order(policy_mode=MODE_WAIT_CONFIRM))
        self.assertTrue(second.idempotent_replay)
        self.assertEqual(first.receipt.receipt_id, second.receipt.receipt_id)
        self.assertEqual(first.brand_remaining, second.brand_remaining)
        self.assertEqual(second.brand_remaining, 0)
        journal = self.service.ledger.list_journal_for_order("SK-0001")
        reserve_rows = [row for row in journal if row["movement_type"] == "RESERVE"]
        self.assertEqual(len(reserve_rows), 2)  # brand + shop, once only

    def test_same_order_changed_content_is_rejected(self) -> None:
        self.service.settle(_base_order(policy_mode=MODE_WAIT_CONFIRM))
        with self.assertRaises(IdempotencyConflictError) as ctx:
            self.service.settle(
                _base_order(policy_mode=MODE_WAIT_CONFIRM, sku_id="SKU-CHANGED")
            )
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_CONTENT_MISMATCH")
        # The conflicting retry must not have consumed any extra quota.
        report = self.service.reconcile()
        self.assertEqual(report.journal_balances[f"{BUCKET}|BR-AURA|SH-AURA-01|brand"], 1)

    def test_quota_exhaustion_fails_fast_with_receipt_and_no_negative_balance(self) -> None:
        self.service.settle(_base_order(order_no="SK-WIN", policy_mode=MODE_WAIT_CONFIRM))
        loser = self.service.settle(_base_order(order_no="SK-LOSER"))
        self.assertEqual(loser.state, ORDER_FAILED)
        self.assertEqual(loser.fail_reason, "quota_exhausted_at_reserve")
        self.assertIsNotNone(loser.receipt)
        self.assertEqual(loser.receipt.settled_brand_qty, 0)
        self.assertEqual(loser.brand_remaining, 0)
        report = self.service.reconcile()
        self.assertTrue(report.balanced)
        self.assertEqual(report.negative_balance_events, ())

    def test_crash_after_reserve_resume_repairs_quota_and_receipt(self) -> None:
        crashed: list[str] = []

        def crash_hook(order_no: str, context: dict) -> None:
            crashed.append(order_no)
            raise RuntimeError("simulated process crash after reserve commit")

        crashing = SeckillSettlementService(
            self.store,
            config={"seckill_settlement": {"brand_hourly_capacity": 1, "shop_hourly_capacity": 2}},
            crash_after_reserve_hook=crash_hook,
        )
        with self.assertRaises(RuntimeError):
            crashing.settle(_base_order(policy_mode=MODE_WAIT_CONFIRM))
        self.assertEqual(crashed, ["SK-0001"])

        # Before recovery: quota consumed by reservation but no terminal receipt.
        stuck_report = self.service.reconcile()
        self.assertFalse(stuck_report.balanced)
        self.assertEqual(stuck_report.processing_orders, ("SK-0001",))

        # A brand-new service over the same DB file models a process restart.
        restarted_store = PromoSQLiteStore(self.db_path)
        restarted = SeckillSettlementService(
            restarted_store,
            config={"seckill_settlement": {"brand_hourly_capacity": 1, "shop_hourly_capacity": 2}},
        )
        recovered = restarted.recover_pending()
        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0].state, ORDER_SETTLED)
        self.assertIsNotNone(recovered[0].receipt)

        final_report = restarted.reconcile()
        self.assertTrue(final_report.balanced)
        self.assertEqual(final_report.processing_orders, ())
        # Same-parameter retry after recovery stays idempotent (no second deduction).
        replay = restarted.settle(_base_order(policy_mode=MODE_WAIT_CONFIRM))
        self.assertTrue(replay.idempotent_replay)
        self.assertEqual(replay.brand_remaining, 0)

    def test_reconcile_detects_receiptless_settled_order(self) -> None:
        result = self.service.settle(_base_order(policy_mode=MODE_WAIT_CONFIRM))
        self.assertEqual(result.state, ORDER_SETTLED)
        # Tamper with the ledger to simulate a missing receipt and prove the check catches it.
        with self.store.transaction() as conn:
            conn.execute("DELETE FROM seckill_receipts WHERE order_no = ?", ("SK-0001",))
        report = self.service.reconcile()
        self.assertFalse(report.balanced)
        self.assertIn("SK-0001", report.receiptless_settled_orders)

    def test_hourly_capacity_is_immutable_after_first_registration(self) -> None:
        first = self.service.settle(
            _base_order(order_no="SK-CAP-1", policy_mode=MODE_WAIT_CONFIRM),
            brand_capacity=2,
            shop_capacity=3,
        )
        self.assertEqual((first.brand_capacity, first.shop_capacity), (2, 3))
        # A later call attempting smaller capacities must not rewrite the live ledger.
        second = self.service.settle(
            _base_order(order_no="SK-CAP-2"),
            brand_capacity=1,
            shop_capacity=1,
        )
        self.assertEqual((second.brand_capacity, second.shop_capacity), (2, 3))


class TestConcurrentLastSlotContention(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_seckill_conc_")
        self.db_path = Path(self._tmp.name) / "concurrent.sqlite3"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_contention(self, mode: str, threads_count: int, wait_delay: float) -> dict:
        store = PromoSQLiteStore(self.db_path)
        barrier = threading.Barrier(threads_count)

        def wait_hook(order_no: str, ctx: dict) -> None:
            time.sleep(wait_delay)

        service = SeckillSettlementService(
            store,
            config={"seckill_settlement": {"brand_hourly_capacity": 1, "shop_hourly_capacity": threads_count}},
            wait_confirm_hook=wait_hook,
        )
        outcomes: list[tuple[str, float]] = []
        errors: list[str] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            barrier.wait()
            payload = _base_order(
                order_no=f"SK-C{idx:03d}",
                sku_id=f"SKU-{idx}",
                policy_mode=mode,
                business_context={"queue_depth": 20, "inflight_requests": 20},
            )
            started = time.perf_counter()
            try:
                result = service.settle(payload)
                elapsed = (time.perf_counter() - started) * 1000.0
                with lock:
                    outcomes.append((result.state, elapsed))
            except Exception as exc:  # pragma: no cover - failure path
                with lock:
                    errors.append(repr(exc))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(threads_count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        states = [state for state, _ in outcomes]
        latencies = [elapsed for _, elapsed in outcomes]
        report = service.reconcile()
        return {
            "states": states,
            "errors": errors,
            "max_latency_ms": max(latencies),
            "report": report,
            "decisions": service.list_decisions(),
            "service": service,
        }

    def test_wait_confirm_never_over_issues_brand_capacity_under_race(self) -> None:
        outcome = self._run_contention(MODE_WAIT_CONFIRM, threads_count=8, wait_delay=0.02)
        self.assertEqual(outcome["errors"], [])
        self.assertEqual(outcome["states"].count(ORDER_SETTLED), 1)
        self.assertEqual(outcome["states"].count(ORDER_FAILED), 7)
        self.assertTrue(outcome["report"].balanced)
        self.assertEqual(
            outcome["report"].journal_balances[f"{BUCKET}|BR-AURA|SH-AURA-01|brand"], 1
        )

    def test_leave_empty_never_over_issues_and_records_each_adjudication(self) -> None:
        outcome = self._run_contention(MODE_LEAVE_EMPTY, threads_count=8, wait_delay=0.0)
        self.assertEqual(outcome["errors"], [])
        # Write-lock serialization makes every contender observe the last remaining slot
        # and leave it empty: no order settles, yet every rejection is fully adjudicated.
        self.assertEqual(outcome["states"].count(ORDER_SETTLED), 0)
        self.assertGreaterEqual(outcome["states"].count(ORDER_REJECTED), 1)
        self.assertTrue(outcome["report"].balanced)
        self.assertEqual(
            outcome["report"].journal_balances[f"{BUCKET}|BR-AURA|SH-AURA-01|brand"], 0
        )
        decision_ids = [item["decision_id"] for item in outcome["decisions"]]
        self.assertEqual(len(decision_ids), len(set(decision_ids)))

    def test_wait_confirm_trades_peak_latency_for_protection(self) -> None:
        wait_outcome = self._run_contention(MODE_WAIT_CONFIRM, threads_count=6, wait_delay=0.05)
        # Fresh DB per mode to keep buckets independent.
        self.db_path.unlink()
        for suffix in ("-wal", "-shm"):
            sidecar = self.db_path.with_name(self.db_path.name + suffix)
            if sidecar.exists():
                sidecar.unlink()
        leave_outcome = self._run_contention(MODE_LEAVE_EMPTY, threads_count=6, wait_delay=0.0)
        # WAIT_CONFIRM winner blocks on the confirmation hook and is observably slower.
        self.assertGreater(wait_outcome["max_latency_ms"], leave_outcome["max_latency_ms"])
        self.assertTrue(wait_outcome["report"].balanced)
        self.assertTrue(leave_outcome["report"].balanced)


if __name__ == "__main__":
    unittest.main()
