"""Command-line interface for crossborder_duty_recall operations and scenarios."""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

from crossborder_duty_recall.api import BorderRecallEngine
from crossborder_duty_recall.border_decision_log import DecisionAuditQuery
from crossborder_duty_recall.core import TariffWindowOverlapError
from crossborder_duty_recall.cross_year_quota.scenario import run_cross_year_quota_scenario
from crossborder_duty_recall.port_quota_enforcer import DutyLineItem


def _sample_data_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "sample_data"


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def run_demo_scenario(db_path: str = ":memory:") -> dict[str, Any]:
    """Run end-to-end normal recall + tariff revision update + cache invalidation + quota allocation."""
    sample_dir = _sample_data_dir()
    engine = BorderRecallEngine(db_path=db_path, bootstrap_default_tariff=True)
    try:
        feed_payload = _load_json(sample_dir / "bonded_catalog_feed.json")
        quota_payload = _load_json(sample_dir / "quota_exhaustion_scenario.json")

        baseline_run = engine.execute_recall(feed_payload)
        warm_cache_run = engine.execute_recall(feed_payload)

        publish_receipt = engine.tariff_gate.publish_from_payload(quota_payload["updated_revision"])
        updated_feed = dict(feed_payload)
        updated_feed["evaluation_date"] = quota_payload["evaluation_date"]
        updated_run = engine.execute_recall(updated_feed)

        impact = engine.decision_log.compare_decisions(
            baseline_run["decision_id"],
            updated_run["decision_id"],
        )

        basket_cfg = quota_payload["basket_allocation_sample"]
        basket_items = [
            DutyLineItem(
                sku_id=str(it["sku_id"]),
                hs_code="33049900",
                declared_price_cny=Decimal(str(it["customs_value_cny"])),
                shipping_cny=Decimal("0.00"),
            )
            for it in basket_cfg["items"]
        ]
        allocations = engine.quota_enforcer.allocate_basket_duty(
            Decimal(str(basket_cfg["shared_duty_total_cny"])),
            basket_items,
        )
        integrity = engine.decision_log.verify_integrity()

        return {
            "mode": "demo",
            "baseline_decision_id": baseline_run["decision_id"],
            "baseline_ranked_skus": [item["sku_id"] for item in baseline_run["result"]["ranked_items"]],
            "baseline_blocked_skus": [item["sku_id"] for item in baseline_run["result"]["blocked_items"]],
            "baseline_metrics": baseline_run["result"]["metrics"],
            "warm_cache_hits": warm_cache_run["clearance_stats"]["cache_hits"],
            "published_revision_id": publish_receipt.revision.revision_id,
            "updated_cache_stale_evictions": updated_run["clearance_stats"]["stale_evictions"],
            "revision_impact": impact.to_dict(),
            "largest_remainder_allocation": {
                "shared_duty_total_cny": basket_cfg["shared_duty_total_cny"],
                "allocated_sum_cny": str(sum((a.allocated_amount_cny for a in allocations), Decimal("0.00"))),
                "lines": [a.to_dict() for a in allocations],
            },
            "ledger_integrity": integrity.to_dict(),
        }
    finally:
        engine.store.close()


