"""Unit tests for M1 hs_intent_mapper including TRAP-44 OOD rejection."""

from __future__ import annotations

import unittest

from crossborder_duty_recall.hs_intent_mapper import (
    HsIntentMapperService,
    HsIntentRequest,
    HsTaxonomyEntry,
    IntentCalibrationParams,
)


class TestHsIntentMapper(unittest.TestCase):
    """Tests calibrated HS tariff intent classification and OOD gating (TRAP-44)."""

    def setUp(self) -> None:
        self.service = HsIntentMapperService()

    def test_maps_known_skincare_query_with_calibrated_prob(self) -> None:
        res = self.service.map_intent(
            HsIntentRequest(query_text="日本 敏感肌 玻尿酸 保湿精华液 50ml")
        )
        self.assertFalse(res.is_ood_rejected)
        self.assertEqual(res.primary_hs_code, "33049900")
        self.assertGreater(res.primary_confidence, 0.55)
        self.assertLess(res.normalized_entropy, 0.72)
        self.assertIsNone(res.ood_rejection)

    def test_maps_infant_formula_and_wine_queries(self) -> None:
        formula = self.service.map_intent(
            HsIntentRequest(query_text="新西兰爱他美婴幼儿配方奶粉3段")
        )
        wine = self.service.map_intent(
            HsIntentRequest(query_text="法国波尔多赤霞珠干红葡萄酒")
        )
        self.assertFalse(formula.is_ood_rejected)
        self.assertEqual(formula.primary_hs_code, "19011010")
        self.assertFalse(wine.is_ood_rejected)
        self.assertEqual(wine.primary_hs_code, "22042100")

    def test_rejects_ood_unknown_commodity_trap44(self) -> None:
        """TRAP-44: Unknown out-of-distribution goods must be rejected instead of forced top-1."""
        res = self.service.map_intent(
            HsIntentRequest(query_text="量子态反重力反应堆核心部件 999kW 实验级")
        )
        self.assertTrue(res.is_ood_rejected)
        self.assertIsNone(res.primary_hs_code)
        self.assertIsNotNone(res.ood_rejection)
        assert res.ood_rejection is not None
        self.assertEqual(res.ood_rejection.reason_code, "OOD_NO_TAXONOMY_SIGNAL")

    def test_rejects_ambiguous_multi_category_low_margin_trap44(self) -> None:
        """TRAP-44: Ambiguous mixed-category query with small top-2 margin must trigger OOD rejection."""
        strict_service = HsIntentMapperService(
            params=IntentCalibrationParams(
                temperature=1.0,
                min_confidence=0.60,
                max_normalized_entropy=0.65,
                min_top2_margin=0.25,
            )
        )
        res = strict_service.map_intent(
            HsIntentRequest(query_text="奶粉 红酒 咖啡机")
        )
        self.assertTrue(res.is_ood_rejected)
        self.assertIsNone(res.primary_hs_code)
        self.assertIsNotNone(res.ood_rejection)
        assert res.ood_rejection is not None
        self.assertIn(
            res.ood_rejection.reason_code,
            {"OOD_LOW_CONFIDENCE", "OOD_HIGH_ENTROPY", "OOD_AMBIGUOUS_MARGIN"},
        )

    def test_hs_alignment_exact_chapter_and_mismatch_scores(self) -> None:
        res = self.service.map_intent(
            HsIntentRequest(query_text="敏感肌 玻尿酸 保湿精华液")
        )
        exact = self.service.compute_hs_alignment(res, "33049900")
        same_heading = self.service.compute_hs_alignment(res, "33041000")
        unrelated = self.service.compute_hs_alignment(res, "85094090")
        self.assertGreater(exact, same_heading)
        self.assertGreater(same_heading, unrelated)

    def test_batch_mapping_and_ood_statistics_tracking(self) -> None:
        self.service.register_entry(
            HsTaxonomyEntry(
                hs_code="91021100",
                category_name="quartz_wristwatches",
                chapter="91",
                keywords=("石英表", "腕表", "手表"),
                synonyms=("wristwatch", "quartz"),
            )
        )
        outputs = self.service.map_batch(
            [
                HsIntentRequest(query_text="瑞士石英表腕表"),
                HsIntentRequest(query_text="未知超导磁悬浮线圈"),
            ]
        )
        self.assertEqual(len(outputs), 2)
        self.assertEqual(outputs[0].primary_hs_code, "91021100")
        self.assertTrue(outputs[1].is_ood_rejected)
        stats = self.service.ood_statistics()
        self.assertEqual(stats["total_requests"], 2)
        self.assertEqual(stats["ood_rejections"], 1)
        self.assertAlmostEqual(stats["ood_rejection_rate"], 0.5)


if __name__ == "__main__":
    unittest.main()
