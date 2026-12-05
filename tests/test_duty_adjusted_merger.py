"""Unit tests for M6 duty_adjusted_merger including TRAP-43 empty-safe IR metrics."""

from __future__ import annotations

import math
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from crossborder_duty_recall.bonded_recall_calibrator import CalibratedCandidate
from crossborder_duty_recall.core import CustomsStore
from crossborder_duty_recall.customs_clearance_check import ClearanceVerdict
from crossborder_duty_recall.duty_adjusted_merger import (
    DutyAdjustedMergerService,
    DutyMergeRequest,
)
from crossborder_duty_recall.hs_intent_mapper import (
    HsClassificationCandidate,
    HsIntentResult,
)
from crossborder_duty_recall.port_quota_enforcer import PortQuotaEnforcerService


def _cal_cand(
    sku_id: str,
    hs_code: str = "33049900",
    price: str = "300.00",
    fused_score: float = 0.80,
    stock_qty: int = 200,
) -> CalibratedCandidate:
    return CalibratedCandidate(
        sku_id=sku_id,
        title=f"Product {sku_id}",
        hs_code=hs_code,
        origin_country="JP",
        port_code="NGB_BEILUN",
        warehouse_id="WH-NGB-01",
        customs_mode="1210",
        declared_price_cny=Decimal(price),
        shipping_cny=Decimal("0.00"),
        stock_qty=stock_qty,
        requires_cold_chain=False,
        rrf_score=fused_score,
        calibrated_channel_score=fused_score,
        fused_score=fused_score,
        channel_ranks={"lexical_search": 1},
        channel_calibrated_scores={"lexical_search": fused_score},
        fused_rank=1,
    )


def _verdict(
    sku_id: str,
    cleared: bool = True,
    duty_cny: str = "27.30",
    landed_cny: str = "327.30",
    composite_rate: str = "0.091000",
    reason_code: str = "CLEARANCE_APPROVED",
    block_stage: str | None = None,
) -> ClearanceVerdict:
    return ClearanceVerdict(
        sku_id=sku_id,
        port_code="NGB_BEILUN",
        hs_code="33049900",
        buyer_id="BUYER-M6",
        cleared=cleared,
        block_stage=block_stage,
        reason_code=reason_code,
        reason_detail="detail",
        tariff_revision_id="REV-1",
        tariff_revision_hash="hash-rev-1",
        buyer_quota_epoch=1,
        vat_rate=Decimal("0.13"),
        consumption_tax_rate=Decimal("0.00"),
        composite_tax_rate=Decimal(composite_rate),
        estimated_duty_cny=Decimal(duty_cny),
        landed_total_cny=Decimal(landed_cny),
        winning_rule_id="POS-3304",
        from_cache=False,
    )


def _intent(hs_code: str = "33049900") -> HsIntentResult:
    return HsIntentResult(
        query_text="保湿精华",
        is_ood_rejected=False,
        primary_hs_code=hs_code,
        primary_category="general_skincare_serum",
        primary_confidence=0.88,
        normalized_entropy=0.22,
        top2_margin=0.70,
        candidates=(
            HsClassificationCandidate(
                hs_code=hs_code,
                category_name="general_skincare_serum",
                raw_logit=5.0,
                calibrated_prob=0.88,
                matched_terms=("精华", "保湿"),
            ),
        ),
        ood_rejection=None,
    )