def run_degraded_scenario(db_path: str = ":memory:") -> dict[str, Any]:
    """Exercise degraded and adversarial cases covering TRAP-19, TRAP-25, TRAP-43, and TRAP-44."""
    sample_dir = _sample_data_dir()
    engine = BorderRecallEngine(db_path=db_path, bootstrap_default_tariff=True)
    try:
        cases = _load_json(sample_dir / "degraded_border_cases.json")

        # 1. TRAP-25: Overlapping effective windows must be rejected without corrupting active revision.
        overlap_blocked = False
        overlap_error = ""
        try:
            engine.tariff_gate.publish_from_payload(cases["overlapping_tariff_revision"])
        except TariffWindowOverlapError as exc:
            overlap_blocked = True
            overlap_error = str(exc)

        # 2. TRAP-44: OOD unclassifiable query must be rejected instead of forced top-1 HS assignment.
        ood_query = cases["ood_unknown_query"]["query_text"]
        ood_recall = engine.execute_recall(
            {
                "buyer_id": "BUYER-DEGRADED-OOD",
                "query_text": ood_query,
                "target_port": "NGB_BEILUN",
                "evaluation_date": "2026-06-15",
                "channel_feeds": [],
            }
        )

        # 3. TRAP-19: Multi-rule contraband conflict arbitration on prescription medicine.
        med = cases["multi_rule_conflict_candidate"]
        conflict_verdict = engine.tariff_gate.evaluate_candidate(
            sku_id=med["sku_id"],
            port_code=med["port_code"],
            hs_code=med["hs_code"],
            origin_country=med["origin_country"],
            evaluation_date="2026-06-15",
        )

        # 4. TRAP-43: Zero-eligible recall must yield finite empty-safe IR metrics.
        zero_eligible = engine.execute_recall(cases["zero_eligible_recall_request"])
        integrity = engine.decision_log.verify_integrity()

        return {
            "mode": "degraded",
            "overlap_window_rejected": overlap_blocked,
            "overlap_error": overlap_error,
            "ood_query_rejected": ood_recall["intent"]["is_ood_rejected"],
            "ood_reason_code": ood_recall["intent"]["ood_rejection"]["reason_code"],
            "multi_rule_conflict_verdict": conflict_verdict.to_dict(),
            "zero_eligible_metrics": zero_eligible["result"]["metrics"],
            "zero_eligible_blocked_count": len(zero_eligible["result"]["blocked_items"]),
            "ledger_integrity": integrity.to_dict(),
        }
    finally:
        engine.store.close()


def build_parser() -> argparse.ArgumentParser:
    """Build argparse CLI with demo, degraded, publish-tariff, recall, quota, and decisions commands."""
    parser = argparse.ArgumentParser(
        prog="crossborder_duty_recall",
        description="Cross-border bonded e-commerce recall calibration, quota, and clearance CLI",
    )
    parser.add_argument("--db", default=":memory:", help="SQLite database path (default :memory:)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run normal bonded recall, tariff update, and quota allocation demo")
    sub.add_parser("degraded", help="Run degraded and adversarial customs edge-case verification")

    cy = sub.add_parser(
        "crossyear",
        help="Run cross-year attribution ruling, merged-order 5000 gate, clearance, idempotent refund and concurrency probe",
    )
    cy.add_argument("--file", default=None, help="Optional cross-year scenario JSON (defaults to sample data)")

    pub = sub.add_parser("publish-tariff", help="Publish a tariff/contraband revision JSON file")
    pub.add_argument("--file", required=True, help="Path to tariff revision JSON payload")

    rec = sub.add_parser("recall", help="Execute recall against a candidate feed JSON file")
    rec.add_argument("--file", required=True, help="Path to recall request JSON payload")

    quo = sub.add_parser("quota", help="Inspect or update a buyer's annual customs quota")
    quo.add_argument("--buyer-id", required=True, help="Buyer identifier")
    quo.add_argument("--seed-used", default=None, help="Optional CNY amount to seed annual usage")

    dec = sub.add_parser("decisions", help="Query persisted recall decision audit logs")
    dec.add_argument("--buyer-id", default=None, help="Filter by buyer_id")
    dec.add_argument("--limit", type=int, default=20, help="Maximum records to return")

    qo = sub.add_parser("quota-order", help="Submit a multi-item merged order with cross-year quota receipt")
    qo.add_argument("--file", required=True, help="Path to merged-order JSON payload")

    qr = sub.add_parser("quota-refund", help="Refund quota for an order with idempotent retry receipt")
    qr.add_argument("--file", required=True, help="Path to refund JSON payload")

    qc = sub.add_parser("quota-clearance", help="Register a customs clearance event for a cross-year order")
    qc.add_argument("--file", required=True, help="Path to clearance JSON payload")

    return parser


