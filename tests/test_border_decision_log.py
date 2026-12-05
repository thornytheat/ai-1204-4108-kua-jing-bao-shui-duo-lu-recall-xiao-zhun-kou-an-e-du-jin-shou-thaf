"""Unit tests for M7 border_decision_log SQLite WAL audit ledger and chain integrity."""

from __future__ import annotations

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from crossborder_duty_recall.border_decision_log import (
    BorderDecisionLogService,
    DecisionAuditQuery,
)
from crossborder_duty_recall.core import CustomsStore
from crossborder_duty_recall.customs_clearance_check import BatchClearanceSummary
from crossborder_duty_recall.duty_adjusted_merger import (
    BlockedBorderItem,
    DutyMergeResult,
    RankedBorderItem,
    RecallQualityMetrics,
)
from crossborder_duty_recall.hs_intent_mapper import HsIntentResult, OodRejectionRecord
from crossborder_duty_recall.port_quota_enforcer import BuyerQuotaSnapshot


def _make_inputs(
    rev_id: str = "REV-1",
    rev_hash: str = "hash-1",
    ranked_skus: tuple[str, ...] = ("SKU-1", "SKU-2"),
    blocked_skus: tuple[str, ...] = ("SKU-BLOCK",),
    ood: bool = False,
) -> tuple[HsIntentResult, BuyerQuotaSnapshot, BatchClearanceSummary, DutyMergeResult]:
    intent = HsIntentResult(
        query_text="测试查询",
        is_ood_rejected=ood,
        primary_hs_code=None if ood else "33049900",
        primary_category=None if ood else "general_skincare_serum",
        primary_confidence=0.2 if ood else 0.9,
        normalized_entropy=0.9 if ood else 0.15,
        top2_margin=0.05 if ood else 0.75,
        ood_rejection=(
            OodRejectionRecord("测试查询", "OOD_NO_TAXONOMY_SIGNAL", 0.2, 0.9, 0.05, 0.0, "no match")
            if ood
            else None
        ),
    )
    quota = BuyerQuotaSnapshot(
        buyer_id="BUYER-LOG-1",
        annual_year=2026,
        annual_limit_cny=Decimal("26000.00"),
        annual_used_cny=Decimal("1000.00"),
        single_order_limit_cny=Decimal("5000.00"),
        quota_epoch=2,
        updated_at="2026-06-15T00:00:00Z",
    )
    clearance = BatchClearanceSummary(
        active_tariff_revision_id=rev_id,
        active_tariff_revision_hash=rev_hash,
        buyer_quota_epoch=2,
        total_checked=len(ranked_skus) + len(blocked_skus),
        cleared_count=len(ranked_skus),
        blocked_count=len(blocked_skus),
        cache_hits=0,
        cache_misses=len(ranked_skus) + len(blocked_skus),
        stale_evictions=0,
        verdicts=(),
    )
    ranked = tuple(
        RankedBorderItem(
            final_rank=i,
            sku_id=sku,
            title=sku,
            hs_code="33049900",
            port_code="NGB_BEILUN",
            warehouse_id="WH-NGB-01",
            declared_price_cny=Decimal("200.00"),
            shipping_cny=Decimal("10.00"),
            estimated_duty_cny=Decimal("19.11"),
            landed_total_cny=Decimal("229.11"),
            composite_tax_rate=Decimal("0.091000"),
            duty_ratio=0.091,
            fused_recall_score=0.85,
            hs_alignment_score=0.9,
            final_utility_score=0.84,
            fits_cumulative_quota=True,
            tariff_revision_hash=rev_hash,
        )
        for i, sku in enumerate(ranked_skus, start=1)
    )
    blocked = tuple(
        BlockedBorderItem(
            sku_id=sku,
            title=sku,
            hs_code="33049900",
            port_code="NGB_BEILUN",
            block_stage="TARIFF_CONTRABAND",
            reason_code="HARD_EMBARGO",
            reason_detail="受限产区禁售",
            tariff_revision_hash=rev_hash,
        )
        for sku in blocked_skus
    )
    metrics = RecallQualityMetrics("OK", 10, len(ranked) + len(blocked), len(ranked), 1, 0.5, 0.5, 1.0, 1.0, 1.0)
    merged = DutyMergeResult(
        buyer_id="BUYER-LOG-1",
        tariff_revision_id=rev_id,
        tariff_revision_hash=rev_hash,
        buyer_quota_epoch=2,
        buyer_annual_remaining_cny=Decimal("25000.00"),
        ranked_items=ranked,
        blocked_items=blocked,
        metrics=metrics,
    )
    return intent, quota, clearance, merged


