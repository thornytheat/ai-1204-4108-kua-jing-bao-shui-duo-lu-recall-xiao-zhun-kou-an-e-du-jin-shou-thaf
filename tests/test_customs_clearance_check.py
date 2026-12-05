"""Unit tests for M5 customs_clearance_check including TRAP-54 revision-hash cache invalidation."""

from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from crossborder_duty_recall.core import (
    ClearanceCacheStaleError,
    CustomsStore,
    load_port_config,
)
from crossborder_duty_recall.customs_clearance_check import (
    ClearanceCandidateInput,
    CustomsClearanceCheckService,
)
from crossborder_duty_recall.port_quota_enforcer import PortQuotaEnforcerService
from crossborder_duty_recall.tariff_contraband_gate import (
    TariffContrabandGateService,
    TariffRuleSpec,
)


def _cand(
    sku_id: str = "SKU-KR-01",
    port_code: str = "NGB_BEILUN",
    warehouse_id: str = "WH-NGB-01",
    hs_code: str = "33049900",
    origin_country: str = "KR",
    price: str = "240.00",
    stock_qty: int = 120,
    cold_chain: bool = False,
) -> ClearanceCandidateInput:
    return ClearanceCandidateInput(
        sku_id=sku_id,
        title=f"Item {sku_id}",
        hs_code=hs_code,
        origin_country=origin_country,
        port_code=port_code,
        warehouse_id=warehouse_id,
        customs_mode="1210",
        declared_price_cny=Decimal(price),
        shipping_cny=Decimal("10.00"),
        stock_qty=stock_qty,
        requires_cold_chain=cold_chain,
    )