def main(argv: list[str] | None = None) -> int:
    """Execute CLI subcommand and emit JSON output to stdout."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        output = run_demo_scenario(db_path=args.db)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "degraded":
        output = run_degraded_scenario(db_path=args.db)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "crossyear":
        output = run_cross_year_quota_scenario(
            db_path=args.db,
            scenario_path=args.file,
        )
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    bootstrap = args.command != "publish-tariff"
    engine = BorderRecallEngine(db_path=args.db, bootstrap_default_tariff=bootstrap)
    try:
        if args.command == "publish-tariff":
            payload = _load_json(Path(args.file))
            receipt = engine.tariff_gate.publish_from_payload(payload)
            inv = engine.clearance_check.invalidate_stale_cache(receipt.revision.revision_hash)
            output = {"publish_receipt": receipt.to_dict(), "cache_invalidation": inv.to_dict()}
        elif args.command == "recall":
            payload = _load_json(Path(args.file))
            output = engine.execute_recall(payload)
        elif args.command == "quota":
            if args.seed_used is not None:
                snap = engine.quota_enforcer.seed_buyer_usage(args.buyer_id, Decimal(str(args.seed_used)))
            else:
                snap = engine.quota_enforcer.get_or_init_buyer_quota(args.buyer_id)
            output = {"quota_snapshot": snap.to_dict()}
        elif args.command in ("quota-order", "quota-refund", "quota-clearance"):
            payload = _load_json(Path(args.file))
            if args.command == "quota-order":
                items = [
                    DutyLineItem(
                        sku_id=str(it["sku_id"]),
                        hs_code=str(it.get("hs_code", "33049900")),
                        declared_price_cny=Decimal(str(it["declared_price_cny"])),
                        shipping_cny=Decimal(str(it.get("shipping_cny", "0.00"))),
                        quantity=int(it.get("quantity", 1)),
                        vat_rate=Decimal(str(it.get("vat_rate", "0.13"))),
                        consumption_tax_rate=Decimal(str(it.get("consumption_tax_rate", "0.00"))),
                    )
                    for it in payload.get("items", [])
                ]
                receipt = engine.cross_year_quota.submit_merged_order(
                    buyer_id=str(payload["buyer_id"]),
                    items=items,
                    idempotency_key=str(payload["idempotency_key"]),
                    order_placed_at=payload.get("order_placed_at"),
                    tariff_revision_hash=str(payload.get("tariff_revision_hash", "")),
                    order_no=payload.get("order_no"),
                    sort_by=str(payload.get("sort_by", "sku_id")),
                    policy_id=payload.get("policy_id"),
                )
                output = {"quota_receipt": receipt.to_dict()}
            elif args.command == "quota-refund":
                amount = payload.get("refund_amount_cny")
                receipt = engine.cross_year_quota.refund_quota(
                    buyer_id=str(payload["buyer_id"]),
                    order_id=str(payload["order_id"]),
                    idempotency_key=str(payload["idempotency_key"]),
                    refund_amount_cny=Decimal(str(amount)) if amount is not None else None,
                    reason_code=str(payload.get("reason_code", "QUOTA_REFUND")),
                    reason_detail=str(payload.get("reason_detail", "")),
                    refunded_at=payload.get("refunded_at"),
                )
                output = {"refund_receipt": receipt.to_dict()}
            else:
                event = engine.cross_year_quota.record_clearance(
                    order_id=str(payload["order_id"]),
                    clearance_at=payload.get("clearance_at"),
                    declaration_no=str(payload.get("declaration_no", "")),
                    port_code=str(payload.get("port_code", "")),
                )
                output = {"clearance_receipt": event.to_dict()}
        elif args.command == "decisions":
            rows = engine.decision_log.query_decisions(
                DecisionAuditQuery(buyer_id=args.buyer_id, limit=args.limit)
            )
            integrity = engine.decision_log.verify_integrity()
            output = {
                "count": len(rows),
                "integrity": integrity.to_dict(),
                "decisions": [r.to_dict() for r in rows],
            }
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    finally:
        engine.store.close()


if __name__ == "__main__":
    sys.exit(main())
