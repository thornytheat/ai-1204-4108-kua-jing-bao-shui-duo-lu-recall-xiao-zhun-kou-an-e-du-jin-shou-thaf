"""Unit tests for M2 bonded_recall_calibrator including TRAP-50 RRF calibration."""

from __future__ import annotations

import math
import unittest
from decimal import Decimal

from crossborder_duty_recall.bonded_recall_calibrator import (
    BondedRecallCalibratorService,
    CalibrationConfig,
    ChannelFeed,
    ChannelHit,
)


def _hit(
    sku_id: str,
    raw_score: float,
    rank: int,
    port_code: str = "NGB_BEILUN",
    hs_code: str = "33049900",
    stock_qty: int = 100,
) -> ChannelHit:
    return ChannelHit(
        sku_id=sku_id,
        title=f"商品-{sku_id}",
        hs_code=hs_code,
        origin_country="JP",
        port_code=port_code,
        warehouse_id="WH-NGB-01",
        customs_mode="1210",
        declared_price_cny=Decimal("260.00"),
        shipping_cny=Decimal("10.00"),
        stock_qty=stock_qty,
        raw_score=raw_score,
        rank=rank,
    )


class TestBondedRecallCalibrator(unittest.TestCase):
    """Tests cross-channel score calibration and weighted RRF fusion (TRAP-50)."""

    def setUp(self) -> None:
        self.service = BondedRecallCalibratorService(
            CalibrationConfig(
                rrf_k=60,
                channel_weights={
                    "lexical_search": 1.0,
                    "semantic_vector": 1.25,
                    "bonded_warehouse_pop": 0.9,
                },
            )
        )

    def test_prevents_high_magnitude_channel_drowning_semantic_trap50(self) -> None:
        """TRAP-50: Uncalibrated sales volume 10000 must not drown out cosine 0.95 consensus item."""
        feeds = [
            ChannelFeed(
                channel_name="lexical_search",
                score_scale="bm25_raw",
                hits=(
                    _hit("SKU-CONSENSUS", 32.0, 1),
                    _hit("SKU-SECOND", 18.0, 2),
                ),
            ),
            ChannelFeed(
                channel_name="semantic_vector",
                score_scale="cosine_unit",
                hits=(
                    _hit("SKU-CONSENSUS", 0.95, 1),
                    _hit("SKU-SECOND", 0.80, 2),
                ),
            ),
            ChannelFeed(
                channel_name="bonded_warehouse_pop",
                score_scale="sales_30d_raw",
                hits=(
                    _hit("SKU-POP-ONLY", 99999.0, 1),
                    _hit("SKU-CONSENSUS", 500.0, 2),
                ),
            ),
        ]
        summary = self.service.fuse_feeds(feeds)
        self.assertEqual(summary.candidates[0].sku_id, "SKU-CONSENSUS")
        self.assertLessEqual(summary.candidates[0].fused_score, 1.0)
        pop_only = next(c for c in summary.candidates if c.sku_id == "SKU-POP-ONLY")
        self.assertGreater(summary.candidates[0].fused_score, pop_only.fused_score)

    def test_sanitizes_nan_and_inf_scores_safely(self) -> None:
        feeds = [
            ChannelFeed(
                channel_name="lexical_search",
                score_scale="bm25_raw",
                hits=(
                    _hit("SKU-BAD-NAN", float("nan"), 1),
                    _hit("SKU-BAD-INF", float("inf"), 2),
                    _hit("SKU-GOOD", 15.0, 3),
                ),
            )
        ]
        summary = self.service.fuse_feeds(feeds)
        self.assertEqual(summary.sanitized_non_finite_scores, 2)
        self.assertEqual(summary.candidates[0].sku_id, "SKU-GOOD")
        for cand in summary.candidates:
            self.assertTrue(math.isfinite(cand.fused_score))

    def test_handles_constant_score_channel_without_div_zero(self) -> None:
        feeds = [
            ChannelFeed(
                channel_name="bonded_warehouse_pop",
                score_scale="flat",
                hits=(
                    _hit("SKU-A", 100.0, 1),
                    _hit("SKU-B", 100.0, 2),
                    _hit("SKU-C", 100.0, 3),
                ),
            )
        ]
        summary = self.service.fuse_feeds(feeds)
        self.assertEqual([c.sku_id for c in summary.candidates], ["SKU-A", "SKU-B", "SKU-C"])
        self.assertGreater(summary.candidates[0].fused_score, summary.candidates[2].fused_score)

    def test_deterministic_tie_breaking_across_input_permutations(self) -> None:
        hits_a = (_hit("SKU-Z", 10.0, 1), _hit("SKU-A", 10.0, 1))
        hits_b = (_hit("SKU-A", 10.0, 1), _hit("SKU-Z", 10.0, 1))
        res_a = self.service.fuse_feeds([ChannelFeed("lexical_search", "raw", hits_a)])
        res_b = self.service.fuse_feeds([ChannelFeed("lexical_search", "raw", hits_b)])
        self.assertEqual(
            [c.sku_id for c in res_a.candidates],
            [c.sku_id for c in res_b.candidates],
        )
        self.assertEqual(res_a.candidates[0].sku_id, "SKU-A")

    def test_port_filtering_and_top_n_truncation(self) -> None:
        feeds = [
            ChannelFeed(
                channel_name="lexical_search",
                score_scale="bm25",
                hits=(
                    _hit("SKU-NGB-1", 25.0, 1, port_code="NGB_BEILUN"),
                    _hit("SKU-SZX-1", 30.0, 1, port_code="SZX_QIANHAI"),
                    _hit("SKU-NGB-2", 20.0, 2, port_code="NGB_BEILUN"),
                ),
            )
        ]
        summary = self.service.fuse_feeds(feeds, target_port="NGB_BEILUN", top_n=1)
        self.assertEqual(len(summary.candidates), 1)
        self.assertEqual(summary.candidates[0].sku_id, "SKU-NGB-1")
        self.assertEqual(summary.unique_candidates, 2)

    def test_channel_contribution_report_multi_channel_consensus(self) -> None:
        feeds = [
            ChannelFeed("lexical_search", "bm25", (_hit("SKU-1", 20.0, 1),)),
            ChannelFeed("semantic_vector", "cos", (_hit("SKU-1", 0.9, 1), _hit("SKU-2", 0.7, 2))),
        ]
        summary = self.service.fuse_feeds(feeds)
        report = self.service.channel_contribution_report(summary)
        self.assertEqual(report["multi_channel_consensus_count"], 1)
        self.assertEqual(report["top_fused_sku"], "SKU-1")
        self.assertEqual(report["channels"]["semantic_vector"], 2)


if __name__ == "__main__":
    unittest.main()
