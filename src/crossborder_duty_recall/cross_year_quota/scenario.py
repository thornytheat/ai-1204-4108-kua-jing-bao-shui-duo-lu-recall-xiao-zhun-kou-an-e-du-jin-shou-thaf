"""Executable cross-year scenario: year-end merged orders, New Year clearance,
cross-year refund with retry idempotency, year close and post-close adjustment.

Used by the CLI ``crossyear`` command and by integration tests.  The narrative is
data-driven from ``sample_data/cross_year_quota_scenario.json``; the concurrency
probe always runs against a fresh temporary file-backed SQLite database so the
threading guarantees are exercised under real WAL connections.
"""

from __future__ import annotations

import json
import tempfile
import threading
from decimal import Decimal
from pathlib import Path
from typing import Any

from crossborder_duty_recall.core import (
    CustomsQuotaExceededError,
    CustomsStore,
    YearQuotaLedgerClosedError,
)
from crossborder_duty_recall.cross_year_quota.service import CrossYearQuotaService
from crossborder_duty_recall.port_quota_enforcer.contracts import DutyLineItem

DEFAULT_SCENARIO_PATH = (
    Path(__file__).resolve().parents[3] / "sample_data" / "cross_year_quota_scenario.json"
)


def load_cross_year_scenario(path: str | Path | None = None) -> dict[str, Any]:
    scenario_path = Path(path) if path is not None else DEFAULT_SCENARIO_PATH
    return json.loads(scenario_path.read_text(encoding="utf-8"))


def _build_items(raw_items: list[dict[str, Any]]) -> list[DutyLineItem]:
    return [
        DutyLineItem(
            sku_id=str(raw["sku_id"]),
            hs_code=str(raw.get("hs_code", "33049900")),
            declared_price_cny=Decimal(str(raw["declared_price_cny"])),
            shipping_cny=Decimal(str(raw.get("shipping_cny", "0.00"))),
            quantity=int(raw.get("quantity", 1)),
            vat_rate=Decimal(str(raw.get("vat_rate", "0.13"))),
            consumption_tax_rate=Decimal(str(raw.get("consumption_tax_rate", "0.00"))),
        )
        for raw in raw_items
    ]