class TestBorderDecisionLog(unittest.TestCase):
    """Tests SQLite WAL decision logging, tamper-evident chain verification, and revision diffing."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "decisions.sqlite3"
        self.manifest_dir = Path(self.tmpdir.name) / "manifests"
        self.store = CustomsStore(self.db_path)
        self.service = BorderDecisionLogService(self.store, manifest_dir=self.manifest_dir)

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_records_cross_module_decision_and_rejection_receipts(self) -> None:
        intent, quota, clearance, merged = _make_inputs()
        rec = self.service.record_decision(
            buyer_id="BUYER-LOG-1",
            port_code="NGB_BEILUN",
            query_text="保湿精华",
            intent=intent,
            quota_snapshot=quota,
            clearance_summary=clearance,
            merge_result=merged,
        )
        self.assertEqual(rec.eligible_count, 2)
        self.assertEqual(rec.blocked_count, 1)
        self.assertEqual(len(rec.rejection_receipts), 1)
        self.assertEqual(rec.rejection_receipts[0].reason_code, "HARD_EMBARGO")
        report = self.service.verify_integrity()
        self.assertTrue(report.is_intact)
        self.assertEqual(report.valid_records, 1)

    def test_tamper_evident_chain_detects_sqlite_payload_corruption(self) -> None:
        intent, quota, clearance, merged = _make_inputs()
        rec = self.service.record_decision(
            "BUYER-LOG-1", "NGB_BEILUN", "q1", intent, quota, clearance, merged
        )
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE border_decision_logs SET payload_json = ? WHERE decision_id = ?",
                (json.dumps({"tampered": True}), rec.decision_id),
            )
        report = self.service.verify_integrity()
        self.assertFalse(report.is_intact)
        self.assertIn(rec.decision_id, report.corrupted_decision_ids)

    def test_compares_revision_impact_newly_blocked_skus(self) -> None:
        i1, q1, c1, m1 = _make_inputs("REV-1", "hash-1", ("SKU-1", "SKU-2"), ())
        i2, q2, c2, m2 = _make_inputs("REV-2", "hash-2", ("SKU-1",), ("SKU-2",))
        d1 = self.service.record_decision("BUYER-LOG-1", "NGB_BEILUN", "q", i1, q1, c1, m1)
        d2 = self.service.record_decision("BUYER-LOG-1", "NGB_BEILUN", "q", i2, q2, c2, m2)
        diff = self.service.compare_decisions(d1.decision_id, d2.decision_id)
        self.assertEqual(diff.newly_blocked_skus, ("SKU-2",))
        self.assertEqual(diff.retained_cleared_skus, ("SKU-1",))

    def test_queries_by_buyer_port_revision_and_ood_flag(self) -> None:
        i1, q1, c1, m1 = _make_inputs("REV-1", "hash-1", ("SKU-1",), (), ood=False)
        i2, q2, c2, m2 = _make_inputs("REV-2", "hash-2", (), (), ood=True)
        self.service.record_decision("BUYER-A", "NGB_BEILUN", "q1", i1, q1, c1, m1)
        self.service.record_decision("BUYER-B", "SZX_QIANHAI", "q2", i2, q2, c2, m2)

        ood_rows = self.service.query_decisions(DecisionAuditQuery(only_ood_rejected=True))
        self.assertEqual(len(ood_rows), 1)
        self.assertEqual(ood_rows[0].buyer_id, "BUYER-B")
        self.assertEqual(ood_rows[0].rejection_receipts[0].stage, "HS_INTENT_OOD")

        rev_rows = self.service.query_decisions(DecisionAuditQuery(tariff_revision_hash="hash-1"))
        self.assertEqual(len(rev_rows), 1)
        self.assertEqual(rev_rows[0].buyer_id, "BUYER-A")

    def test_exports_atomic_json_manifest_file(self) -> None:
        intent, quota, clearance, merged = _make_inputs()
        rec = self.service.record_decision(
            "BUYER-LOG-1", "NGB_BEILUN", "q-manifest", intent, quota, clearance, merged
        )
        manifest_path = self.manifest_dir / f"{rec.decision_id}.json"
        self.assertTrue(manifest_path.is_file())
        parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["decision_id"], rec.decision_id)
        self.assertEqual(parsed["chain_digest"], rec.chain_digest)


if __name__ == "__main__":
    unittest.main()
