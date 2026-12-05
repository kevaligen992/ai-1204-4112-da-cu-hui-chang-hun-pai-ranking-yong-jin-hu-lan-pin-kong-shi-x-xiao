"""SQLite WAL persistence engine, atomic JSON manifest writer, and custom errors."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Iterator


class PromoAllocatorError(Exception):
    """Base exception for promo slot allocator domain errors."""

    code: str = "PROMO_ALLOCATOR_ERROR"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code


class PolicyOverlapError(PromoAllocatorError):
    """Raised when a new campaign policy window overlaps an active version."""

    code = "POLICY_WINDOW_OVERLAP"


class InvalidCandidateError(PromoAllocatorError):
    """Raised when incoming candidate features fail schema or bounds checks."""

    code = "INVALID_CANDIDATE"


class MarginViolationError(PromoAllocatorError):
    """Raised when margin guardrail configuration is malformed or invalid."""

    code = "MARGIN_VIOLATION"


class ReceiptNotFoundError(PromoAllocatorError):
    """Raised when a requested allocation receipt cannot be found."""

    code = "RECEIPT_NOT_FOUND"


class SlotBudgetError(PromoAllocatorError):
    """Raised when requested slot allocation quotas are invalid."""

    code = "SLOT_BUDGET_ERROR"


class IdempotencyConflictError(PromoAllocatorError):
    """Raised when the same order number is retried with a changed request payload."""

    code = "IDEMPOTENCY_CONTENT_MISMATCH"


class SeckillQuotaExhaustedError(PromoAllocatorError):
    """Raised when a brand/shop hourly seckill quota has no remaining capacity."""

    code = "SECKILL_QUOTA_EXHAUSTED"


class SeckillOrderStateError(PromoAllocatorError):
    """Raised when an order is resumed/confirmed in an incompatible lifecycle state."""

    code = "SECKILL_ORDER_STATE_CONFLICT"


SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS promo_policies (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id TEXT NOT NULL,
        venue_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        effective_from TEXT NOT NULL,
        effective_to TEXT NOT NULL,
        ad_ratio_cap REAL NOT NULL,
        flash_ratio_target REAL NOT NULL,
        brand_window_cap INTEGER NOT NULL,
        shop_window_cap INTEGER NOT NULL,
        min_ad_gap INTEGER NOT NULL,
        urgency_gamma REAL NOT NULL,
        post_deadline_penalty REAL NOT NULL,
        gateway_fee_rate TEXT NOT NULL,
        policy_hash TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        published_at TEXT NOT NULL,
        UNIQUE(venue_id, campaign_id, version)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_promo_policies_venue_window
    ON promo_policies (venue_id, status, effective_from, effective_to)
    """,
    """
    CREATE TABLE IF NOT EXISTS brand_slot_usage (
        venue_id TEXT NOT NULL,
        campaign_id TEXT NOT NULL,
        policy_version INTEGER NOT NULL,
        window_bucket TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        exposure_count INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (venue_id, campaign_id, policy_version, window_bucket, entity_type, entity_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS slot_receipts (
        receipt_id TEXT PRIMARY KEY,
        request_id TEXT NOT NULL UNIQUE,
        venue_id TEXT NOT NULL,
        campaign_id TEXT NOT NULL,
        policy_version INTEGER NOT NULL,
        policy_hash TEXT NOT NULL,
        total_slots INTEGER NOT NULL,
        allocated_slots INTEGER NOT NULL,
        blocked_count INTEGER NOT NULL,
        degraded_reason TEXT,
        payload_digest TEXT NOT NULL,
        metrics_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS receipt_slot_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        receipt_id TEXT NOT NULL,
        slot_index INTEGER NOT NULL,
        sku_id TEXT NOT NULL,
        brand_id TEXT NOT NULL,
        shop_id TEXT NOT NULL,
        channel TEXT NOT NULL,
        final_score REAL NOT NULL,
        net_margin_rate TEXT NOT NULL,
        urgency_multiplier REAL NOT NULL,
        FOREIGN KEY (receipt_id) REFERENCES slot_receipts(receipt_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS receipt_guard_blocks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        receipt_id TEXT NOT NULL,
        sku_id TEXT NOT NULL,
        brand_id TEXT NOT NULL,
        rule_id TEXT NOT NULL,
        verdict TEXT NOT NULL,
        net_margin_rate TEXT NOT NULL,
        reason TEXT NOT NULL,
        FOREIGN KEY (receipt_id) REFERENCES slot_receipts(receipt_id) ON DELETE CASCADE
    )
    """,
    # ------------------------------------------------------------------ #
    # M8 seckill_settlement: last-slot adjudication & freq-cap settlement
    # ------------------------------------------------------------------ #
    """
    CREATE TABLE IF NOT EXISTS seckill_hourly_plans (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        venue_id TEXT NOT NULL,
        campaign_id TEXT NOT NULL,
        window_bucket TEXT NOT NULL,
        brand_id TEXT NOT NULL,
        shop_id TEXT NOT NULL,
        brand_capacity INTEGER NOT NULL,
        shop_capacity INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(venue_id, campaign_id, window_bucket, brand_id, shop_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS seckill_order_entries (
        order_no TEXT PRIMARY KEY,
        request_fingerprint TEXT NOT NULL,
        venue_id TEXT NOT NULL,
        campaign_id TEXT NOT NULL,
        window_bucket TEXT NOT NULL,
        brand_id TEXT NOT NULL,
        shop_id TEXT NOT NULL,
        sku_id TEXT NOT NULL,
        quantity INTEGER NOT NULL,
        state TEXT NOT NULL,
        reserved_brand_qty INTEGER NOT NULL DEFAULT 0,
        reserved_shop_qty INTEGER NOT NULL DEFAULT 0,
        last_slot_flag INTEGER NOT NULL DEFAULT 0,
        receipt_id TEXT,
        fail_reason TEXT,
        request_payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_seckill_order_entries_scope
    ON seckill_order_entries (venue_id, campaign_id, window_bucket, brand_id, shop_id, state)
    """,
    """
    CREATE TABLE IF NOT EXISTS seckill_quota_journal (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_no TEXT NOT NULL,
        venue_id TEXT NOT NULL,
        campaign_id TEXT NOT NULL,
        window_bucket TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        movement_type TEXT NOT NULL,
        delta INTEGER NOT NULL,
        balance_after INTEGER NOT NULL,
        receipt_id TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_seckill_quota_journal_scope
    ON seckill_quota_journal (venue_id, campaign_id, window_bucket, entity_type, entity_id, id)
    """,
    """
    CREATE TABLE IF NOT EXISTS seckill_receipts (
        receipt_id TEXT PRIMARY KEY,
        order_no TEXT NOT NULL UNIQUE,
        request_fingerprint TEXT NOT NULL,
        venue_id TEXT NOT NULL,
        campaign_id TEXT NOT NULL,
        window_bucket TEXT NOT NULL,
        brand_id TEXT NOT NULL,
        shop_id TEXT NOT NULL,
        sku_id TEXT NOT NULL,
        quantity INTEGER NOT NULL,
        state TEXT NOT NULL,
        last_slot_flag INTEGER NOT NULL,
        last_slot_decision_id TEXT,
        settled_brand_qty INTEGER NOT NULL,
        settled_shop_qty INTEGER NOT NULL,
        audit_digest TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS last_slot_decisions (
        decision_id TEXT PRIMARY KEY,
        venue_id TEXT NOT NULL,
        campaign_id TEXT NOT NULL,
        window_bucket TEXT NOT NULL,
        brand_id TEXT NOT NULL,
        shop_id TEXT NOT NULL,
        order_no TEXT NOT NULL,
        remaining_before_brand INTEGER NOT NULL,
        remaining_before_shop INTEGER NOT NULL,
        requested_qty INTEGER NOT NULL,
        contended INTEGER NOT NULL,
        policy_mode TEXT NOT NULL,
        chosen_side TEXT NOT NULL,
        rule_id TEXT NOT NULL,
        metrics_json TEXT NOT NULL,
        rationale TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
)


class PromoSQLiteStore:
    """Thread-safe SQLite WAL connection provider and schema manager."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.ensure_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def read_session(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        with self.transaction() as conn:
            for ddl in SCHEMA_STATEMENTS:
                conn.execute(ddl)

    def journal_mode(self) -> str:
        with self.read_session() as conn:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else "unknown"


def atomic_write_json(target_path: str | Path, payload: dict[str, Any]) -> Path:
    """Write JSON atomically via same-directory temporary file and os.replace."""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, dest)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return dest


def load_promo_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load service configuration JSON from path or repository default."""
    if config_path is not None:
        path = Path(config_path)
    else:
        env_path = os.environ.get("PROMO_CONFIG_PATH")
        if env_path:
            path = Path(env_path)
        else:
            path = Path(__file__).resolve().parents[3] / "configs" / "promo_slots.json"
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise PromoAllocatorError(f"Invalid config root in {path}", code="INVALID_CONFIG")
    return data