class TestDutyAdjustedMerger(unittest.TestCase):
    """Tests duty-adjusted reranking and empty-eligible/zero-relevant safe metrics (TRAP-43)."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = CustomsStore(Path(self.tmpdir.name) / "merger.sqlite3")
        self.quota = PortQuotaEnforcerService(self.store)
        self.service = DutyAdjustedMergerService(self.quota)

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_zero_eligible_recall_returns_safe_finite_metrics_trap43(self) -> None:
        """TRAP-43: When all candidates are blocked, metrics must return EMPTY_ELIGIBLE with finite 0.0."""
        cands = (_cal_cand("SKU-BLOCK-1"), _cal_cand("SKU-BLOCK-2"))
        verdicts = (
            _verdict("SKU-BLOCK-1", cleared=False, reason_code="HARD_EMBARGO", block_stage="TARIFF_CONTRABAND"),
            _verdict("SKU-BLOCK-2", cleared=False, reason_code="EXCEEDS_ANNUAL_QUOTA", block_stage="BUYER_QUOTA"),
        )
        res = self.service.merge_recall(
            DutyMergeRequest(
                buyer_id="BUYER-M6",
                candidates=cands,
                verdicts=verdicts,
                intent=_intent(),
                ground_truth_relevant_skus=("SKU-BLOCK-1",),
                top_k=5,
            )
        )
        self.assertEqual(len(res.ranked_items), 0)
        self.assertEqual(len(res.blocked_items), 2)
        assert res.metrics is not None
        self.assertEqual(res.metrics.status, "EMPTY_ELIGIBLE")
        for val in (
            res.metrics.ndcg_at_k,
            res.metrics.precision_at_k,
            res.metrics.recall_at_k,
            res.metrics.mrr,
            res.metrics.pass_through_rate,
        ):
            self.assertTrue(math.isfinite(val))
            self.assertEqual(val, 0.0)

    def test_zero_relevant_ground_truth_returns_safe_metrics_trap43(self) -> None:
        """TRAP-43: Empty ground-truth relevant list must return NO_RELEVANT_GROUND_TRUTH without ZeroDivisionError."""
        cands = (_cal_cand("SKU-OK-1"),)
        verdicts = (_verdict("SKU-OK-1", cleared=True),)
        res = self.service.merge_recall(
            DutyMergeRequest(
                buyer_id="BUYER-M6",
                candidates=cands,
                verdicts=verdicts,
                intent=_intent(),
                ground_truth_relevant_skus=(),
                top_k=5,
            )
        )
        assert res.metrics is not None
        self.assertEqual(res.metrics.status, "NO_RELEVANT_GROUND_TRUTH")
        self.assertEqual(res.metrics.pass_through_rate, 1.0)
        self.assertEqual(res.metrics.ndcg_at_k, 0.0)
        self.assertEqual(res.metrics.recall_at_k, 0.0)

    def test_low_duty_item_outranks_high_consumption_tax_item_when_equal_recall(self) -> None:
        cands = (
            _cal_cand("SKU-HIGH-DUTY", hs_code="33049900", price="1000.00", fused_score=0.80),
            _cal_cand("SKU-LOW-DUTY", hs_code="33049900", price="1000.00", fused_score=0.80),
        )
        verdicts = (
            _verdict("SKU-HIGH-DUTY", duty_cny="230.59", landed_cny="1230.59", composite_rate="0.230588"),
            _verdict("SKU-LOW-DUTY", duty_cny="91.00", landed_cny="1091.00", composite_rate="0.091000"),
        )
        res = self.service.merge_recall(
            DutyMergeRequest(
                buyer_id="BUYER-M6",
                candidates=cands,
                verdicts=verdicts,
                intent=_intent(),
                ground_truth_relevant_skus=("SKU-LOW-DUTY",),
            )
        )
        self.assertEqual(res.ranked_items[0].sku_id, "SKU-LOW-DUTY")
        self.assertGreater(
            res.ranked_items[0].final_utility_score,
            res.ranked_items[1].final_utility_score,
        )

    def test_annotates_cumulative_quota_affordability_prefix(self) -> None:
        self.quota.seed_buyer_usage("BUYER-TIGHT", Decimal("25500.00"))
        cands = (
            _cal_cand("SKU-1", price="300.00", fused_score=0.90),
            _cal_cand("SKU-2", price="300.00", fused_score=0.85),
        )
        verdicts = (
            _verdict("SKU-1", duty_cny="27.30", landed_cny="327.30"),
            _verdict("SKU-2", duty_cny="27.30", landed_cny="327.30"),
        )
        res = self.service.merge_recall(
            DutyMergeRequest(
                buyer_id="BUYER-TIGHT",
                candidates=cands,
                verdicts=verdicts,
                intent=_intent(),
            )
        )
        self.assertTrue(res.ranked_items[0].fits_cumulative_quota)
        self.assertFalse(res.ranked_items[1].fits_cumulative_quota)
        summary = self.service.summarize_duty_savings(res)
        self.assertEqual(summary["affordable_prefix_count"], 1)

    def test_computes_accurate_ndcg_mrr_precision_recall_for_normal_case(self) -> None:
        cands = (
            _cal_cand("SKU-1", fused_score=0.95),
            _cal_cand("SKU-2", fused_score=0.80),
            _cal_cand("SKU-3", fused_score=0.70),
        )
        verdicts = tuple(_verdict(c.sku_id) for c in cands)
        res = self.service.merge_recall(
            DutyMergeRequest(
                buyer_id="BUYER-M6",
                candidates=cands,
                verdicts=verdicts,
                intent=_intent(),
                ground_truth_relevant_skus=("SKU-1", "SKU-3"),
                top_k=3,
            )
        )
        assert res.metrics is not None
        self.assertEqual(res.metrics.status, "OK")
        self.assertAlmostEqual(res.metrics.mrr, 1.0)
        self.assertAlmostEqual(res.metrics.recall_at_k, 1.0)
        self.assertAlmostEqual(res.metrics.precision_at_k, 2.0 / 3.0, places=5)
        self.assertGreater(res.metrics.ndcg_at_k, 0.90)

    def test_empty_input_candidates_returns_empty_input_status(self) -> None:
        res = self.service.merge_recall(
            DutyMergeRequest(
                buyer_id="BUYER-M6",
                candidates=(),
                verdicts=(),
                intent=_intent(),
                ground_truth_relevant_skus=("SKU-1",),
            )
        )
        assert res.metrics is not None
        self.assertEqual(res.metrics.status, "EMPTY_INPUT")
        self.assertEqual(res.metrics.pass_through_rate, 0.0)


if __name__ == "__main__":
    unittest.main()