def run_concurrency_probe(scenario: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fire concurrent merged orders at a tight annual cap and concurrent refund retries."""
    probe = (scenario or {}).get("concurrency_probe", {})
    buyer_id = str(probe.get("buyer_id", "BUYER-CY-CONC-01"))
    annual_limit = Decimal(str(probe.get("annual_limit_cny", "1000.00")))
    order_amount = Decimal(str(probe.get("order_amount_cny", "100.00")))
    order_count = int(probe.get("order_count", 20))
    refund_threads = int(probe.get("same_refund_retry_threads", 12))
    refund_amount = Decimal(str(probe.get("same_refund_amount_cny", str(order_amount))))
    refund_key = "CY-CONC-RFD-SAME-KEY"

    tmpdir = tempfile.TemporaryDirectory()
    db_path = Path(tmpdir.name) / "concurrency.sqlite3"
    store = CustomsStore(db_path)
    service = CrossYearQuotaService(
        store,
        single_order_limit_cny=Decimal("5000.00"),
        annual_limit_cny=annual_limit,
    )
    try:
        successes: list[str] = []
        rejections: list[str] = []
        success_lock = threading.Lock()

        def place_order(index: int) -> None:
            items = [
                DutyLineItem(
                    sku_id=f"SKU-CONC-{index:02d}",
                    hs_code="33049900",
                    declared_price_cny=order_amount,
                    shipping_cny=Decimal("0.00"),
                )
            ]
            key = f"CY-CONC-ORD-{index:03d}"
            try:
                receipt = service.submit_merged_order(
                    buyer_id=buyer_id,
                    items=items,
                    idempotency_key=key,
                    order_placed_at="2026-12-15T12:00:00+08:00",
                    tariff_revision_hash="revhash-concurrency",
                )
                with success_lock:
                    successes.append(receipt.order_id)
            except CustomsQuotaExceededError as exc:
                with success_lock:
                    rejections.append(type(exc).__name__)

        threads = [threading.Thread(target=place_order, args=(i,)) for i in range(order_count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        snapshot = service.get_year_snapshot(buyer_id, 2026)
        first_order_id = successes[0] if successes else None

        refund_receipts: list[dict[str, Any]] = []
        refund_errors: list[str] = []
        refund_lock = threading.Lock()

        def retry_refund() -> None:
            try:
                receipt = service.refund_quota(
                    buyer_id=buyer_id,
                    order_id=first_order_id or "CY-CONC-NO-ORDER",
                    idempotency_key=refund_key,
                    refund_amount_cny=refund_amount,
                    reason_code="CONCURRENT_RETRY_PROBE",
                    refunded_at="2027-01-08T10:00:00+08:00",
                )
                with refund_lock:
                    refund_receipts.append(receipt.to_dict())
            except Exception as exc:  # noqa: BLE001 - probe records any thread failure
                with refund_lock:
                    refund_errors.append(f"{type(exc).__name__}: {exc}")

        refund_threads_list = [threading.Thread(target=retry_refund) for _ in range(refund_threads)]
        for thread in refund_threads_list:
            thread.start()
        for thread in refund_threads_list:
            thread.join(timeout=30)

        after_refund = service.get_year_snapshot(buyer_id, 2026)
        digest_report = service.verify_all_receipt_digests()
        refund_ids = {r["refund_id"] for r in refund_receipts}
        replay_count = sum(1 for r in refund_receipts if r.get("idempotent_replay"))
        return {
            "order_threads": order_count,
            "successful_debits": len(successes),
            "rejected_debits": len(rejections),
            "rejection_types": sorted(set(rejections)),
            "used_after_burst_cny": str(snapshot.used_cny),
            "annual_limit_cny": str(snapshot.annual_limit_cny),
            "no_overspend": snapshot.used_cny <= snapshot.annual_limit_cny,
            "refund_threads": refund_threads,
            "refund_receipts_returned": len(refund_receipts),
            "refund_errors": refund_errors,
            "distinct_refund_ids": len(refund_ids),
            "idempotent_replays": replay_count,
            "non_replay_refunds": len(refund_receipts) - replay_count,
            "used_after_same_key_refund_cny": str(after_refund.used_cny),
            "refund_effect_cny": str(snapshot.used_cny - after_refund.used_cny),
            "receipt_digest_report": digest_report,
            "all_receipt_digests_valid": digest_report["invalid"] == 0,
        }
    finally:
        store.close()
        tmpdir.cleanup()


def run_cross_year_quota_scenario(
    db_path: str | Path = ":memory:",
    scenario_path: str | Path | None = None,
    *,
    run_concurrency: bool = True,
) -> dict[str, Any]:
    """Execute the full cross-year timeline and return a JSON-serializable report."""
    scenario = load_cross_year_scenario(scenario_path)
    buyer_id = str(scenario["buyer_id"])
    limits = scenario.get("statutory_limits", {})
    store = CustomsStore(db_path)
    service = CrossYearQuotaService(
        store=store,
        single_order_limit_cny=Decimal(str(limits.get("single_order_limit_cny", "5000.00"))),
        annual_limit_cny=Decimal(str(limits.get("annual_limit_cny", "26000.00"))),
        attribution_policy_id=str(
            scenario.get("attribution_policy", "ORDER_YEAR_LOCK_WITH_POST_CLOSE_ADJUSTMENT")
        ),
    )

    step_results: list[dict[str, Any]] = []
    try:
        for step in scenario["timeline"]:
            action = str(step["action"])
            record: dict[str, Any] = {"step": step["step"], "action": action}
            try:
                if action == "submit_merged_order":
                    receipt = service.submit_merged_order(
                        buyer_id=buyer_id,
                        items=_build_items(step["items"]),
                        idempotency_key=str(step["idempotency_key"]),
                        order_placed_at=step.get("order_placed_at"),
                        tariff_revision_hash=str(step.get("tariff_revision_hash", "")),
                        order_no=step.get("order_no"),
                        sort_by=str(step.get("sort_by", "sku_id")),
                    )
                    record["receipt"] = receipt.to_dict()
                    record["order_id"] = receipt.order_id
                    record["attribution_year"] = receipt.order_year
                    record["basket_value_cny"] = str(receipt.basket.basket_value_cny)
                    record["idempotent_replay"] = receipt.idempotent_replay
                elif action == "record_clearance":
                    event = service.record_clearance(
                        order_id=str(step["order_id"]),
                        clearance_at=step.get("clearance_at"),
                        declaration_no=str(step.get("declaration_no", "")),
                        port_code=str(step.get("port_code", scenario.get("target_port", ""))),
                    )
                    record["receipt"] = event.to_dict()
                    record["clearance_year"] = event.clearance_year
                    record["is_cross_year"] = event.is_cross_year
                    record["quota_attribution_year"] = event.quota_attribution_year
                    record["idempotent_replay"] = event.idempotent_replay
                elif action == "refund_quota":
                    receipt = service.refund_quota(
                        buyer_id=buyer_id,
                        order_id=str(step["order_id"]),
                        idempotency_key=str(step["idempotency_key"]),
                        refund_amount_cny=step.get("refund_amount_cny"),
                        reason_code=str(step.get("reason_code", "QUOTA_REFUND")),
                        reason_detail=str(step.get("reason_detail", "")),
                        refunded_at=step.get("refunded_at"),
                    )
                    record["receipt"] = receipt.to_dict()
                    record["refund_id"] = receipt.refund_id
                    record["attribution_year"] = receipt.attribution_year
                    record["refund_amount_cny"] = str(receipt.refund_amount_cny)
                    record["post_close_adjustment"] = receipt.post_close_adjustment
                    record["idempotent_replay"] = receipt.idempotent_replay
                elif action == "close_year":
                    close_receipt = service.close_year(
                        buyer_id=buyer_id,
                        annual_year=int(step["annual_year"]),
                        closed_at=step.get("closed_at"),
                    )
                    record["receipt"] = close_receipt.to_dict()
                    record["closed_used_cny"] = str(close_receipt.closed_used_cny)
                    record["already_closed"] = close_receipt.already_closed
                else:  # pragma: no cover - scenario data guard
                    raise ValueError(f"Unknown scenario action: {action}")
            except Exception as exc:  # noqa: BLE001 - recorded as the step outcome
                record["error_type"] = type(exc).__name__
                record["error_message"] = str(exc)
            step_results.append(record)

        year_snapshots = {
            str(year): service.get_year_snapshot(buyer_id, year).to_dict()
            for year in (2026, 2027)
        }
        digest_report = service.verify_all_receipt_digests()
        concurrency = run_concurrency_probe(scenario) if run_concurrency else None
        return {
            "mode": "crossyear",
            "scenario": scenario.get("scenario", "cross_year_quota"),
            "buyer_id": buyer_id,
            "attribution_policy": scenario.get(
                "attribution_policy", "ORDER_YEAR_LOCK_WITH_POST_CLOSE_ADJUSTMENT"
            ),
            "attribution_basis_count": len(
                service.adjudicate_attribution(persist=False).basis
            ),
            "timeline": step_results,
            "year_ledgers": year_snapshots,
            "refund_records": [r.to_dict() for r in service.list_refunds(buyer_id=buyer_id)],
            "clearance_events": [e.to_dict() for e in service.list_clearance_events(buyer_id=buyer_id)],
            "receipt_digest_report": digest_report,
            "concurrency_probe": concurrency,
        }
    finally:
        store.close()
