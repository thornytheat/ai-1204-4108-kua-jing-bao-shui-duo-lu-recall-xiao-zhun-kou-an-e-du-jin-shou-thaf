"""Unit tests for M4 tariff_contraband_gate including TRAP-19 arbitration and TRAP-25 window overlap."""

from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from crossborder_duty_recall.core import CustomsStore, TariffWindowOverlapError
from crossborder_duty_recall.tariff_contraband_gate import (
    TariffContrabandGateService,
    TariffRuleSpec,
)


def _rule(
    rule_id: str,
    hs_code: str = "33049900",
    port_code: str = "*",
    origin_country: str = "*",
    sku_id: str | None = None,
    rule_type: str = "POSITIVE_LIST_ALLOW",
    severity: str = "POSITIVE_LIST_REQUIRED",
    vat_rate: str = "0.13",
    consumption_tax_rate: str = "0.00",
    effective_from: str = "2026-01-01",
    effective_to: str = "2026-12-31",
    reason: str = "rule",
) -> TariffRuleSpec:
    return TariffRuleSpec(
        rule_id=rule_id,
        port_code=port_code,
        hs_code=hs_code,
        origin_country=origin_country,
        sku_id=sku_id,
        rule_type=rule_type,
        severity=severity,
        vat_rate=Decimal(vat_rate),
        consumption_tax_rate=Decimal(consumption_tax_rate),
        effective_from=effective_from,
        effective_to=effective_to,
        reason=reason,
    )


class TestTariffContrabandGate(unittest.TestCase):
    """Tests effective-window overlap rejection (TRAP-25) and priority arbitration (TRAP-19)."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = CustomsStore(Path(self.tmpdir.name) / "tariff.sqlite3")
        self.service = TariffContrabandGateService(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_rejects_overlapping_effective_windows_trap25(self) -> None:
        """TRAP-25: Overlapping effective date windows for identical scope must raise error."""
        rules = [
            _rule("R-WIN-1", effective_from="2026-01-01", effective_to="2026-07-15"),
            _rule("R-WIN-2", effective_from="2026-07-01", effective_to="2026-12-31"),
        ]
        with self.assertRaises(TariffWindowOverlapError):
            self.service.publish_revision("REV-OVERLAP", rules)
        self.assertIsNone(self.service.get_active_revision())

    def test_allows_adjacent_non_overlapping_windows(self) -> None:
        rules = [
            _rule("R-H1", effective_from="2026-01-01", effective_to="2026-06-30", consumption_tax_rate="0.00"),
            _rule("R-H2", effective_from="2026-07-01", effective_to="2026-12-31", consumption_tax_rate="0.15"),
        ]
        receipt = self.service.publish_revision("REV-SPLIT", rules)
        self.assertEqual(receipt.rules_published, 2)
        v_h1 = self.service.evaluate_candidate("SKU-1", "NGB_BEILUN", "33049900", "JP", "2026-06-30")
        v_h2 = self.service.evaluate_candidate("SKU-1", "NGB_BEILUN", "33049900", "JP", "2026-07-01")
        self.assertEqual(v_h1.consumption_tax_rate, Decimal("0.00"))
        self.assertEqual(v_h2.consumption_tax_rate, Decimal("0.15"))

    def test_arbitrates_hard_embargo_over_positive_list_trap19(self) -> None:
        """TRAP-19: HARD_EMBARGO must deterministically override broader POSITIVE_LIST_ALLOW."""
        rules = [
            _rule("POS-3304", hs_code="33049900", rule_type="POSITIVE_LIST_ALLOW", severity="POSITIVE_LIST_REQUIRED"),
            _rule(
                "EMB-JPFK",
                hs_code="3304",
                origin_country="JP-FK",
                rule_type="HARD_BLOCK",
                severity="HARD_EMBARGO",
                reason="受限产区禁售",
            ),
        ]
        self.service.publish_revision("REV-CONFLICT", rules)
        verdict = self.service.evaluate_candidate("SKU-MASK", "NGB_BEILUN", "33049900", "JP-FK", "2026-06-15")
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.decision_code, "HARD_EMBARGO")
        self.assertEqual(verdict.trace.winning_rule_id, "EMB-JPFK")
        self.assertIn("POS-3304", verdict.trace.shadowed_rule_ids)

    def test_arbitrates_sku_quarantine_hold_and_records_shadowed_rules_trap19(self) -> None:
        """TRAP-19: SKU quarantine hold overrides positive list and traces all shadowed rules."""
        rules = [
            _rule("POS-ALL", hs_code="33049900", rule_type="POSITIVE_LIST_ALLOW", severity="POSITIVE_LIST_REQUIRED"),
            _rule(
                "QUAR-SKU-9",
                port_code="NGB_BEILUN",
                hs_code="33049900",
                origin_country="KR",
                sku_id="SKU-9",
                rule_type="QUARANTINE_BLOCK",
                severity="QUARANTINE_HOLD",
                reason="抽检待核放",
            ),
        ]
        self.service.publish_revision("REV-QUAR", rules)
        blocked = self.service.evaluate_candidate("SKU-9", "NGB_BEILUN", "33049900", "KR", "2026-06-15")
        other_port = self.service.evaluate_candidate("SKU-9", "SZX_QIANHAI", "33049900", "KR", "2026-06-15")
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.decision_code, "QUARANTINE_HOLD")
        self.assertEqual(blocked.trace.shadowed_rule_ids, ("POS-ALL",))
        self.assertTrue(other_port.allowed)

    def test_fail_closed_for_unlisted_hs_code(self) -> None:
        self.service.publish_revision("REV-MIN", [_rule("POS-3304", hs_code="33049900")])
        verdict = self.service.evaluate_candidate("SKU-DRONE", "NGB_BEILUN", "88062200", "US", "2026-06-15")
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.decision_code, "NOT_IN_POSITIVE_LIST")

    def test_revision_publish_updates_active_hash_in_sqlite_wal(self) -> None:
        r1 = self.service.publish_revision("REV-1", [_rule("P1", hs_code="33049900")])
        r2 = self.service.publish_revision("REV-2", [_rule("P2", hs_code="19011010")])
        self.assertNotEqual(r1.revision.revision_hash, r2.revision.revision_hash)
        self.assertEqual(r2.previous_revision_hash, r1.revision.revision_hash)
        active = self.service.get_active_revision()
        assert active is not None
        self.assertEqual(active.revision_id, "REV-2")


if __name__ == "__main__":
    unittest.main()
