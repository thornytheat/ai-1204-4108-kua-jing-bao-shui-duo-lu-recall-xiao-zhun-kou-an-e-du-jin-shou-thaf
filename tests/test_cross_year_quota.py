"""Tests for M8 cross-year quota attribution, merged-order gate, clearance events,
idempotent cross-year refunds, year-close adjustments, digest receipts, HTTP API and CLI."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path

from crossborder_duty_recall.api import BorderRecallEngine, process_api_call
from crossborder_duty_recall.cli import main as cli_main
from crossborder_duty_recall.core import (
    CustomsQuotaExceededError,
    CustomsStore,
    MergedOrderLimitExceededError,
    QuotaRefundError,
    YearQuotaLedgerClosedError,
)
from crossborder_duty_recall.cross_year_quota import (
    POLICY_CLEARANCE_YEAR_SETTLE,
    POLICY_ORDER_YEAR_LOCK_ADJUSTMENT,
    CrossYearQuotaService,
    adjudicate_cross_year_attribution,
    prepare_merged_basket,
    sort_basket_items,
    verify_receipt_dict,
    verify_ruling_digest,
)
from crossborder_duty_recall.cross_year_quota.scenario import (
    run_concurrency_probe,
    run_cross_year_quota_scenario,
)
from crossborder_duty_recall.port_quota_enforcer import DutyLineItem, PortQuotaEnforcerService


def make_item(
    sku_id: str,
    price: str = "100.00",
    shipping: str = "0.00",
    quantity: int = 1,
    vat_rate: str = "0.13",
    consumption_tax_rate: str = "0.00",
    hs_code: str = "33049900",
) -> DutyLineItem:
    return DutyLineItem(
        sku_id=sku_id,
        hs_code=hs_code,
        declared_price_cny=Decimal(price),
        shipping_cny=Decimal(shipping),
        quantity=quantity,
        vat_rate=Decimal(vat_rate),
        consumption_tax_rate=Decimal(consumption_tax_rate),
    )


class TestCrossYearAttributionRuling(unittest.TestCase):
    """The system must adjudicate the cross-year caliber deterministically and give basis."""

    def test_default_ruling_locks_debit_and_refund_to_order_year(self) -> None:
        ruling = adjudicate_cross_year_attribution(
            order_placed_at="2026-12-31T23:30:00+08:00",
            clearance_at="2027-01-01T00:20:00+08:00",
        )
        self.assertEqual(ruling.policy_id, POLICY_ORDER_YEAR_LOCK_ADJUSTMENT)
        self.assertEqual(ruling.order_year, 2026)
        self.assertEqual(ruling.clearance_year, 2027)
        self.assertEqual(ruling.debit_attribution_year, 2026)
        self.assertEqual(ruling.refund_attribution_year, 2026)
        self.assertEqual(ruling.clearance_event_year, 2027)
        self.assertTrue(ruling.is_cross_year_clearance)
        self.assertFalse(ruling.is_cross_year_refund)
        self.assertIn("裁定", ruling.ruling_conclusion)
        codes = {r.code for r in ruling.rationale}
        self.assertIn("RULE-DEBIT-TO-ORDER-YEAR", codes)
        self.assertIn("RULE-CROSS-YEAR-CLEARANCE-EVENT-ONLY", codes)
        self.assertIn("RULE-REFUND-TO-ORIGIN-YEAR", codes)
        self.assertIn("REJECT-ALTERNATIVE-CLEARANCE-YEAR", codes)
        self.assertGreaterEqual(len(ruling.basis), 4)
        self.assertTrue(any("49号" in b.reference for b in ruling.basis))
        self.assertTrue(verify_ruling_digest(ruling))
        self.assertTrue(ruling.ruling_id.startswith("RUL-"))

    def test_ruling_detects_cross_year_refund_event(self) -> None:
        ruling = adjudicate_cross_year_attribution(
            order_placed_at="2026-12-30T10:00:00+08:00",
            refunded_at="2027-01-05T14:00:00+08:00",
        )
        self.assertTrue(ruling.is_cross_year_refund)
        self.assertEqual(ruling.refund_event_year, 2027)
        # The refund still attributes to the original order year.
        self.assertEqual(ruling.refund_attribution_year, 2026)

    def test_beijing_natural_year_boundary_uses_utc_plus_8(self) -> None:
        naive_eve = adjudicate_cross_year_attribution("2026-12-31T23:59:00")
        self.assertEqual(naive_eve.order_year, 2026)
        naive_new_year = adjudicate_cross_year_attribution("2027-01-01T00:00:00")
        self.assertEqual(naive_new_year.order_year, 2027)
        # 2026-12-31 16:30 UTC == 2027-01-01 00:30 Beijing.
        utc_cross = adjudicate_cross_year_attribution("2026-12-31T16:30:00Z")
        self.assertEqual(utc_cross.order_year, 2027)

    def test_clearance_year_alternative_policy_is_supported(self) -> None:
        ruling = adjudicate_cross_year_attribution(
            order_placed_at="2026-12-31T23:30:00+08:00",
            clearance_at="2027-01-01T00:20:00+08:00",
            policy_id=POLICY_CLEARANCE_YEAR_SETTLE,
        )
        self.assertEqual(ruling.policy_id, POLICY_CLEARANCE_YEAR_SETTLE)
        self.assertEqual(ruling.debit_attribution_year, 2027)
        self.assertEqual(ruling.refund_attribution_year, 2027)
        self.assertTrue(verify_ruling_digest(ruling))

    def test_unknown_policy_rejected(self) -> None:
        with self.assertRaises(ValueError):
            adjudicate_cross_year_attribution("2026-12-31T23:30:00+08:00", policy_id="MADE_UP")

    def test_ruling_is_deterministic(self) -> None:
        kwargs = dict(
            order_placed_at="2026-12-31T23:30:00+08:00",
            clearance_at="2027-01-01T00:20:00+08:00",
        )
        first = adjudicate_cross_year_attribution(**kwargs)
        second = adjudicate_cross_year_attribution(**kwargs)
        self.assertEqual(first.ruling_id, second.ruling_id)
        self.assertEqual(first.ruling_digest, second.ruling_digest)
        self.assertEqual(first.to_dict(), second.to_dict())


class TestMergedBasketFiveThousandGate(unittest.TestCase):
    """Multi-item consolidated orders must strictly respect the 5,000 CNY limit."""

    def test_exact_5000_boundary_with_three_items_is_allowed(self) -> None:
        items = [
            make_item("B1", "1800.00"),
            make_item("B2", "1700.00"),
            make_item("B3", "1500.00"),
        ]
        basket = prepare_merged_basket(items, Decimal("5000.00"))
        self.assertEqual(basket.basket_value_cny, Decimal("5000.00"))
        self.assertTrue(basket.within_single_order_limit)

        with tempfile.TemporaryDirectory() as tmp:
            store = CustomsStore(Path(tmp) / "q.sqlite3")
            svc = CrossYearQuotaService(store)
            receipt = svc.submit_merged_order(
                "BUYER-LIMIT", items, "KEY-EXACT-5000",
                order_placed_at="2026-12-31T23:30:00+08:00",
            )
            self.assertEqual(receipt.basket.basket_value_cny, Decimal("5000.00"))
            self.assertEqual(receipt.year_snapshot_after.used_cny, Decimal("5000.00"))
            store.close()

    def test_5000_01_is_rejected_as_merged_order_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = CustomsStore(Path(tmp) / "q.sqlite3")
            svc = CrossYearQuotaService(store)
            with self.assertRaises(MergedOrderLimitExceededError):
                svc.submit_merged_order(
                    "BUYER-LIMIT",
                    [make_item("OVER", "5000.01")],
                    "KEY-OVER",
                    order_placed_at="2026-12-31T23:00:00+08:00",
                )
            # No ledger mutation happened after rejection.
            snap = svc.get_year_snapshot("BUYER-LIMIT", 2026)
            self.assertEqual(snap.used_cny, Decimal("0.00"))
            store.close()

    def test_basket_value_includes_quantity_and_shipping(self) -> None:
        items = [make_item("QTY", price="100.00", shipping="25.50", quantity=2)]
        basket = prepare_merged_basket(items)
        # 100*2 + 25.50 = 225.50
        self.assertEqual(basket.basket_value_cny, Decimal("225.50"))

    def test_sort_by_value_desc_and_invalid_key(self) -> None:
        items = [make_item("LOW", "100.00"), make_item("HIGH", "4000.00"), make_item("MID", "2000.00")]
        ordered = sort_basket_items(items, sort_by="dutiable_value_desc")
        self.assertEqual([i.sku_id for i in ordered], ["HIGH", "MID", "LOW"])
        ordered_sku = sort_basket_items(items, sort_by="sku_id")
        self.assertEqual([i.sku_id for i in ordered_sku], ["HIGH", "LOW", "MID"])
        with self.assertRaises(ValueError):
            sort_basket_items(items, sort_by="bogus")

    def test_duty_allocation_conserves_total_across_lines(self) -> None:
        items = [make_item("A", "100.00"), make_item("B", "100.00"), make_item("C", "100.00")]
        basket = prepare_merged_basket(items)
        self.assertEqual(
            sum((a.allocated_amount_cny for a in basket.allocations), Decimal("0.00")),
            basket.duty_total_cny,
        )

    def test_empty_basket_rejected(self) -> None:
        with self.assertRaises(ValueError):
            prepare_merged_basket([])


class TestYearIndependentLedger(unittest.TestCase):
    """Calendar-year quotas are accounted independently with no cross-year leakage."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CustomsStore(Path(self.tmp.name) / "years.sqlite3")
        self.svc = CrossYearQuotaService(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_2026_exhaustion_does_not_block_independent_2027_quota(self) -> None:
        for idx in range(5):
            receipt = self.svc.submit_merged_order(
                "BUYER-YEARS",
                [make_item(f"Y26-{idx}", "5000.00")],
                f"KEY-2026-{idx}",
                order_placed_at=f"2026-0{idx + 1}-15T10:00:00+08:00",
            )
            self.assertEqual(receipt.order_year, 2026)
        snap_2026 = self.svc.get_year_snapshot("BUYER-YEARS", 2026)
        self.assertEqual(snap_2026.used_cny, Decimal("25000.00"))
        self.assertEqual(snap_2026.annual_remaining_cny, Decimal("1000.00"))

        with self.assertRaises(CustomsQuotaExceededError):
            self.svc.submit_merged_order(
                "BUYER-YEARS", [make_item("Y26-OVER", "2000.00")], "KEY-2026-OVER",
                order_placed_at="2026-11-01T10:00:00+08:00",
            )

        receipt_2027 = self.svc.submit_merged_order(
            "BUYER-YEARS", [make_item("Y27-BIG", "5000.00")], "KEY-2027-1",
            order_placed_at="2027-01-02T10:00:00+08:00",
        )
        self.assertEqual(receipt_2027.order_year, 2027)
        snap_2027 = self.svc.get_year_snapshot("BUYER-YEARS", 2027)
        self.assertEqual(snap_2027.used_cny, Decimal("5000.00"))
        self.assertEqual(snap_2027.annual_remaining_cny, Decimal("21000.00"))

        years = {s.annual_year: s for s in self.svc.list_year_snapshots("BUYER-YEARS")}
        self.assertEqual(set(years), {2026, 2027})


class TestCrossYearLifecycleAndIdempotentRefund(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CustomsStore(Path(self.tmp.name) / "cy.sqlite3")
        self.svc = CrossYearQuotaService(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_year_end_order_cleared_new_year_keeps_quota_in_order_year(self) -> None:
        basket_b = [make_item("B1", "1800.00"), make_item("B2", "1700.00"), make_item("B3", "1500.00")]
        order_b = self.svc.submit_merged_order(
            "BUYER-CY", basket_b, "CY-ORD-B",
            order_placed_at="2026-12-31T23:30:00+08:00",
            tariff_revision_hash="rev-2026",
        )
        self.assertEqual(order_b.order_year, 2026)
        self.assertEqual(self.svc.get_year_snapshot("BUYER-CY", 2026).used_cny, Decimal("5000.00"))
        self.assertEqual(self.svc.get_year_snapshot("BUYER-CY", 2027).used_cny, Decimal("0.00"))

        event = self.svc.record_clearance(
            order_b.order_id,
            clearance_at="2027-01-01T00:20:00+08:00",
            declaration_no="DEC-1",
            port_code="NGB_BEILUN",
        )
        self.assertTrue(event.is_cross_year)
        self.assertEqual(event.clearance_year, 2027)
        self.assertEqual(event.order_year, 2026)
        self.assertEqual(event.quota_attribution_year, 2026)
        self.assertTrue(event.quota_unchanged)
        self.assertTrue(verify_receipt_dict(event.to_dict()))
        # Clearance is an event only: the 2026 ledger is untouched.
        self.assertEqual(self.svc.get_year_snapshot("BUYER-CY", 2026).used_cny, Decimal("5000.00"))
        self.assertEqual(self.svc.get_year_snapshot("BUYER-CY", 2027).used_cny, Decimal("0.00"))

        # Clearance retry replays the same event receipt.
        replay = self.svc.record_clearance(order_b.order_id, clearance_at="2027-01-01T00:20:00+08:00")
        self.assertTrue(replay.idempotent_replay)
        self.assertEqual(replay.event_id, event.event_id)

    def test_cross_year_refund_returns_to_order_year_and_retry_is_idempotent(self) -> None:
        order_a = self.svc.submit_merged_order(
            "BUYER-RFD",
            [make_item("A1", "2000.00"), make_item("A2", "1500.00"), make_item("A3", "1300.00")],
            "CY-ORD-A",
            order_placed_at="2026-12-30T10:00:00+08:00",
        )
        self.assertEqual(self.svc.get_year_snapshot("BUYER-RFD", 2026).used_cny, Decimal("4800.00"))

        refund = self.svc.refund_quota(
            "BUYER-RFD", order_a.order_id, "CY-RFD-A", Decimal("4800.00"),
            reason_code="CROSS_YEAR_BUYER_CANCEL",
            reason_detail="跨年退单",
            refunded_at="2027-01-05T14:00:00+08:00",
        )
        self.assertEqual(refund.attribution_year, 2026)
        self.assertFalse(refund.post_close_adjustment)
        self.assertEqual(refund.year_snapshot_after.used_cny, Decimal("0.00"))
        self.assertEqual(refund.annual_remaining_after_cny, Decimal("26000.00"))
        self.assertTrue(verify_receipt_dict(refund.to_dict()))
        # The refund processed in 2027 must not touch the 2027 ledger.
        self.assertEqual(self.svc.get_year_snapshot("BUYER-RFD", 2027).used_cny, Decimal("0.00"))

        retry = self.svc.refund_quota(
            "BUYER-RFD", order_a.order_id, "CY-RFD-A", Decimal("4800.00"),
            refunded_at="2027-01-05T14:05:00+08:00",
        )
        self.assertTrue(retry.idempotent_replay)
        self.assertEqual(retry.refund_id, refund.refund_id)
        self.assertEqual(self.svc.get_year_snapshot("BUYER-RFD", 2026).used_cny, Decimal("0.00"))
        self.assertEqual(len(self.svc.list_refunds(buyer_id="BUYER-RFD")), 1)

    def test_partial_refunds_and_over_refund_guard(self) -> None:
        order = self.svc.submit_merged_order(
            "BUYER-PART", [make_item("P1", "1000.00")], "ORD-PART",
            order_placed_at="2026-05-01T10:00:00+08:00",
        )
        r1 = self.svc.refund_quota("BUYER-PART", order.order_id, "RFD-P1", Decimal("400.00"))
        self.assertEqual(r1.order_refund_status, "PARTIAL")
        self.assertEqual(r1.year_snapshot_after.used_cny, Decimal("600.00"))

        with self.assertRaises(QuotaRefundError):
            self.svc.refund_quota("BUYER-PART", order.order_id, "RFD-OVER", Decimal("700.00"))

        r2 = self.svc.refund_quota("BUYER-PART", order.order_id, "RFD-P2", Decimal("600.00"))
        self.assertEqual(r2.order_refund_status, "FULL")
        self.assertEqual(r2.year_snapshot_after.used_cny, Decimal("0.00"))

    def test_refund_unknown_order_and_wrong_buyer_rejected(self) -> None:
        with self.assertRaises(QuotaRefundError):
            self.svc.refund_quota("BUYER-X", "CYORD-NOPE", "RFD-X", Decimal("10.00"))
        order = self.svc.submit_merged_order(
            "BUYER-OWNER", [make_item("O1", "100.00")], "ORD-OWN",
            order_placed_at="2026-05-01T10:00:00+08:00",
        )
        with self.assertRaises(QuotaRefundError):
            self.svc.refund_quota("BUYER-OTHER", order.order_id, "RFD-WRONG", Decimal("100.00"))

    def test_scenario_report_matches_prompt_narrative(self) -> None:
        report = run_cross_year_quota_scenario(db_path=":memory:", run_concurrency=False)
        self.assertEqual(report["mode"], "crossyear")
        self.assertEqual(report["attribution_policy"], POLICY_ORDER_YEAR_LOCK_ADJUSTMENT)
        steps = {s["step"]: s for s in report["timeline"]}
        self.assertEqual(steps["place_new_year_eve_exact_limit_basket_b"]["basket_value_cny"], "5000.00")
        self.assertTrue(steps["clear_on_new_year_day_order_b"]["is_cross_year"])
        self.assertEqual(steps["clear_on_new_year_day_order_b"]["quota_attribution_year"], 2026)
        self.assertTrue(steps["retry_same_refund_is_idempotent"]["idempotent_replay"])
        self.assertEqual(
            steps["new_debit_to_closed_year_is_rejected"]["error_type"],
            "YearQuotaLedgerClosedError",
        )
        ledgers = report["year_ledgers"]
        self.assertEqual(ledgers["2026"]["used_cny"], "3000.00")
        self.assertEqual(ledgers["2026"]["closed_used_cny"], "5000.00")
        self.assertEqual(ledgers["2026"]["post_close_adjustment_cny"], "2000.00")
        self.assertEqual(ledgers["2027"]["used_cny"], "800.00")
        self.assertEqual(report["receipt_digest_report"]["invalid"], 0)


class TestConcurrencyNoOverspend(unittest.TestCase):
    def test_concurrent_burst_and_same_key_refund_race(self) -> None:
        probe = run_concurrency_probe()
        self.assertEqual(probe["order_threads"], 20)
        self.assertEqual(probe["successful_debits"], 10)
        self.assertEqual(probe["rejected_debits"], 10)
        self.assertIn("CustomsQuotaExceededError", probe["rejection_types"])
        self.assertEqual(probe["used_after_burst_cny"], "1000.00")
        self.assertTrue(probe["no_overspend"])
        self.assertEqual(probe["refund_threads"], 12)
        self.assertEqual(probe["refund_receipts_returned"], 12)
        self.assertEqual(probe["refund_errors"], [])
        self.assertEqual(probe["distinct_refund_ids"], 1)
        self.assertEqual(probe["idempotent_replays"], 11)
        self.assertEqual(probe["non_replay_refunds"], 1)
        self.assertEqual(probe["used_after_same_key_refund_cny"], "900.00")
        self.assertEqual(probe["refund_effect_cny"], "100.00")
        self.assertTrue(probe["all_receipt_digests_valid"])

    def test_direct_threaded_distinct_orders_respect_tight_cap(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        store = CustomsStore(Path(tmp.name) / "thread.sqlite3")
        svc = CrossYearQuotaService(store, annual_limit_cny=Decimal("600.00"))
        outcomes: list[str] = []
        lock = threading.Lock()
        barrier = threading.Barrier(12)

        def worker(index: int) -> None:
            barrier.wait()
            try:
                svc.submit_merged_order(
                    "BUYER-THREAD", [make_item(f"T-{index}", "100.00")],
                    f"THREAD-KEY-{index}", order_placed_at="2026-12-10T12:00:00+08:00",
                )
                with lock:
                    outcomes.append("ok")
            except CustomsQuotaExceededError:
                with lock:
                    outcomes.append("rejected")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(len(outcomes), 12)
        self.assertEqual(outcomes.count("ok"), 6)
        self.assertEqual(outcomes.count("rejected"), 6)
        snap = svc.get_year_snapshot("BUYER-THREAD", 2026)
        self.assertEqual(snap.used_cny, Decimal("600.00"))
        self.assertLessEqual(snap.used_cny, snap.annual_limit_cny)
        store.close()
        tmp.cleanup()


class TestYearCloseAndPostCloseAdjustment(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = CustomsStore(Path(self.tmp.name) / "close.sqlite3")
        self.svc = CrossYearQuotaService(self.store)
        self.order = self.svc.submit_merged_order(
            "BUYER-CLOSE",
            [make_item("EVE1", "1800.00"), make_item("EVE2", "1700.00"), make_item("EVE3", "1500.00")],
            "CLOSE-ORD-B",
            order_placed_at="2026-12-31T23:30:00+08:00",
        )

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_close_freezes_baseline_and_post_close_refund_is_adjustment(self) -> None:
        close_receipt = self.svc.close_year("BUYER-CLOSE", 2026, closed_at="2027-01-10T00:00:00+08:00")
        self.assertTrue(close_receipt.closed)
        self.assertFalse(close_receipt.already_closed)
        self.assertEqual(close_receipt.closed_used_cny, Decimal("5000.00"))
        self.assertTrue(verify_receipt_dict(close_receipt.to_dict()))

        replay_close = self.svc.close_year("BUYER-CLOSE", 2026, closed_at="2027-01-10T00:00:00+08:00")
        self.assertTrue(replay_close.already_closed)
        self.assertEqual(replay_close.receipt_no, close_receipt.receipt_no)

        with self.assertRaises(YearQuotaLedgerClosedError):
            self.svc.submit_merged_order(
                "BUYER-CLOSE", [make_item("AFTER-CLOSE", "100.00")], "CLOSE-NEW-DEBIT",
                order_placed_at="2026-12-20T12:00:00+08:00",
            )

        refund = self.svc.refund_quota(
            "BUYER-CLOSE", self.order.order_id, "CLOSE-RFD-POST", Decimal("2000.00"),
            reason_code="POST_CLOSE_RETURN_ADJUSTMENT",
            refunded_at="2027-01-12T10:30:00+08:00",
        )
        self.assertTrue(refund.post_close_adjustment)
        snap = refund.year_snapshot_after
        self.assertEqual(snap.used_cny, Decimal("3000.00"))
        self.assertEqual(snap.closed_used_cny, Decimal("5000.00"))
        self.assertEqual(snap.post_close_adjustment_cny, Decimal("2000.00"))
        self.assertTrue(snap.closed)
        report = self.svc.verify_all_receipt_digests()
        self.assertEqual(report["invalid"], 0)


class TestReceiptDeliveryApiAndCli(unittest.TestCase):
    def test_receipts_are_atomically_exported_as_json_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receipt_dir = Path(tmp) / "receipts"
            store = CustomsStore(Path(tmp) / "deliver.sqlite3")
            svc = CrossYearQuotaService(store, receipt_dir=receipt_dir)
            receipt = svc.submit_merged_order(
                "BUYER-FILE", [make_item("F1", "300.00")], "FILE-KEY-1",
                order_placed_at="2026-12-01T10:00:00+08:00",
            )
            expected_path = receipt_dir / f"{receipt.receipt_no}.json"
            self.assertTrue(expected_path.is_file())
            payload = json.loads(expected_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["receipt_no"], receipt.receipt_no)
            self.assertTrue(verify_receipt_dict(payload))
            self.assertEqual(receipt.export_path, str(expected_path))
            store.close()

    def test_http_dispatcher_cross_year_flow(self) -> None:
        engine = BorderRecallEngine(db_path=":memory:", bootstrap_default_tariff=False)
        try:
            status, ruling_resp = process_api_call(
                "POST", "/api/quota/attribution",
                {"order_placed_at": "2026-12-31T23:50:00+08:00", "clearance_at": "2027-01-01T00:10:00+08:00"},
                engine,
            )
            self.assertEqual(status, 200)
            self.assertEqual(ruling_resp["attribution_ruling"]["debit_attribution_year"], 2026)

            status, merged = process_api_call(
                "POST", "/api/quota/merged-order",
                {
                    "buyer_id": "BUYER-API",
                    "idempotency_key": "API-ORD-1",
                    "order_placed_at": "2026-12-31T23:40:00+08:00",
                    "items": [{"sku_id": "S1", "declared_price_cny": "2500.00"},
                              {"sku_id": "S2", "declared_price_cny": "2500.00"}],
                },
                engine,
            )
            self.assertEqual(status, 200)
            self.assertEqual(merged["quota_receipt"]["basket"]["basket_value_cny"], "5000.00")

            status, over = process_api_call(
                "POST", "/api/quota/merged-order",
                {"buyer_id": "BUYER-API", "idempotency_key": "API-ORD-2",
                 "items": [{"sku_id": "S3", "declared_price_cny": "5000.01"}]},
                engine,
            )
            self.assertEqual(status, 422)
            self.assertEqual(over["error"], "MergedOrderLimitExceededError")

            status, clearance = process_api_call(
                "POST", "/api/quota/clearance",
                {"order_id": "API-ORD-1", "clearance_at": "2027-01-01T00:05:00+08:00",
                 "port_code": "NGB_BEILUN"},
                engine,
            )
            self.assertEqual(status, 200)
            self.assertTrue(clearance["clearance_receipt"]["is_cross_year"])

            status, refund = process_api_call(
                "POST", "/api/quota/refund",
                {"buyer_id": "BUYER-API", "order_id": "API-ORD-1",
                 "idempotency_key": "API-RFD-1", "refund_amount_cny": "2500.00",
                 "refunded_at": "2027-01-03T10:00:00+08:00"},
                engine,
            )
            self.assertEqual(status, 200)
            self.assertEqual(refund["refund_receipt"]["attribution_year"], 2026)

            status, replay = process_api_call(
                "POST", "/api/quota/refund",
                {"buyer_id": "BUYER-API", "order_id": "API-ORD-1",
                 "idempotency_key": "API-RFD-1", "refund_amount_cny": "2500.00"},
                engine,
            )
            self.assertEqual(status, 200)
            self.assertTrue(replay["refund_receipt"]["idempotent_replay"])

            status, year_resp = process_api_call(
                "GET", "/api/quota/year?buyer_id=BUYER-API&year=2026", None, engine,
            )
            self.assertEqual(status, 200)
            self.assertEqual(year_resp["year_snapshot"]["used_cny"], "2500.00")
            self.assertEqual(len(year_resp["orders"]), 1)

            status, refunds = process_api_call(
                "GET", "/api/quota/refunds?buyer_id=BUYER-API", None, engine,
            )
            self.assertEqual(status, 200)
            self.assertEqual(refunds["count"], 1)

            status, routes = process_api_call("GET", "/routes", None, engine)
            self.assertEqual(status, 200)
            paths = {r["path"] for r in routes["routes"]}
            for expected in (
                "/api/quota/attribution", "/api/quota/merged-order", "/api/quota/clearance",
                "/api/quota/refund", "/api/quota/year-close", "/api/quota/year",
                "/api/quota/refunds",
            ):
                self.assertIn(expected, paths)

            status, bad = process_api_call(
                "POST", "/api/quota/merged-order",
                {"buyer_id": "", "idempotency_key": "x", "items": []}, engine,
            )
            self.assertEqual(status, 400)
        finally:
            engine.store.close()

    def test_cli_crossyear_command_returns_valid_report(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["crossyear"])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["mode"], "crossyear")
        self.assertEqual(len(report["timeline"]), 9)
        self.assertTrue(report["concurrency_probe"]["no_overspend"])
        self.assertEqual(report["concurrency_probe"]["distinct_refund_ids"], 1)
        self.assertEqual(report["receipt_digest_report"]["invalid"], 0)


class TestCliQuotaFileCommands(unittest.TestCase):
    """File-driven quota-order / quota-clearance / quota-refund CLI entry points."""

    def test_order_clearance_refund_and_retry_across_process_style_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "cli_quota.sqlite3"
            order_file = tmp_path / "order.json"
            clearance_file = tmp_path / "clearance.json"
            refund_file = tmp_path / "refund.json"
            order_file.write_text(
                json.dumps(
                    {
                        "buyer_id": "BUYER-CLI-FILE",
                        "idempotency_key": "CLI-FILE-ORD-1",
                        "order_placed_at": "2026-12-31T23:50:00+08:00",
                        "items": [
                            {"sku_id": "CLI-A", "declared_price_cny": "3000.00"},
                            {"sku_id": "CLI-B", "declared_price_cny": "1999.00", "shipping_cny": "1.00"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            clearance_file.write_text(
                json.dumps(
                    {
                        "order_id": "CLI-FILE-ORD-1",
                        "clearance_at": "2027-01-01T00:10:00+08:00",
                        "declaration_no": "DEC-CLI-1",
                        "port_code": "SZX_QIANHAI",
                    }
                ),
                encoding="utf-8",
            )
            refund_file.write_text(
                json.dumps(
                    {
                        "buyer_id": "BUYER-CLI-FILE",
                        "order_id": "CLI-FILE-ORD-1",
                        "idempotency_key": "CLI-FILE-RFD-1",
                        "refund_amount_cny": "5000.00",
                        "refunded_at": "2027-01-02T09:00:00+08:00",
                    }
                ),
                encoding="utf-8",
            )

            def run_cli(*argv: str) -> dict:
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main(["--db", str(db_path), *argv])
                self.assertEqual(rc, 0)
                return json.loads(buf.getvalue())

            order_out = run_cli("quota-order", "--file", str(order_file))
            receipt = order_out["quota_receipt"]
            self.assertEqual(receipt["basket"]["basket_value_cny"], "5000.00")
            self.assertEqual(receipt["order_year"], 2026)

            clearance_out = run_cli("quota-clearance", "--file", str(clearance_file))
            self.assertTrue(clearance_out["clearance_receipt"]["is_cross_year"])
            self.assertEqual(clearance_out["clearance_receipt"]["quota_attribution_year"], 2026)

            refund_out = run_cli("quota-refund", "--file", str(refund_file))
            self.assertEqual(refund_out["refund_receipt"]["attribution_year"], 2026)
            self.assertEqual(refund_out["refund_receipt"]["year_snapshot_after"]["used_cny"], "0.00")

            retry_out = run_cli("quota-refund", "--file", str(refund_file))
            self.assertTrue(retry_out["refund_receipt"]["idempotent_replay"])
            self.assertEqual(
                retry_out["refund_receipt"]["refund_id"],
                refund_out["refund_receipt"]["refund_id"],
            )


class TestM3FacadeCompatibility(unittest.TestCase):
    def test_m3_service_delegates_to_m8_while_legacy_consume_keeps_working(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = CustomsStore(Path(tmp) / "facade.sqlite3")
            m3 = PortQuotaEnforcerService(store)

            ruling = m3.adjudicate_cross_year_attribution(
                "2026-12-31T23:30:00+08:00", "2027-01-01T00:15:00+08:00"
            )
            self.assertEqual(ruling.debit_attribution_year, 2026)

            receipt = m3.submit_merged_order(
                "BUYER-FACADE",
                [make_item("F1", "1200.00"), make_item("F2", "800.00")],
                "FACADE-M8-KEY",
                order_placed_at="2026-12-31T20:00:00+08:00",
            )
            self.assertEqual(receipt.basket.basket_value_cny, Decimal("2000.00"))
            self.assertEqual(
                m3.get_year_quota_snapshot("BUYER-FACADE", 2026).used_cny, Decimal("2000.00")
            )
            refund = m3.refund_quota(
                "BUYER-FACADE", receipt.order_id, "FACADE-RFD-KEY", Decimal("500.00"),
                refunded_at="2027-01-02T10:00:00+08:00",
            )
            self.assertEqual(refund.attribution_year, 2026)
            close = m3.close_buyer_year("BUYER-FACADE", 2026)
            self.assertEqual(close.closed_used_cny, Decimal("1500.00"))

            # Legacy M3 single-year ledger path still operates on the same store.
            legacy = m3.consume_quota(
                buyer_id="BUYER-LEGACY",
                items=[make_item("L1", "300.00", shipping="10.00")],
                idempotency_key="LEGACY-KEY-1",
                tariff_revision_hash="rev-legacy",
            )
            self.assertEqual(legacy.order_value_cny, Decimal("310.00"))
            self.assertEqual(legacy.new_annual_used_cny, Decimal("310.00"))
            legacy_replay = m3.consume_quota(
                buyer_id="BUYER-LEGACY",
                items=[make_item("L1", "300.00", shipping="10.00")],
                idempotency_key="LEGACY-KEY-1",
                tariff_revision_hash="rev-legacy",
            )
            self.assertEqual(legacy_replay.reservation_id, legacy.reservation_id)
            store.close()


if __name__ == "__main__":
    unittest.main()
