"""Command-line interface for promo_slot_allocator (demo, degraded, publish-policy, allocate, receipts)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

from promo_slot_allocator.core.promo_store import (
    PolicyOverlapError,
    PromoAllocatorError,
)
from promo_slot_allocator.promo_receipt_store.contracts import ReceiptQueryFilter
from promo_slot_allocator.promo_receipt_store.service import PromoReceiptService
from promo_slot_allocator.seckill_settlement.service import SeckillSettlementService


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def _default_db_path(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    env_db = os.environ.get("PROMO_DB_PATH")
    if env_db:
        return Path(env_db)
    return Path(tempfile.gettempdir()) / "promo_slot_allocator_cli.sqlite3"


def run_demo_workflow(db_path: str | Path | None = None) -> dict[str, Any]:
    """Run full normal allocation + policy rollover + receipt persistence demonstration."""
    sample_dir = _repo_root() / "sample_data"
    normal_payload = _load_json(sample_dir / "double11_venue_candidates.json")
    rollover_payload = _load_json(sample_dir / "policy_cap_rollover_scenario.json")

    with tempfile.TemporaryDirectory(prefix="promo_demo_") as tmp_dir:
        resolved_db = Path(db_path) if db_path else Path(tmp_dir) / "demo.sqlite3"
        svc = PromoReceiptService(resolved_db)

        first_run = svc.allocate_venue_slots(normal_payload)

        publish_res = svc.publish_campaign_policy(rollover_payload["policy_v2_encore"])
        encore_payload = {
            **normal_payload,
            "request_id": "req_d11_encore_002",
            "campaign_id": "cmp_2026_d11_encore",
            "campaign_stage": "encore",
            "now_iso": "2026-11-12T00:30:00+00:00",
        }
        # Extend candidate countdowns for encore window
        encore_payload["candidates"] = [
            {**c, "countdown_end_iso": "2026-11-12T01:15:00+00:00"}
            for c in normal_payload["candidates"]
        ]
        second_run = svc.allocate_venue_slots(encore_payload)
        summary = svc.ledger_summary(normal_payload["venue_id"])

        return {
            "mode": "demo",
            "journal_mode": svc.store.journal_mode(),
            "peak_run": first_run.to_dict(),
            "published_policy_v2": publish_res.policy.to_dict(),
            "encore_run": second_run.to_dict(),
            "ledger_summary": {
                "total_receipts": summary.total_receipts,
                "total_allocated_slots": summary.total_allocated_slots,
                "total_blocked_candidates": summary.total_blocked_candidates,
                "policy_versions_seen": list(summary.policy_versions_seen),
                "degraded_runs": summary.degraded_runs,
            },
        }


def run_degraded_workflow(db_path: str | Path | None = None) -> dict[str, Any]:
    """Run dirty/extreme-edge-case workflow exercising TRAP-19/24/25/31/43/50/54."""
    sample_dir = _repo_root() / "sample_data"
    dirty = _load_json(sample_dir / "degraded_edge_cases.json")

    with tempfile.TemporaryDirectory(prefix="promo_degraded_") as tmp_dir:
        resolved_db = Path(db_path) if db_path else Path(tmp_dir) / "degraded.sqlite3"
        svc = PromoReceiptService(resolved_db)

        overlap_caught = False
        overlap_message = ""
        try:
            svc.publish_campaign_policy(dirty["overlapping_policy"])
        except PolicyOverlapError as exc:
            overlap_caught = True
            overlap_message = str(exc)

        degraded_request = {
            "request_id": "req_degraded_edge_001",
            "venue_id": dirty["venue_id"],
            "campaign_stage": "peak",
            "now_iso": dirty["now_iso"],
            "total_slots": 6,
            "user_intent": dirty["extreme_intent"],
            "candidates": dirty["degraded_candidates"],
        }
        bundle = svc.allocate_venue_slots(degraded_request)

        return {
            "mode": "degraded",
            "overlap_rejected": overlap_caught,
            "overlap_error": overlap_message,
            "extreme_intent_profile": bundle.intent_profile,
            "degraded_receipt": bundle.receipt.to_dict(),
            "suppressed_expired_skus": list(bundle.suppressed_expired_skus),
            "channel_quotas": bundle.channel_quotas,
        }


def run_seckill_demo(db_path: str | Path | None = None) -> dict[str, Any]:
    """Run last-slot contention, idempotency and crash-recovery demonstration for M8."""
    sample_dir = _repo_root() / "sample_data"
    scenario = _load_json(sample_dir / "seckill_last_slot_contention.json")
    base = dict(scenario["base_order"])

    with tempfile.TemporaryDirectory(prefix="promo_seckill_") as tmp_dir:
        resolved_db = Path(db_path) if db_path else Path(tmp_dir) / "seckill.sqlite3"
        store = PromoReceiptService(resolved_db).store
        svc = SeckillSettlementService(
            store,
            config={
                "seckill_settlement": {
                    "brand_hourly_capacity": int(
                        scenario["hourly_quota"]["brand_hourly_capacity"]
                    ),
                    "shop_hourly_capacity": int(
                        scenario["hourly_quota"]["shop_hourly_capacity"]
                    ),
                }
            },
        )

        settled_orders: list[dict[str, Any]] = []
        rejected_orders: list[dict[str, Any]] = []
        for order_spec in scenario["orders"]:
            payload = {
                **base,
                "order_no": order_spec["order_no"],
                "policy_mode": order_spec["policy_mode"],
                "business_context": order_spec["business_context"],
            }
            result = svc.settle(payload).to_dict()
            if result["state"] == "SETTLED":
                settled_orders.append(result)
            else:
                rejected_orders.append(result)

        # Idempotent replay of the first order must not double-deduct quota.
        first_spec = scenario["orders"][0]
        replay_payload = {
            **base,
            "order_no": first_spec["order_no"],
            "policy_mode": first_spec["policy_mode"],
            "business_context": first_spec["business_context"],
        }
        replay = svc.settle(replay_payload).to_dict()

        report = svc.reconcile()
        return {
            "mode": "seckill",
            "settled_orders": settled_orders,
            "rejected_orders": rejected_orders,
            "idempotent_replay": replay,
            "decisions": svc.list_decisions(brand_id=base["brand_id"]),
            "reconciliation": report.to_dict(),
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="promo_slot_allocator",
        description="大促会场混排多目标精排、坑位佣金护栏与品牌频控时效重排 CLI",
    )
    parser.add_argument("--db", default=None, help="Path to SQLite WAL database file")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run end-to-end peak + encore policy rollover demo")
    sub.add_parser("degraded", help="Run degraded extreme-input edge-case scenario")
    sub.add_parser(
        "seckill-demo",
        help="Run M8 seckill last-slot adjudication, idempotency and reconciliation demo",
    )

    seckill_cmd = sub.add_parser(
        "seckill-settle", help="Settle one seckill order through the M8 freq-cap ledger"
    )
    seckill_cmd.add_argument("--input", required=True, help="Path to seckill order JSON")

    sub.add_parser(
        "seckill-reconcile", help="Cross-check seckill quota journal, orders and receipts"
    )

    seckill_dec = sub.add_parser(
        "seckill-decisions", help="List persisted last-slot adjudication evidence"
    )
    seckill_dec.add_argument("--brand-id", default=None, help="Filter by brand_id")
    seckill_dec.add_argument("--limit", type=int, default=20, help="Max decisions to return")

    pub_cmd = sub.add_parser("publish-policy", help="Publish a versioned campaign policy JSON")
    pub_cmd.add_argument("--input", required=True, help="Path to policy JSON payload")
    pub_cmd.add_argument(
        "--supersede",
        action="store_true",
        help="Supersede older active versions of the same campaign_id",
    )

    alloc_cmd = sub.add_parser("allocate", help="Allocate venue slots from request JSON")
    alloc_cmd.add_argument("--input", required=True, help="Path to allocation request JSON")

    rcpt_cmd = sub.add_parser("receipts", help="Query persisted allocation receipts")
    rcpt_cmd.add_argument("--venue-id", default=None, help="Filter by venue_id")
    rcpt_cmd.add_argument("--limit", type=int, default=20, help="Max receipts to return")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "demo":
            output = run_demo_workflow(args.db)
        elif args.command == "degraded":
            output = run_degraded_workflow(args.db)
        elif args.command == "seckill-demo":
            output = run_seckill_demo(args.db)
        elif args.command == "seckill-settle":
            svc = SeckillSettlementService(
                PromoReceiptService(_default_db_path(args.db)).store
            )
            payload = _load_json(Path(args.input))
            output = svc.settle(payload).to_dict()
        elif args.command == "seckill-reconcile":
            svc = SeckillSettlementService(
                PromoReceiptService(_default_db_path(args.db)).store
            )
            output = svc.reconcile().to_dict()
        elif args.command == "seckill-decisions":
            svc = SeckillSettlementService(
                PromoReceiptService(_default_db_path(args.db)).store
            )
            output = {
                "count": 0,
                "decisions": svc.list_decisions(brand_id=args.brand_id, limit=args.limit),
            }
            output["count"] = len(output["decisions"])
        elif args.command == "publish-policy":
            svc = PromoReceiptService(_default_db_path(args.db))
            payload = _load_json(Path(args.input))
            result = svc.publish_campaign_policy(
                payload,
                supersede_same_campaign=bool(args.supersede),
            )
            output = {
                "status": "published",
                "policy": result.policy.to_dict(),
                "superseded_versions": list(result.superseded_versions),
                "published_at": result.published_at,
            }
        elif args.command == "allocate":
            svc = PromoReceiptService(_default_db_path(args.db))
            payload = _load_json(Path(args.input))
            bundle = svc.allocate_venue_slots(payload)
            output = bundle.to_dict()
        elif args.command == "receipts":
            svc = PromoReceiptService(_default_db_path(args.db))
            items = svc.list_receipts(
                ReceiptQueryFilter(venue_id=args.venue_id, limit=args.limit)
            )
            output = {
                "count": len(items),
                "receipts": [item.to_dict() for item in items],
            }
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
    except PromoAllocatorError as exc:
        err_payload = {"error": exc.code, "message": str(exc)}
        print(json.dumps(err_payload, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