class TestCustomsClearanceCheck(unittest.TestCase):
    """Tests bonded port clearance verification and revision-hash cache coherence (TRAP-54)."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = CustomsStore(Path(self.tmpdir.name) / "clearance.sqlite3")
        self.config = load_port_config()
        self.tariff_gate = TariffContrabandGateService(self.store)
        self.quota_enforcer = PortQuotaEnforcerService.from_config(self.store, self.config)
        self.service = CustomsClearanceCheckService(
            store=self.store,
            tariff_gate=self.tariff_gate,
            quota_enforcer=self.quota_enforcer,
            ports_config=self.config,
        )
        self.rev1 = self.tariff_gate.publish_revision(
            "REV-CLEAR-1",
            [
                TariffRuleSpec(
                    rule_id="POS-3304",
                    port_code="*",
                    hs_code="33049900",
                    origin_country="*",
                    sku_id=None,
                    rule_type="POSITIVE_LIST_ALLOW",
                    severity="POSITIVE_LIST_REQUIRED",
                    vat_rate=Decimal("0.13"),
                    consumption_tax_rate=Decimal("0.00"),
                    effective_from="2026-01-01",
                    effective_to="2026-12-31",
                    reason="allow",
                )
            ],
        )

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_invalidates_stale_cache_on_tariff_revision_publish_trap54(self) -> None:
        """TRAP-54: Publishing a new embargo revision must evict stale cleared cache verdicts."""
        candidate = _cand(sku_id="SKU-KR-01")
        v1, ev1 = self.service.verify_candidate(candidate, "BUYER-C1", "2026-06-15")
        self.assertTrue(v1.cleared)
        self.assertFalse(v1.from_cache)
        self.assertEqual(ev1, 0)

        # Publish revision 2 adding quarantine block on SKU-KR-01.
        self.tariff_gate.publish_revision(
            "REV-CLEAR-2",
            [
                TariffRuleSpec(
                    rule_id="POS-3304-R2",
                    port_code="*",
                    hs_code="33049900",
                    origin_country="*",
                    sku_id=None,
                    rule_type="POSITIVE_LIST_ALLOW",
                    severity="POSITIVE_LIST_REQUIRED",
                    vat_rate=Decimal("0.13"),
                    consumption_tax_rate=Decimal("0.00"),
                    effective_from="2026-01-01",
                    effective_to="2026-12-31",
                    reason="allow",
                ),
                TariffRuleSpec(
                    rule_id="QUAR-KR-01",
                    port_code="NGB_BEILUN",
                    hs_code="33049900",
                    origin_country="KR",
                    sku_id="SKU-KR-01",
                    rule_type="QUARANTINE_BLOCK",
                    severity="QUARANTINE_HOLD",
                    vat_rate=Decimal("0.00"),
                    consumption_tax_rate=Decimal("0.00"),
                    effective_from="2026-01-01",
                    effective_to="2026-12-31",
                    reason="抽检暂扣",
                ),
            ],
        )

        v2, ev2 = self.service.verify_candidate(candidate, "BUYER-C1", "2026-06-15")
        self.assertGreaterEqual(ev2, 1)
        self.assertFalse(v2.cleared)
        self.assertEqual(v2.reason_code, "QUARANTINE_HOLD")
        self.assertFalse(v2.from_cache)
        self.assertNotEqual(v2.tariff_revision_hash, v1.tariff_revision_hash)

    def test_strict_cache_lookup_raises_on_revision_mismatch_trap54(self) -> None:
        """TRAP-54: Reading a cached row with a mismatched active revision hash raises ClearanceCacheStaleError."""
        candidate = _cand(sku_id="SKU-STRICT")
        self.service.verify_candidate(candidate, "BUYER-C2", "2026-06-15")
        with self.store.transaction() as conn:
            row = conn.execute("SELECT cache_key FROM clearance_cache LIMIT 1").fetchone()
            assert row is not None
            key = str(row["cache_key"])
        with self.assertRaises(ClearanceCacheStaleError):
            self.service.fetch_cache_entry_strict(
                cache_key=key,
                expected_revision_hash="different_active_hash",
                expected_quota_epoch=1,
            )

    def test_warm_cache_hit_within_same_revision_and_epoch(self) -> None:
        candidate = _cand(sku_id="SKU-WARM")
        batch1 = self.service.verify_batch([candidate], "BUYER-C3", "2026-06-15")
        batch2 = self.service.verify_batch([candidate], "BUYER-C3", "2026-06-15")
        self.assertEqual(batch1.cache_misses, 1)
        self.assertEqual(batch1.cache_hits, 0)
        self.assertEqual(batch2.cache_hits, 1)
        self.assertTrue(batch2.verdicts[0].from_cache)

    def test_blocks_cold_chain_item_at_non_cold_chain_port(self) -> None:
        cand = _cand(
            sku_id="SKU-COLD",
            port_code="CGO_XINZHENG",
            warehouse_id="WH-CGO-01",
            cold_chain=True,
        )
        verdict, _ = self.service.verify_candidate(cand, "BUYER-C4", "2026-06-15")
        self.assertFalse(verdict.cleared)
        self.assertEqual(verdict.block_stage, "PORT_FACILITY")
        self.assertEqual(verdict.reason_code, "COLD_CHAIN_UNAVAILABLE")

    def test_blocks_zero_stock_and_warehouse_mismatch(self) -> None:
        zero_stock = _cand(sku_id="SKU-OOS", stock_qty=0)
        bad_wh = _cand(sku_id="SKU-WH", warehouse_id="WH-SZX-01")
        v_oos, _ = self.service.verify_candidate(zero_stock, "BUYER-C5", "2026-06-15")
        v_wh, _ = self.service.verify_candidate(bad_wh, "BUYER-C5", "2026-06-15")
        self.assertEqual(v_oos.reason_code, "OUT_OF_BONDED_STOCK")
        self.assertEqual(v_wh.reason_code, "WAREHOUSE_PORT_MISMATCH")

    def test_quota_epoch_advance_forces_recomputation(self) -> None:
        cand = _cand(sku_id="SKU-QUOTA-SHIFT", price="600.00")
        v1, _ = self.service.verify_candidate(cand, "BUYER-C6", "2026-06-15")
        self.assertTrue(v1.cleared)
        self.quota_enforcer.seed_buyer_usage("BUYER-C6", Decimal("25800.00"))
        v2, _ = self.service.verify_candidate(cand, "BUYER-C6", "2026-06-15")
        self.assertFalse(v2.cleared)
        self.assertEqual(v2.reason_code, "EXCEEDS_ANNUAL_QUOTA")
        self.assertGreater(v2.buyer_quota_epoch, v1.buyer_quota_epoch)


if __name__ == "__main__":
    unittest.main()
