"""SQLite WAL transactional receipt ledger with idempotency and audit digests."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any

from promo_slot_allocator.core.promo_store import (
    PromoSQLiteStore,
    ReceiptNotFoundError,
    atomic_write_json,
)
from promo_slot_allocator.margin_floor_guard.contracts import GuardVerdict
from promo_slot_allocator.promo_receipt_store.contracts import (
    AllocationReceipt,
    GuardBlockRecord,
    LedgerSummary,
    ReceiptQueryFilter,
)
from promo_slot_allocator.slot_constraint_solver.contracts import (
    AllocatedSlotItem,
    QuotaAllocationPlan,
)


def compute_receipt_digest(
    plan: QuotaAllocationPlan,
    guard_blocks: list[GuardBlockRecord],
) -> str:
    """Compute canonical SHA-256 audit digest over policy, slots, and margin blocks."""
    canonical = {
        "request_id": plan.request_id,
        "venue_id": plan.venue_id,
        "campaign_id": plan.campaign_id,
        "policy_version": plan.policy_version,
        "policy_hash": plan.policy_hash,
        "slots": [
            {
                "slot_index": s.slot_index,
                "sku_id": s.sku_id,
                "channel": s.channel,
                "net_margin_rate": s.net_margin_rate,
            }
            for s in plan.slots
        ],
        "blocks": [
            {"sku_id": b.sku_id, "rule_id": b.rule_id, "verdict": b.verdict}
            for b in guard_blocks
        ],
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_guard_block_records(blocked: tuple[GuardVerdict, ...]) -> list[GuardBlockRecord]:
    """Convert margin-guard blocked verdicts into persistable ledger records."""
    return [
        GuardBlockRecord(
            sku_id=item.listing.candidate.sku_id,
            brand_id=item.listing.candidate.brand_id,
            rule_id=item.applied_rule_id,
            verdict=item.verdict,
            net_margin_rate=str(item.breakdown.net_margin_rate),
            reason=item.reason,
        )
        for item in blocked
    ]


class SQLiteReceiptLedger:
    """Persists and queries promo slot receipts inside SQLite WAL."""

    def __init__(self, store: PromoSQLiteStore) -> None:
        self.store = store

    def _hydrate_receipt(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        idempotent_replay: bool = False,
    ) -> AllocationReceipt:
        receipt_id = str(row["receipt_id"])
        slot_rows = conn.execute(
            """
            SELECT slot_index, sku_id, brand_id, shop_id, channel,
                   final_score, net_margin_rate, urgency_multiplier
            FROM receipt_slot_items
            WHERE receipt_id = ?
            ORDER BY slot_index ASC
            """,
            (receipt_id,),
        ).fetchall()
        block_rows = conn.execute(
            """
            SELECT sku_id, brand_id, rule_id, verdict, net_margin_rate, reason
            FROM receipt_guard_blocks
            WHERE receipt_id = ?
            ORDER BY id ASC
            """,
            (receipt_id,),
        ).fetchall()

        slots = tuple(
            AllocatedSlotItem(
                slot_index=int(sr["slot_index"]),
                sku_id=str(sr["sku_id"]),
                brand_id=str(sr["brand_id"]),
                shop_id=str(sr["shop_id"]),
                category="persisted",
                channel=str(sr["channel"]),
                final_utility=float(sr["final_score"]),
                net_margin_rate=str(sr["net_margin_rate"]),
                urgency_multiplier=float(sr["urgency_multiplier"]),
                urgency_phase="recorded",
                applied_rule_id="recorded",
            )
            for sr in slot_rows
        )
        blocks = tuple(
            GuardBlockRecord(
                sku_id=str(br["sku_id"]),
                brand_id=str(br["brand_id"]),
                rule_id=str(br["rule_id"]),
                verdict=str(br["verdict"]),
                net_margin_rate=str(br["net_margin_rate"]),
                reason=str(br["reason"]),
            )
            for br in block_rows
        )

        return AllocationReceipt(
            receipt_id=receipt_id,
            request_id=str(row["request_id"]),
            venue_id=str(row["venue_id"]),
            campaign_id=str(row["campaign_id"]),
            policy_version=int(row["policy_version"]),
            policy_hash=str(row["policy_hash"]),
            total_slots=int(row["total_slots"]),
            allocated_slots=int(row["allocated_slots"]),
            blocked_count=int(row["blocked_count"]),
            degraded_reason=row["degraded_reason"],
            payload_digest=str(row["payload_digest"]),
            metrics=json.loads(str(row["metrics_json"])),
            slots=slots,
            guard_blocks=blocks,
            created_at=str(row["created_at"]),
            idempotent_replay=idempotent_replay,
        )

    def find_by_request_id(self, request_id: str) -> AllocationReceipt | None:
        with self.store.read_session() as conn:
            row = conn.execute(
                "SELECT * FROM slot_receipts WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is None:
                return None
            return self._hydrate_receipt(conn, row, idempotent_replay=True)

    def get_by_receipt_id(self, receipt_id: str) -> AllocationReceipt:
        with self.store.read_session() as conn:
            row = conn.execute(
                "SELECT * FROM slot_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
            if row is None:
                raise ReceiptNotFoundError(f"Receipt not found: {receipt_id}")
            return self._hydrate_receipt(conn, row, idempotent_replay=False)

    def write_receipt(
        self,
        plan: QuotaAllocationPlan,
        blocked: tuple[GuardVerdict, ...],
        *,
        created_at: str | None = None,
    ) -> AllocationReceipt:
        """Atomically persist receipt header, allocated slot rows, and margin-guard blocks."""
        existing = self.find_by_request_id(plan.request_id)
        if existing is not None:
            return existing

        guard_blocks = build_guard_block_records(blocked)
        digest = compute_receipt_digest(plan, guard_blocks)
        receipt_id = f"rcpt_{digest[:16]}"
        ts_now = created_at or datetime.now(timezone.utc).isoformat()
        metrics_dict = plan.metrics.to_dict()

        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO slot_receipts (
                    receipt_id, request_id, venue_id, campaign_id,
                    policy_version, policy_hash, total_slots, allocated_slots,
                    blocked_count, degraded_reason, payload_digest, metrics_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    plan.request_id,
                    plan.venue_id,
                    plan.campaign_id,
                    plan.policy_version,
                    plan.policy_hash,
                    plan.metrics.requested_slots,
                    plan.metrics.allocated_slots,
                    len(guard_blocks),
                    plan.metrics.degraded_reason,
                    digest,
                    json.dumps(metrics_dict, sort_keys=True),
                    ts_now,
                ),
            )
            for slot in plan.slots:
                conn.execute(
                    """
                    INSERT INTO receipt_slot_items (
                        receipt_id, slot_index, sku_id, brand_id, shop_id,
                        channel, final_score, net_margin_rate, urgency_multiplier
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        receipt_id,
                        slot.slot_index,
                        slot.sku_id,
                        slot.brand_id,
                        slot.shop_id,
                        slot.channel,
                        slot.final_utility,
                        slot.net_margin_rate,
                        slot.urgency_multiplier,
                    ),
                )
            for blk in guard_blocks:
                conn.execute(
                    """
                    INSERT INTO receipt_guard_blocks (
                        receipt_id, sku_id, brand_id, rule_id, verdict, net_margin_rate, reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        receipt_id,
                        blk.sku_id,
                        blk.brand_id,
                        blk.rule_id,
                        blk.verdict,
                        blk.net_margin_rate,
                        blk.reason,
                    ),
                )

        return AllocationReceipt(
            receipt_id=receipt_id,
            request_id=plan.request_id,
            venue_id=plan.venue_id,
            campaign_id=plan.campaign_id,
            policy_version=plan.policy_version,
            policy_hash=plan.policy_hash,
            total_slots=plan.metrics.requested_slots,
            allocated_slots=plan.metrics.allocated_slots,
            blocked_count=len(guard_blocks),
            degraded_reason=plan.metrics.degraded_reason,
            payload_digest=digest,
            metrics=metrics_dict,
            slots=plan.slots,
            guard_blocks=tuple(guard_blocks),
            created_at=ts_now,
            idempotent_replay=False,
        )

    def query_receipts(self, query: ReceiptQueryFilter) -> tuple[AllocationReceipt, ...]:
        clauses: list[str] = []
        params: list[Any] = []
        if query.venue_id:
            clauses.append("venue_id = ?")
            params.append(query.venue_id)
        if query.campaign_id:
            clauses.append("campaign_id = ?")
            params.append(query.campaign_id)
        if query.policy_version is not None:
            clauses.append("policy_version = ?")
            params.append(int(query.policy_version))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit = max(1, min(200, int(query.limit)))
        params.append(limit)

        with self.store.read_session() as conn:
            rows = conn.execute(
                f"SELECT * FROM slot_receipts {where_sql} ORDER BY created_at DESC, rowid DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return tuple(self._hydrate_receipt(conn, row) for row in rows)

    def summarize(self, venue_id: str | None = None) -> LedgerSummary:
        where_sql = "WHERE venue_id = ?" if venue_id else ""
        params = (venue_id,) if venue_id else ()
        with self.store.read_session() as conn:
            rows = conn.execute(
                f"SELECT allocated_slots, blocked_count, policy_version, degraded_reason FROM slot_receipts {where_sql}",
                params,
            ).fetchall()
        versions = sorted({int(r["policy_version"]) for r in rows})
        return LedgerSummary(
            total_receipts=len(rows),
            total_allocated_slots=sum(int(r["allocated_slots"]) for r in rows),
            total_blocked_candidates=sum(int(r["blocked_count"]) for r in rows),
            policy_versions_seen=tuple(versions),
            degraded_runs=sum(1 for r in rows if r["degraded_reason"] is not None),
        )

    def export_manifest(self, target_path: str | Path, query: ReceiptQueryFilter | None = None) -> Path:
        receipts = self.query_receipts(query or ReceiptQueryFilter(limit=100))
        payload = {
            "exported_count": len(receipts),
            "receipts": [item.to_dict() for item in receipts],
        }
        return atomic_write_json(target_path, payload)
