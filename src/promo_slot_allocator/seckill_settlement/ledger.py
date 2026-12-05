"""Transactional SQLite WAL ledger for M8 seckill orders, quota journal and receipts.

所有写操作都在 ``BEGIN IMMEDIATE`` 事务内完成，SQLite 文件锁将同库并发写串行化，
从而保证同品牌本小时末位争抢时品牌/店铺额度绝不超发。
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from typing import Any

from promo_slot_allocator.brand_freq_capper.policy_cap_registry import compute_window_bucket
from promo_slot_allocator.core.promo_store import PromoSQLiteStore
from promo_slot_allocator.seckill_settlement.contracts import (
    ORDER_PROCESSING,
    SeckillReceipt,
)

# Quota journal movement types (double-entry style, every delta is paired with an order).
MV_RESERVE = "RESERVE"
MV_SETTLE = "SETTLE"
MV_RELEASE = "RELEASE"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SeckillSettlementLedger:
    """Low-level persistence operations for seckill freq-cap settlement."""

    def __init__(self, store: PromoSQLiteStore, *, bucket_hours: int = 1) -> None:
        self.store = store
        self.bucket_hours = max(1, int(bucket_hours))

    def bucket_for(self, now_iso: str) -> str:
        return compute_window_bucket(now_iso, self.bucket_hours)

    # ------------------------------------------------------------ plans -- #
    def ensure_hourly_plan(
        self,
        *,
        venue_id: str,
        campaign_id: str,
        window_bucket: str,
        brand_id: str,
        shop_id: str,
        brand_capacity: int,
        shop_capacity: int,
    ) -> None:
        ts = utc_now_iso()
        with self.store.transaction() as conn:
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
                    venue_id,
                    campaign_id,
                    window_bucket,
                    brand_id,
                    shop_id,
                    int(brand_capacity),
                    int(shop_capacity),
                    ts,
                ),
            )

    def get_plan(
        self,
        conn: sqlite3.Connection,
        venue_id: str,
        campaign_id: str,
        window_bucket: str,
        brand_id: str,
        shop_id: str,
    ) -> sqlite3.Row | None:
        return conn.execute(
            """
            SELECT * FROM seckill_hourly_plans
            WHERE venue_id = ? AND campaign_id = ? AND window_bucket = ?
              AND brand_id = ? AND shop_id = ?
            """,
            (venue_id, campaign_id, window_bucket, brand_id, shop_id),
        ).fetchone()

    # ----------------------------------------------------------- orders -- #
    def get_order(self, order_no: str) -> sqlite3.Row | None:
        with self.store.read_session() as conn:
            return conn.execute(
                "SELECT * FROM seckill_order_entries WHERE order_no = ?",
                (order_no,),
            ).fetchone()

    def get_order_conn(
        self, conn: sqlite3.Connection, order_no: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM seckill_order_entries WHERE order_no = ?",
            (order_no,),
        ).fetchone()

    def insert_order(
        self,
        conn: sqlite3.Connection,
        *,
        order_no: str,
        request_fingerprint: str,
        venue_id: str,
        campaign_id: str,
        window_bucket: str,
        brand_id: str,
        shop_id: str,
        sku_id: str,
        quantity: int,
        request_payload_json: str,
    ) -> None:
        ts = utc_now_iso()
        conn.execute(
            """
            INSERT INTO seckill_order_entries (
                order_no, request_fingerprint, venue_id, campaign_id, window_bucket,
                brand_id, shop_id, sku_id, quantity, state,
                reserved_brand_qty, reserved_shop_qty, last_slot_flag,
                receipt_id, fail_reason, request_payload_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, NULL, NULL, ?, ?, ?)
            """,
            (
                order_no,
                request_fingerprint,
                venue_id,
                campaign_id,
                window_bucket,
                brand_id,
                shop_id,
                sku_id,
                quantity,
                ORDER_PROCESSING,
                request_payload_json,
                ts,
                ts,
            ),
        )

    def update_order_state(
        self,
        conn: sqlite3.Connection,
        order_no: str,
        *,
        state: str,
        reserved_brand_qty: int | None = None,
        reserved_shop_qty: int | None = None,
        last_slot_flag: bool | None = None,
        receipt_id: str | None = None,
        fail_reason: str | None = None,
    ) -> None:
        current = self.get_order_conn(conn, order_no)
        if current is None:
            raise RuntimeError(f"order {order_no} vanished inside transaction")
        conn.execute(
            """
            UPDATE seckill_order_entries
            SET state = ?,
                reserved_brand_qty = ?,
                reserved_shop_qty = ?,
                last_slot_flag = ?,
                receipt_id = COALESCE(?, receipt_id),
                fail_reason = ?,
                updated_at = ?
            WHERE order_no = ?
            """,
            (
                state,
                int(current["reserved_brand_qty"])
                if reserved_brand_qty is None
                else int(reserved_brand_qty),
                int(current["reserved_shop_qty"])
                if reserved_shop_qty is None
                else int(reserved_shop_qty),
                int(current["last_slot_flag"])
                if last_slot_flag is None
                else int(bool(last_slot_flag)),
                receipt_id,
                fail_reason,
                utc_now_iso(),
                order_no,
            ),
        )

    # ---------------------------------------------------------- journal -- #
    def append_journal(
        self,
        conn: sqlite3.Connection,
        *,
        order_no: str,
        venue_id: str,
        campaign_id: str,
        window_bucket: str,
        entity_type: str,
        entity_id: str,
        movement_type: str,
        delta: int,
        receipt_id: str | None = None,
    ) -> int:
        """Append a quota movement and return the running consumed balance after it."""
        row = conn.execute(
            """
            SELECT COALESCE(SUM(delta), 0) AS consumed
            FROM seckill_quota_journal
            WHERE venue_id = ? AND campaign_id = ? AND window_bucket = ?
              AND entity_type = ? AND entity_id = ?
            """,
            (venue_id, campaign_id, window_bucket, entity_type, entity_id),
        ).fetchone()
        balance_after = int(row["consumed"]) + int(delta)
        conn.execute(
            """
            INSERT INTO seckill_quota_journal (
                order_no, venue_id, campaign_id, window_bucket, entity_type,
                entity_id, movement_type, delta, balance_after, receipt_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_no,
                venue_id,
                campaign_id,
                window_bucket,
                entity_type,
                entity_id,
                movement_type,
                int(delta),
                balance_after,
                receipt_id,
                utc_now_iso(),
            ),
        )
        return balance_after

    def consumed_balance(
        self,
        conn: sqlite3.Connection,
        venue_id: str,
        campaign_id: str,
        window_bucket: str,
        entity_type: str,
        entity_id: str,
    ) -> int:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(delta), 0) AS consumed
            FROM seckill_quota_journal
            WHERE venue_id = ? AND campaign_id = ? AND window_bucket = ?
              AND entity_type = ? AND entity_id = ?
            """,
            (venue_id, campaign_id, window_bucket, entity_type, entity_id),
        ).fetchone()
        return int(row["consumed"])

    def list_journal_for_order(self, order_no: str) -> list[sqlite3.Row]:
        with self.store.read_session() as conn:
            return conn.execute(
                "SELECT * FROM seckill_quota_journal WHERE order_no = ? ORDER BY id ASC",
                (order_no,),
            ).fetchall()

    # ----------------------------------------------------- decisions/receipts -- #
    def insert_decision(
        self,
        conn: sqlite3.Connection,
        adjudication_dict: dict[str, Any],
        *,
        order_no: str,
        venue_id: str,
        campaign_id: str,
        window_bucket: str,
        brand_id: str,
        shop_id: str,
    ) -> None:
        ctx = adjudication_dict["context"]
        conn.execute(
            """
            INSERT INTO last_slot_decisions (
                decision_id, venue_id, campaign_id, window_bucket, brand_id, shop_id,
                order_no, remaining_before_brand, remaining_before_shop, requested_qty,
                contended, policy_mode, chosen_side, rule_id, metrics_json,
                rationale, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                adjudication_dict["decision_id"],
                venue_id,
                campaign_id,
                window_bucket,
                brand_id,
                shop_id,
                order_no,
                int(ctx["remaining_before_brand"]),
                int(ctx["remaining_before_shop"]),
                int(ctx["requested_qty"]),
                int(bool(ctx["contention"])),
                adjudication_dict["policy_mode"],
                adjudication_dict["chosen_side"],
                adjudication_dict["rule_id"],
                json.dumps(ctx, sort_keys=True, ensure_ascii=False),
                adjudication_dict["rationale"],
                utc_now_iso(),
            ),
        )

    def insert_receipt(self, conn: sqlite3.Connection, receipt: SeckillReceipt) -> None:
        conn.execute(
            """
            INSERT INTO seckill_receipts (
                receipt_id, order_no, request_fingerprint, venue_id, campaign_id,
                window_bucket, brand_id, shop_id, sku_id, quantity, state,
                last_slot_flag, last_slot_decision_id, settled_brand_qty,
                settled_shop_qty, audit_digest, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                receipt.receipt_id,
                receipt.order_no,
                receipt.request_fingerprint,
                receipt.venue_id,
                receipt.campaign_id,
                receipt.window_bucket,
                receipt.brand_id,
                receipt.shop_id,
                receipt.sku_id,
                receipt.quantity,
                receipt.state,
                int(receipt.last_slot_flag),
                receipt.last_slot_decision_id,
                receipt.settled_brand_qty,
                receipt.settled_shop_qty,
                receipt.audit_digest,
                json.dumps(receipt.to_dict(), sort_keys=True, ensure_ascii=False),
                receipt.created_at,
            ),
        )

    def get_receipt_by_order(self, order_no: str) -> sqlite3.Row | None:
        with self.store.read_session() as conn:
            return conn.execute(
                "SELECT * FROM seckill_receipts WHERE order_no = ?",
                (order_no,),
            ).fetchone()

    def list_decisions(
        self,
        *,
        venue_id: str | None = None,
        window_bucket: str | None = None,
        brand_id: str | None = None,
        limit: int = 50,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if venue_id:
            clauses.append("venue_id = ?")
            params.append(venue_id)
        if window_bucket:
            clauses.append("window_bucket = ?")
            params.append(window_bucket)
        if brand_id:
            clauses.append("brand_id = ?")
            params.append(brand_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(200, int(limit))))
        with self.store.read_session() as conn:
            return conn.execute(
                f"SELECT * FROM last_slot_decisions {where} "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                tuple(params),
            ).fetchall()

    def list_processing_orders(
        self,
        *,
        venue_id: str | None = None,
        campaign_id: str | None = None,
        window_bucket: str | None = None,
    ) -> list[sqlite3.Row]:
        clauses = ["state = ?"]
        params: list[Any] = [ORDER_PROCESSING]
        if venue_id:
            clauses.append("venue_id = ?")
            params.append(venue_id)
        if campaign_id:
            clauses.append("campaign_id = ?")
            params.append(campaign_id)
        if window_bucket:
            clauses.append("window_bucket = ?")
            params.append(window_bucket)
        with self.store.read_session() as conn:
            return conn.execute(
                f"SELECT * FROM seckill_order_entries "
                f"WHERE {' AND '.join(clauses)} ORDER BY rowid ASC",
                tuple(params),
            ).fetchall()

    def list_scopes(self) -> list[sqlite3.Row]:
        with self.store.read_session() as conn:
            return conn.execute(
                """
                SELECT DISTINCT venue_id, campaign_id, window_bucket, brand_id, shop_id
                FROM seckill_hourly_plans
                ORDER BY window_bucket ASC, brand_id ASC
                """
            ).fetchall()

    def list_orders_in_scope(
        self,
        venue_id: str,
        campaign_id: str,
        window_bucket: str,
        brand_id: str,
        shop_id: str,
    ) -> list[sqlite3.Row]:
        with self.store.read_session() as conn:
            return conn.execute(
                """
                SELECT * FROM seckill_order_entries
                WHERE venue_id = ? AND campaign_id = ? AND window_bucket = ?
                  AND brand_id = ? AND shop_id = ?
                ORDER BY rowid ASC
                """,
                (venue_id, campaign_id, window_bucket, brand_id, shop_id),
            ).fetchall()


def build_receipt_digest(
    order_row: sqlite3.Row | dict[str, Any],
    *,
    settled_brand_qty: int,
    settled_shop_qty: int,
    state: str,
    last_slot_decision_id: str | None,
) -> str:
    """Canonical audit digest binding an order to its settled quota footprint."""
    canonical = {
        "order_no": _col(order_row, "order_no"),
        "request_fingerprint": _col(order_row, "request_fingerprint"),
        "venue_id": _col(order_row, "venue_id"),
        "campaign_id": _col(order_row, "campaign_id"),
        "window_bucket": _col(order_row, "window_bucket"),
        "brand_id": _col(order_row, "brand_id"),
        "shop_id": _col(order_row, "shop_id"),
        "sku_id": _col(order_row, "sku_id"),
        "quantity": int(_col(order_row, "quantity")),
        "state": state,
        "settled_brand_qty": int(settled_brand_qty),
        "settled_shop_qty": int(settled_shop_qty),
        "last_slot_decision_id": last_slot_decision_id,
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _col(row: sqlite3.Row | dict[str, Any], key: str) -> Any:
    if isinstance(row, sqlite3.Row):
        return row[key]
    return row[key]


def hydrate_receipt(row: sqlite3.Row, *, idempotent_replay: bool = False) -> SeckillReceipt:
    return SeckillReceipt(
        receipt_id=str(row["receipt_id"]),
        order_no=str(row["order_no"]),
        request_fingerprint=str(row["request_fingerprint"]),
        venue_id=str(row["venue_id"]),
        campaign_id=str(row["campaign_id"]),
        window_bucket=str(row["window_bucket"]),
        brand_id=str(row["brand_id"]),
        shop_id=str(row["shop_id"]),
        sku_id=str(row["sku_id"]),
        quantity=int(row["quantity"]),
        state=str(row["state"]),
        last_slot_flag=bool(row["last_slot_flag"]),
        last_slot_decision_id=row["last_slot_decision_id"],
        settled_brand_qty=int(row["settled_brand_qty"]),
        settled_shop_qty=int(row["settled_shop_qty"]),
        audit_digest=str(row["audit_digest"]),
        created_at=str(row["created_at"]),
        idempotent_replay=idempotent_replay,
    )
