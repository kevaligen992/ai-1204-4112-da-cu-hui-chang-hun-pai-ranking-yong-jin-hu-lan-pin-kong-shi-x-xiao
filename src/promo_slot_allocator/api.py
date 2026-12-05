"""Standard-library ThreadingHTTPServer and pure API dispatcher for promo_slot_allocator."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
from typing import Any
from urllib.parse import parse_qs, urlparse

from promo_slot_allocator import __version__
from promo_slot_allocator.core.promo_store import (
    IdempotencyConflictError,
    InvalidCandidateError,
    MarginViolationError,
    PolicyOverlapError,
    PromoAllocatorError,
    ReceiptNotFoundError,
    SeckillOrderStateError,
    SlotBudgetError,
)
from promo_slot_allocator.promo_receipt_store.contracts import ReceiptQueryFilter
from promo_slot_allocator.promo_receipt_store.service import PromoReceiptService
from promo_slot_allocator.seckill_settlement.service import SeckillSettlementService

API_ROUTES: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness & SQLite WAL status check"},
    {"method": "GET", "path": "/routes", "summary": "List registered HTTP API endpoints"},
    {"method": "POST", "path": "/api/allocate", "summary": "Run 7-module promo slot allocation pipeline"},
    {"method": "POST", "path": "/api/policy/publish", "summary": "Publish versioned campaign slot policy"},
    {"method": "GET", "path": "/api/policy/current", "summary": "Inspect active policy and history"},
    {"method": "GET", "path": "/api/receipts", "summary": "Query persisted allocation receipts"},
    {"method": "POST", "path": "/api/seckill/settle", "summary": "Settle concurrent seckill order with last-slot adjudication & freq-cap ledger"},
    {"method": "POST", "path": "/api/seckill/resume", "summary": "Resume an interrupted PROCESSING seckill order and reconcile quota"},
    {"method": "POST", "path": "/api/seckill/recover", "summary": "Recover all stuck PROCESSING seckill orders after a process restart"},
    {"method": "GET", "path": "/api/seckill/reconcile", "summary": "Cross-check quota journal, order states and receipts"},
    {"method": "GET", "path": "/api/seckill/decisions", "summary": "Query persisted last-slot adjudication evidence"},
)


def dispatch_promo_api(
    service: PromoReceiptService,
    method: str,
    raw_target: str,
    body: dict[str, Any] | None = None,
    *,
    seckill_service: SeckillSettlementService | None = None,
) -> tuple[int, dict[str, Any]]:
    """Pure HTTP routing dispatcher supporting in-process tests and live ThreadingHTTPServer."""
    parsed = urlparse(raw_target)
    path = parsed.path.rstrip("/") or "/"
    query = parse_qs(parsed.query)
    verb = method.upper()

    try:
        if verb == "GET" and path == "/healthz":
            summary = service.ledger_summary()
            return int(HTTPStatus.OK), {
                "status": "ok",
                "service": "promo_slot_allocator",
                "version": __version__,
                "sqlite_journal_mode": service.store.journal_mode(),
                "total_receipts": summary.total_receipts,
            }

        if verb == "GET" and path == "/routes":
            return int(HTTPStatus.OK), {
                "service": "promo_slot_allocator",
                "routes": list(API_ROUTES),
            }

        if verb == "GET" and path == "/api/policy/current":
            venue_id = (query.get("venue_id") or [service.config.get("default_venue", "double11_main_hall")])[0]
            now_iso = (query.get("now_iso") or [None])[0]
            history = service.capper_service.list_policy_history(venue_id)
            active = (
                service.capper_service.get_active_policy(venue_id, now_iso).to_dict()
                if now_iso
                else (history[0].to_dict() if history else None)
            )
            return int(HTTPStatus.OK), {
                "venue_id": venue_id,
                "active_policy": active,
                "history": [item.to_dict() for item in history],
            }

        if verb == "POST" and path == "/api/policy/publish":
            if not isinstance(body, dict):
                return int(HTTPStatus.BAD_REQUEST), {
                    "error": "INVALID_JSON_BODY",
                    "message": "Expected JSON object body",
                }
            supersede = bool(body.get("supersede_same_campaign", False))
            policy_payload = body.get("policy", body)
            result = service.publish_campaign_policy(
                policy_payload,
                supersede_same_campaign=supersede,
            )
            return int(HTTPStatus.CREATED), {
                "status": "published",
                "policy": result.policy.to_dict(),
                "superseded_versions": list(result.superseded_versions),
                "published_at": result.published_at,
            }

        if verb == "POST" and path == "/api/allocate":
            if not isinstance(body, dict):
                return int(HTTPStatus.BAD_REQUEST), {
                    "error": "INVALID_JSON_BODY",
                    "message": "Expected JSON object body",
                }
            bundle = service.allocate_venue_slots(body)
            return int(HTTPStatus.OK), bundle.to_dict()

        if verb == "GET" and path == "/api/receipts":
            receipt_id = (query.get("receipt_id") or [None])[0]
            if receipt_id:
                rcpt = service.get_receipt(receipt_id)
                return int(HTTPStatus.OK), {"receipt": rcpt.to_dict()}
            venue_id = (query.get("venue_id") or [None])[0]
            campaign_id = (query.get("campaign_id") or [None])[0]
            policy_ver_raw = (query.get("policy_version") or [None])[0]
            limit = int((query.get("limit") or ["20"])[0])
            filt = ReceiptQueryFilter(
                venue_id=venue_id,
                campaign_id=campaign_id,
                policy_version=int(policy_ver_raw) if policy_ver_raw is not None else None,
                limit=limit,
            )
            items = service.list_receipts(filt)
            return int(HTTPStatus.OK), {
                "count": len(items),
                "receipts": [item.to_dict() for item in items],
            }

        # ------------------------------------------------- M8 seckill routes -- #
        if path.startswith("/api/seckill"):
            if seckill_service is None:
                return int(HTTPStatus.SERVICE_UNAVAILABLE), {
                    "error": "SECKILL_SERVICE_UNAVAILABLE",
                    "message": "Seckill settlement service is not wired",
                }

            if verb == "POST" and path == "/api/seckill/settle":
                if not isinstance(body, dict):
                    return int(HTTPStatus.BAD_REQUEST), {
                        "error": "INVALID_JSON_BODY",
                        "message": "Expected JSON object body",
                    }
                result = seckill_service.settle(body)
                return int(HTTPStatus.OK), result.to_dict()

            if verb == "POST" and path == "/api/seckill/resume":
                if not isinstance(body, dict) or "order_no" not in body:
                    return int(HTTPStatus.BAD_REQUEST), {
                        "error": "INVALID_JSON_BODY",
                        "message": "Expected JSON body containing order_no",
                    }
                result = seckill_service.resume(str(body["order_no"]))
                return int(HTTPStatus.OK), result.to_dict()

            if verb == "POST" and path == "/api/seckill/recover":
                filters = body if isinstance(body, dict) else {}
                results = seckill_service.recover_pending(**filters)
                return int(HTTPStatus.OK), {
                    "recovered_count": len(results),
                    "results": [item.to_dict() for item in results],
                }

            if verb == "GET" and path == "/api/seckill/reconcile":
                report = seckill_service.reconcile(
                    venue_id=(query.get("venue_id") or [None])[0],
                    campaign_id=(query.get("campaign_id") or [None])[0],
                    window_bucket=(query.get("window_bucket") or [None])[0],
                )
                return int(HTTPStatus.OK), report.to_dict()

            if verb == "GET" and path == "/api/seckill/decisions":
                decisions = seckill_service.list_decisions(
                    venue_id=(query.get("venue_id") or [None])[0],
                    window_bucket=(query.get("window_bucket") or [None])[0],
                    brand_id=(query.get("brand_id") or [None])[0],
                    limit=int((query.get("limit") or ["50"])[0]),
                )
                return int(HTTPStatus.OK), {
                    "count": len(decisions),
                    "decisions": decisions,
                }

        return int(HTTPStatus.NOT_FOUND), {
            "error": "ROUTE_NOT_FOUND",
            "message": f"No handler for {verb} {path}",
        }

    except IdempotencyConflictError as exc:
        return int(HTTPStatus.CONFLICT), {"error": exc.code, "message": str(exc)}
    except SeckillOrderStateError as exc:
        return int(HTTPStatus.CONFLICT), {"error": exc.code, "message": str(exc)}
    except PolicyOverlapError as exc:
        return int(HTTPStatus.CONFLICT), {"error": exc.code, "message": str(exc)}
    except ReceiptNotFoundError as exc:
        return int(HTTPStatus.NOT_FOUND), {"error": exc.code, "message": str(exc)}
    except (InvalidCandidateError, MarginViolationError, SlotBudgetError, KeyError, ValueError) as exc:
        code = getattr(exc, "code", "BAD_REQUEST")
        return int(HTTPStatus.BAD_REQUEST), {"error": code, "message": str(exc)}
    except PromoAllocatorError as exc:
        status = HTTPStatus.NOT_FOUND if exc.code == "POLICY_NOT_FOUND" else HTTPStatus.BAD_REQUEST
        return int(status), {"error": exc.code, "message": str(exc)}


def create_http_server(
    service: PromoReceiptService,
    host: str = "0.0.0.0",
    port: int = 8000,
    *,
    seckill_service: SeckillSettlementService | None = None,
) -> ThreadingHTTPServer:
    """Build a ThreadingHTTPServer bound to a PromoReceiptService instance."""

    resolved_seckill = seckill_service or SeckillSettlementService(service.store)

    class PromoRequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _read_json_body(self) -> tuple[dict[str, Any] | None, str | None]:
            length_raw = self.headers.get("Content-Length", "0")
            try:
                length = int(length_raw)
            except ValueError:
                return None, "Invalid Content-Length header"
            if length <= 0:
                return {}, None
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                return None, f"Malformed JSON payload: {exc}"
            if not isinstance(parsed, dict):
                return None, "JSON root must be an object"
            return parsed, None

        def do_GET(self) -> None:  # noqa: N802
            status, payload = dispatch_promo_api(
                service, "GET", self.path, seckill_service=resolved_seckill
            )
            self._send_json(status, payload)

        def do_POST(self) -> None:  # noqa: N802
            body, err = self._read_json_body()
            if err is not None:
                self._send_json(int(HTTPStatus.BAD_REQUEST), {"error": "BAD_JSON", "message": err})
                return
            status, payload = dispatch_promo_api(
                service,
                "POST",
                self.path,
                body=body,
                seckill_service=resolved_seckill,
            )
            self._send_json(status, payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((host, port), PromoRequestHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run promo_slot_allocator stdlib HTTP API")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host")
    parser.add_argument("--port", type=int, default=8000, help="Bind port")
    parser.add_argument(
        "--db",
        default=os.environ.get(
            "PROMO_DB_PATH",
            str(Path(tempfile.gettempdir()) / "promo_slot_allocator.sqlite3"),
        ),
        help="SQLite WAL path",
    )
    args = parser.parse_args(argv)

    service = PromoReceiptService(args.db)
    seckill_service = SeckillSettlementService(service.store)
    # Startup sweep: repair any order left PROCESSING by a previous hard crash.
    recovered = seckill_service.recover_pending()
    server = create_http_server(
        service,
        host=args.host,
        port=args.port,
        seckill_service=seckill_service,
    )
    print(
        f"promo_slot_allocator HTTP API listening on http://{args.host}:{args.port} "
        f"(db={args.db}, seckill_recovered={len(recovered)})"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
