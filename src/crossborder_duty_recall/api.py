"""Pure API dispatcher and stdlib ThreadingHTTPServer for crossborder_duty_recall."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from decimal import Decimal, InvalidOperation
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from crossborder_duty_recall.bonded_recall_calibrator import (
    BondedRecallCalibratorService,
)
from crossborder_duty_recall.border_decision_log import (
    BorderDecisionLogService,
    DecisionAuditQuery,
)
from crossborder_duty_recall.core import (
    CrossborderDutyError,
    CustomsStore,
    load_port_config,
)
from crossborder_duty_recall.cross_year_quota import CrossYearQuotaService
from crossborder_duty_recall.customs_clearance_check import (
    ClearanceCandidateInput,
    CustomsClearanceCheckService,
)
from crossborder_duty_recall.duty_adjusted_merger import (
    DutyAdjustedMergerService,
    DutyMergeRequest,
)
from crossborder_duty_recall.hs_intent_mapper import (
    HsIntentMapperService,
    HsIntentRequest,
)
from crossborder_duty_recall.port_quota_enforcer import (
    DutyLineItem,
    PortQuotaEnforcerService,
)
from crossborder_duty_recall.tariff_contraband_gate import (
    TariffContrabandGateService,
)


def _default_sample_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "sample_data"


def _parse_duty_items(raw_items: list[dict[str, Any]]) -> list[DutyLineItem]:
    """Parse API JSON line items into exact Decimal DutyLineItem instances."""
    items: list[DutyLineItem] = []
    for raw_item in raw_items:
        items.append(
            DutyLineItem(
                sku_id=str(raw_item["sku_id"]),
                hs_code=str(raw_item.get("hs_code", "33049900")),
                declared_price_cny=Decimal(str(raw_item["declared_price_cny"])),
                shipping_cny=Decimal(str(raw_item.get("shipping_cny", "0.00"))),
                quantity=int(raw_item.get("quantity", 1)),
                vat_rate=Decimal(str(raw_item.get("vat_rate", "0.13"))),
                consumption_tax_rate=Decimal(str(raw_item.get("consumption_tax_rate", "0.00"))),
            )
        )
    return items


class BorderRecallEngine:
    """Facade wiring the 7 independent domain services over a shared SQLite WAL CustomsStore."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        config_path: str | Path | None = None,
        manifest_dir: str | Path | None = None,
        bootstrap_default_tariff: bool = True,
    ) -> None:
        self.config = load_port_config(config_path)
        self.store = CustomsStore(db_path=db_path)
        self.intent_mapper = HsIntentMapperService.from_config(self.config)
        self.calibrator = BondedRecallCalibratorService.from_config(self.config)
        self.quota_enforcer = PortQuotaEnforcerService.from_config(self.store, self.config)
        self.tariff_gate = TariffContrabandGateService(self.store)
        self.clearance_check = CustomsClearanceCheckService(
            store=self.store,
            tariff_gate=self.tariff_gate,
            quota_enforcer=self.quota_enforcer,
            ports_config=self.config,
        )
        self.merger = DutyAdjustedMergerService.from_config(self.quota_enforcer, self.config)
        self.decision_log = BorderDecisionLogService(self.store, manifest_dir=manifest_dir)

        statutory = self.config.get("statutory_limits", {})
        quota_receipt_dir = (
            Path(manifest_dir) / "quota_receipts" if manifest_dir is not None else None
        )
        self.cross_year_quota = CrossYearQuotaService(
            store=self.store,
            single_order_limit_cny=Decimal(
                str(statutory.get("single_order_limit_cny", "5000.00"))
            ),
            annual_limit_cny=Decimal(
                str(statutory.get("annual_buyer_limit_cny", "26000.00"))
            ),
            bonded_discount_rate=Decimal(str(statutory.get("bonded_tax_discount_rate", "0.70"))),
            receipt_dir=quota_receipt_dir,
        )

        if bootstrap_default_tariff and self.tariff_gate.get_active_revision() is None:
            default_rules = _default_sample_dir() / "customs_tariff_rules.json"
            if default_rules.is_file():
                payload = json.loads(default_rules.read_text(encoding="utf-8"))
                self.tariff_gate.publish_from_payload(payload)

    def execute_recall(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run full 7-stage cross-border recall, clearance, duty rerank, and audit logging."""
        buyer_id = str(payload.get("buyer_id", "BUYER-ANON"))
        query_text = str(payload.get("query_text", ""))
        target_port = str(payload.get("target_port", "NGB_BEILUN"))
        evaluation_date = str(payload.get("evaluation_date", "2026-06-15"))
        top_k = int(payload.get("top_k", 10))
        ground_truth = tuple(str(s) for s in payload.get("ground_truth_relevant_skus", ()))
        raw_feeds = payload.get("channel_feeds", [])

        if "annual_used_cny" in payload and payload["annual_used_cny"] is not None:
            self.quota_enforcer.seed_buyer_usage(
                buyer_id,
                Decimal(str(payload["annual_used_cny"])),
            )

        intent = self.intent_mapper.map_intent(
            HsIntentRequest(query_text=query_text, port_code=target_port)
        )
        cal_summary = self.calibrator.fuse_from_payload(
            raw_feeds=raw_feeds,
            target_port=target_port,
        )
        clearance_inputs = [
            ClearanceCandidateInput(
                sku_id=c.sku_id,
                title=c.title,
                hs_code=c.hs_code,
                origin_country=c.origin_country,
                port_code=c.port_code,
                warehouse_id=c.warehouse_id,
                customs_mode=c.customs_mode,
                declared_price_cny=c.declared_price_cny,
                shipping_cny=c.shipping_cny,
                stock_qty=c.stock_qty,
                requires_cold_chain=c.requires_cold_chain,
            )
            for c in cal_summary.candidates
        ]
        clearance_summary = self.clearance_check.verify_batch(
            candidates=clearance_inputs,
            buyer_id=buyer_id,
            evaluation_date=evaluation_date,
        )

        # If query intent was rejected as OOD (TRAP-44), suppress purchasable list unless explicitly allowed.
        if intent.is_ood_rejected and not bool(payload.get("allow_ood_fallback", False)):
            merge_req = DutyMergeRequest(
                buyer_id=buyer_id,
                candidates=(),
                verdicts=clearance_summary.verdicts,
                intent=intent,
                ground_truth_relevant_skus=ground_truth,
                top_k=top_k,
            )
        else:
            merge_req = DutyMergeRequest(
                buyer_id=buyer_id,
                candidates=cal_summary.candidates,
                verdicts=clearance_summary.verdicts,
                intent=intent,
                ground_truth_relevant_skus=ground_truth,
                top_k=top_k,
            )

        merge_result = self.merger.merge_recall(merge_req)
        quota_snapshot = self.quota_enforcer.get_or_init_buyer_quota(buyer_id)
        decision_record = self.decision_log.record_decision(
            buyer_id=buyer_id,
            port_code=target_port,
            query_text=query_text,
            intent=intent,
            quota_snapshot=quota_snapshot,
            clearance_summary=clearance_summary,
            merge_result=merge_result,
        )

        return {
            "decision_id": decision_record.decision_id,
            "chain_digest": decision_record.chain_digest,
            "intent": intent.to_dict(),
            "calibration": self.calibrator.channel_contribution_report(cal_summary),
            "clearance_stats": {
                "active_tariff_revision_id": clearance_summary.active_tariff_revision_id,
                "active_tariff_revision_hash": clearance_summary.active_tariff_revision_hash,
                "cache_hits": clearance_summary.cache_hits,
                "cache_misses": clearance_summary.cache_misses,
                "stale_evictions": clearance_summary.stale_evictions,
            },
            "result": merge_result.to_dict(),
            "rejection_receipts": [r.to_dict() for r in decision_record.rejection_receipts],
        }


ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Service and SQLite WAL liveness check"},
    {"method": "GET", "path": "/routes", "summary": "List available API routes"},
    {"method": "POST", "path": "/api/recall", "summary": "Run multi-channel calibrated recall with clearance and duty rerank"},
    {"method": "POST", "path": "/api/tariff/publish", "summary": "Publish versioned tariff/embargo revision and invalidate stale cache"},
    {"method": "POST", "path": "/api/quota/check", "summary": "Check buyer annual/single-order customs quota and allocate basket duty"},
    {"method": "POST", "path": "/api/quota/attribution", "summary": "Adjudicate cross-year attribution caliber and return the ruling with basis"},
    {"method": "POST", "path": "/api/quota/merged-order", "summary": "Submit a multi-item merged order: 5000 CNY gate, year ledger debit and quota receipt"},
    {"method": "POST", "path": "/api/quota/clearance", "summary": "Register cross-year customs clearance event without moving quota attribution"},
    {"method": "POST", "path": "/api/quota/refund", "summary": "Return quota to the original order year; idempotent refund retry receipt"},
    {"method": "POST", "path": "/api/quota/year-close", "summary": "Freeze a natural-year quota ledger; later refunds become post-close adjustments"},
    {"method": "GET", "path": "/api/quota/year", "summary": "Query one buyer's independent natural-year quota snapshot and orders"},
    {"method": "GET", "path": "/api/quota/refunds", "summary": "Query persisted idempotent quota refund receipts"},
    {"method": "GET", "path": "/api/decisions", "summary": "Query persisted recall decision audit logs and chain verification"},
)


def process_api_call(
    method: str,
    raw_path: str,
    body: dict[str, Any] | None,
    engine: BorderRecallEngine,
) -> tuple[int, dict[str, Any]]:
    """Pure HTTP request dispatcher returning (status_code, json_payload)."""
    parsed = urlparse(raw_path)
    path = parsed.path.rstrip("/") or "/"
    query = parse_qs(parsed.query)
    verb = method.upper()
    payload = body or {}

    try:
        if verb == "GET" and path == "/healthz":
            active = engine.tariff_gate.get_active_revision()
            return HTTPStatus.OK, {
                "status": "ok",
                "service": "crossborder_duty_recall",
                "journal_mode": engine.store.journal_mode(),
                "active_tariff_revision_id": active.revision_id if active else None,
                "active_tariff_revision_hash": active.revision_hash if active else None,
            }

        if verb == "GET" and path == "/routes":
            return HTTPStatus.OK, {"routes": list(ROUTE_CATALOG)}

        if verb == "POST" and path == "/api/recall":
            response = engine.execute_recall(payload)
            return HTTPStatus.OK, response

        if verb == "POST" and path == "/api/tariff/publish":
            receipt = engine.tariff_gate.publish_from_payload(payload)
            inv_report = engine.clearance_check.invalidate_stale_cache(
                receipt.revision.revision_hash
            )
            return HTTPStatus.OK, {
                "publish_receipt": receipt.to_dict(),
                "cache_invalidation": inv_report.to_dict(),
            }

        if verb == "POST" and path == "/api/quota/check":
            buyer_id = str(payload.get("buyer_id", "")).strip()
            if not buyer_id:
                return HTTPStatus.BAD_REQUEST, {"error": "buyer_id is required"}
            if "seed_annual_used_cny" in payload and payload["seed_annual_used_cny"] is not None:
                engine.quota_enforcer.seed_buyer_usage(
                    buyer_id,
                    Decimal(str(payload["seed_annual_used_cny"])),
                )
            snapshot = engine.quota_enforcer.get_or_init_buyer_quota(buyer_id)
            evaluations: list[dict[str, Any]] = []
            items: list[DutyLineItem] = _parse_duty_items(payload.get("items", ()))
            for item in items:
                evaluations.append(engine.quota_enforcer.evaluate_item_quota(buyer_id, item).to_dict())

            allocations: list[dict[str, Any]] = []
            if items and "shared_duty_total_cny" in payload:
                alloc_lines = engine.quota_enforcer.allocate_basket_duty(
                    Decimal(str(payload["shared_duty_total_cny"])),
                    items,
                )
                allocations = [line.to_dict() for line in alloc_lines]

            return HTTPStatus.OK, {
                "quota_snapshot": snapshot.to_dict(),
                "item_evaluations": evaluations,
                "duty_allocations": allocations,
            }

        if verb == "POST" and path == "/api/quota/attribution":
            ruling = engine.cross_year_quota.adjudicate_attribution(
                order_placed_at=payload.get("order_placed_at"),
                clearance_at=payload.get("clearance_at"),
                refunded_at=payload.get("refunded_at"),
                policy_id=payload.get("policy_id"),
                buyer_id=str(payload.get("buyer_id", "")),
            )
            return HTTPStatus.OK, {"attribution_ruling": ruling.to_dict()}

        if verb == "POST" and path == "/api/quota/merged-order":
            buyer_id = str(payload.get("buyer_id", "")).strip()
            idempotency_key = str(payload.get("idempotency_key", "")).strip()
            if not buyer_id:
                return HTTPStatus.BAD_REQUEST, {"error": "buyer_id is required"}
            if not idempotency_key:
                return HTTPStatus.BAD_REQUEST, {"error": "idempotency_key is required"}
            items = _parse_duty_items(payload.get("items", ()))
            receipt = engine.cross_year_quota.submit_merged_order(
                buyer_id=buyer_id,
                items=items,
                idempotency_key=idempotency_key,
                order_placed_at=payload.get("order_placed_at"),
                tariff_revision_hash=str(payload.get("tariff_revision_hash", "")),
                order_no=payload.get("order_no"),
                sort_by=str(payload.get("sort_by", "sku_id")),
                policy_id=payload.get("policy_id"),
            )
            return HTTPStatus.OK, {
                "quota_receipt": receipt.to_dict(),
                "attribution_ruling": receipt.ruling.to_dict(),
            }

        if verb == "POST" and path == "/api/quota/clearance":
            order_ref = str(payload.get("order_id", "")).strip()
            if not order_ref:
                return HTTPStatus.BAD_REQUEST, {"error": "order_id is required"}
            event = engine.cross_year_quota.record_clearance(
                order_id=order_ref,
                clearance_at=payload.get("clearance_at"),
                declaration_no=str(payload.get("declaration_no", "")),
                port_code=str(payload.get("port_code", "")),
            )
            return HTTPStatus.OK, {"clearance_receipt": event.to_dict()}

        if verb == "POST" and path == "/api/quota/refund":
            buyer_id = str(payload.get("buyer_id", "")).strip()
            order_ref = str(payload.get("order_id", "")).strip()
            idempotency_key = str(payload.get("idempotency_key", "")).strip()
            if not buyer_id:
                return HTTPStatus.BAD_REQUEST, {"error": "buyer_id is required"}
            if not order_ref:
                return HTTPStatus.BAD_REQUEST, {"error": "order_id is required"}
            if not idempotency_key:
                return HTTPStatus.BAD_REQUEST, {"error": "idempotency_key is required"}
            amount_raw = payload.get("refund_amount_cny")
            receipt = engine.cross_year_quota.refund_quota(
                buyer_id=buyer_id,
                order_id=order_ref,
                idempotency_key=idempotency_key,
                refund_amount_cny=Decimal(str(amount_raw)) if amount_raw is not None else None,
                reason_code=str(payload.get("reason_code", "QUOTA_REFUND")),
                reason_detail=str(payload.get("reason_detail", "")),
                refunded_at=payload.get("refunded_at"),
            )
            return HTTPStatus.OK, {"refund_receipt": receipt.to_dict()}

        if verb == "POST" and path == "/api/quota/year-close":
            buyer_id = str(payload.get("buyer_id", "")).strip()
            if not buyer_id:
                return HTTPStatus.BAD_REQUEST, {"error": "buyer_id is required"}
            year_raw = payload.get("annual_year")
            close_receipt = engine.cross_year_quota.close_year(
                buyer_id=buyer_id,
                annual_year=int(year_raw) if year_raw is not None else None,
                closed_at=payload.get("closed_at"),
            )
            return HTTPStatus.OK, {"year_close_receipt": close_receipt.to_dict()}

        if verb == "GET" and path == "/api/quota/year":
            buyer_filter = query.get("buyer_id", [None])[0]
            if not buyer_filter:
                return HTTPStatus.BAD_REQUEST, {"error": "buyer_id query parameter is required"}
            year_raw = query.get("year", [None])[0]
            year = int(year_raw) if year_raw else None
            snapshot = engine.cross_year_quota.get_year_snapshot(buyer_filter, year)
            orders = engine.cross_year_quota.list_orders(buyer_id=buyer_filter, annual_year=year)
            return HTTPStatus.OK, {
                "year_snapshot": snapshot.to_dict(),
                "orders": orders,
            }

        if verb == "GET" and path == "/api/quota/refunds":
            buyer_filter = query.get("buyer_id", [None])[0]
            order_filter = query.get("order_id", [None])[0]
            refunds = engine.cross_year_quota.list_refunds(
                buyer_id=buyer_filter,
                order_id=order_filter,
            )
            return HTTPStatus.OK, {
                "count": len(refunds),
                "refunds": [r.to_dict() for r in refunds],
            }

        if verb == "GET" and path == "/api/decisions":
            buyer_filter = query.get("buyer_id", [None])[0]
            port_filter = query.get("port_code", [None])[0]
            rev_filter = query.get("tariff_revision_hash", [None])[0]
            limit = int(query.get("limit", ["20"])[0])
            records = engine.decision_log.query_decisions(
                DecisionAuditQuery(
                    buyer_id=buyer_filter,
                    port_code=port_filter,
                    tariff_revision_hash=rev_filter,
                    limit=limit,
                )
            )
            integrity = engine.decision_log.verify_integrity()
            return HTTPStatus.OK, {
                "count": len(records),
                "integrity": integrity.to_dict(),
                "decisions": [rec.to_dict() for rec in records],
            }

        return HTTPStatus.NOT_FOUND, {"error": f"Route not found: {verb} {path}"}

    except sqlite3.Error as exc:
        # Defensive: idempotency claims normally replay racing retries; any
        # residual SQLite contention/constraint failure is a conflict, not a 500.
        return HTTPStatus.CONFLICT, {
            "error": type(exc).__name__,
            "message": str(exc),
        }
    except (CrossborderDutyError, ValueError, KeyError, InvalidOperation) as exc:
        return HTTPStatus.UNPROCESSABLE_ENTITY, {
            "error": type(exc).__name__,
            "message": str(exc),
        }


def make_http_handler(engine: BorderRecallEngine) -> type[BaseHTTPRequestHandler]:
    """Create a BaseHTTPRequestHandler bound to a BorderRecallEngine instance."""

    class BorderApiHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status_code: int, data: dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(int(status_code))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            status_code, data = process_api_call("GET", self.path, None, engine)
            self._send_json(status_code, data)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw_body.decode("utf-8"))
                if not isinstance(body, dict):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "JSON object body expected"})
                    return
            except json.JSONDecodeError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON: {exc}"})
                return
            status_code, data = process_api_call("POST", self.path, body, engine)
            self._send_json(status_code, data)

    return BorderApiHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    engine: BorderRecallEngine | None = None,
) -> ThreadingHTTPServer:
    """Create a stdlib ThreadingHTTPServer exposing the cross-border recall API."""
    active_engine = engine or BorderRecallEngine(
        db_path=os.environ.get("CBDR_DB_PATH", "/tmp/crossborder_duty_recall.sqlite3"),
        config_path=os.environ.get("CBDR_CONFIG_PATH"),
        manifest_dir=os.environ.get("CBDR_MANIFEST_DIR"),
    )
    return ThreadingHTTPServer((host, port), make_http_handler(active_engine))


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for launching the ThreadingHTTPServer."""
    parser = argparse.ArgumentParser(description="Cross-border duty recall HTTP API server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default=os.environ.get("CBDR_DB_PATH", "/tmp/crossborder_duty_recall.sqlite3"))
    parser.add_argument("--config", default=os.environ.get("CBDR_CONFIG_PATH"))
    args = parser.parse_args(argv)

    engine = BorderRecallEngine(
        db_path=args.db,
        config_path=args.config,
        manifest_dir=os.environ.get("CBDR_MANIFEST_DIR"),
    )
    server = create_server(host=args.host, port=args.port, engine=engine)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        engine.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
