"""Unit tests for M3 port_quota_enforcer including TRAP-24 Decimal largest-remainder allocation."""

from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from crossborder_duty_recall.core import CustomsQuotaExceededError, CustomsStore
from crossborder_duty_recall.port_quota_enforcer import (
    DutyLineItem,
    PortQuotaEnforcerService,
)


class TestPortQuotaEnforcer(unittest.TestCase):
    """Tests SQLite WAL buyer quota enforcement and exact Decimal allocation (TRAP-24)."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "quota.sqlite3"
        self.store = CustomsStore(self.db_path)
        self.service = PortQuotaEnforcerService(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_largest_remainder_exact_cent_conservation_trap24(self) -> None:
        """TRAP-24: Splitting 100.00 CNY across 3 equal SKUs must conserve exact cents (33.34+33.33+33.33)."""
        items = [
            DutyLineItem("SKU-C", "33049900", Decimal("100.00"), Decimal("0.00")),
            DutyLineItem("SKU-A", "33049900", Decimal("100.00"), Decimal("0.00")),
            DutyLineItem("SKU-B", "33049900", Decimal("100.00"), Decimal("0.00")),
        ]
        allocs = self.service.allocate_basket_duty(Decimal("100.00"), items)
        total = sum((a.allocated_amount_cny for a in allocs), Decimal("0.00"))
        self.assertEqual(total, Decimal("100.00"))
        by_sku = {a.sku_id: a.allocated_amount_cny for a in allocs}
        # Tie-break by sku_id ASC awards the extra 0.01 to SKU-A.
        self.assertEqual(by_sku["SKU-A"], Decimal("33.34"))
        self.assertEqual(by_sku["SKU-B"], Decimal("33.33"))
        self.assertEqual(by_sku["SKU-C"], Decimal("33.33"))

    def test_composite_bonded_tax_rate_high_end_cosmetics(self) -> None:
        item = DutyLineItem(
            sku_id="SKU-LUX",
            hs_code="33049910",
            declared_price_cny=Decimal("1000.00"),
            shipping_cny=Decimal("0.00"),
            vat_rate=Decimal("0.13"),
            consumption_tax_rate=Decimal("0.15"),
        )
        res = self.service.evaluate_item_quota("BUYER-01", item)
        self.assertTrue(res.eligible)
        # ((0.13 + 0.15) / 0.85) * 0.70 = 0.230588 -> 230.59 CNY
        self.assertEqual(res.composite_tax_rate, Decimal("0.230588"))
        self.assertEqual(res.estimated_duty_cny, Decimal("230.59"))
        self.assertEqual(res.landed_total_cny, Decimal("1230.59"))

    def test_enforces_single_order_5000_cny_limit(self) -> None:
        item = DutyLineItem(
            sku_id="SKU-OVER-SINGLE",
            hs_code="33049910",
            declared_price_cny=Decimal("4990.00"),
            shipping_cny=Decimal("20.00"),
        )
        res = self.service.evaluate_item_quota("BUYER-02", item)
        self.assertFalse(res.eligible)
        self.assertEqual(res.reason_code, "EXCEEDS_SINGLE_ORDER_LIMIT")

    def test_enforces_annual_26000_cny_limit_and_remaining_quota(self) -> None:
        self.service.seed_buyer_usage("BUYER-03", Decimal("25800.00"))
        item = DutyLineItem(
            sku_id="SKU-OVER-ANNUAL",
            hs_code="33049900",
            declared_price_cny=Decimal("250.00"),
            shipping_cny=Decimal("0.00"),
        )
        res = self.service.evaluate_item_quota("BUYER-03", item)
        self.assertFalse(res.eligible)
        self.assertEqual(res.reason_code, "EXCEEDS_ANNUAL_QUOTA")
        self.assertEqual(res.annual_remaining_after_cny, Decimal("200.00"))

    def test_sqlite_wal_consume_quota_idempotency_and_epoch_bump(self) -> None:
        self.assertEqual(self.store.journal_mode(), "wal")
        items = [
            DutyLineItem("SKU-1", "33049900", Decimal("300.00"), Decimal("10.00")),
            DutyLineItem("SKU-2", "33049900", Decimal("190.00"), Decimal("0.00")),
        ]
        receipt1 = self.service.consume_quota(
            buyer_id="BUYER-04",
            items=items,
            idempotency_key="ORD-IDEM-001",
            tariff_revision_hash="revhash-001",
        )
        receipt2 = self.service.consume_quota(
            buyer_id="BUYER-04",
            items=items,
            idempotency_key="ORD-IDEM-001",
            tariff_revision_hash="revhash-001",
        )
        self.assertEqual(receipt1.reservation_id, receipt2.reservation_id)
        self.assertEqual(receipt1.new_annual_used_cny, Decimal("500.00"))
        self.assertEqual(receipt1.new_quota_epoch, 2)
        snap = self.service.get_or_init_buyer_quota("BUYER-04")
        self.assertEqual(snap.annual_used_cny, Decimal("500.00"))
        self.assertEqual(
            sum((a.allocated_amount_cny for a in receipt1.allocations), Decimal("0.00")),
            receipt1.duty_total_cny,
        )

    def test_rejects_consumption_exceeding_remaining_quota(self) -> None:
        self.service.seed_buyer_usage("BUYER-05", Decimal("25900.00"))
        items = [DutyLineItem("SKU-X", "33049900", Decimal("200.00"), Decimal("0.00"))]
        with self.assertRaises(CustomsQuotaExceededError):
            self.service.consume_quota("BUYER-05", items, "ORD-FAIL-1", "revhash-001")


if __name__ == "__main__":
    unittest.main()
