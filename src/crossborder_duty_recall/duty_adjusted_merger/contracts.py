"""Public contracts for landed-cost duty-adjusted reranking and empty-safe metrics."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from crossborder_duty_recall.bonded_recall_calibrator.contracts import CalibratedCandidate
from crossborder_duty_recall.customs_clearance_check.contracts import ClearanceVerdict
from crossborder_duty_recall.hs_intent_mapper.contracts import HsIntentResult


@dataclass(frozen=True)
class DutyRerankConfig:
    """Weights controlling landed-cost duty-adjusted utility reranking."""

    recall_weight: float = 0.50
    intent_weight: float = 0.22
    duty_penalty_weight: float = 0.18
    stock_headroom_weight: float = 0.10
    max_duty_ratio_cap: float = 0.45

    def validate(self) -> None:
        weights = (
            self.recall_weight,
            self.intent_weight,
            self.duty_penalty_weight,
            self.stock_headroom_weight,
        )
        if any(w < 0.0 for w in weights):
            raise ValueError("Rerank weights must be non-negative")
        if self.max_duty_ratio_cap <= 0.0:
            raise ValueError("max_duty_ratio_cap must be positive")


@dataclass(frozen=True)
class RankedBorderItem:
    """Purchasable cross-border SKU ranked by duty-adjusted utility."""

    final_rank: int
    sku_id: str
    title: str
    hs_code: str
    port_code: str
    warehouse_id: str
    declared_price_cny: Decimal
    shipping_cny: Decimal
    estimated_duty_cny: Decimal
    landed_total_cny: Decimal
    composite_tax_rate: Decimal
    duty_ratio: float
    fused_recall_score: float
    hs_alignment_score: float
    final_utility_score: float
    fits_cumulative_quota: bool
    tariff_revision_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "final_rank": self.final_rank,
            "sku_id": self.sku_id,
            "title": self.title,
            "hs_code": self.hs_code,
            "port_code": self.port_code,
            "warehouse_id": self.warehouse_id,
            "declared_price_cny": str(self.declared_price_cny),
            "shipping_cny": str(self.shipping_cny),
            "estimated_duty_cny": str(self.estimated_duty_cny),
            "landed_total_cny": str(self.landed_total_cny),
            "composite_tax_rate": str(self.composite_tax_rate),
            "duty_ratio": round(self.duty_ratio, 6),
            "fused_recall_score": round(self.fused_recall_score, 6),
            "hs_alignment_score": round(self.hs_alignment_score, 6),
            "final_utility_score": round(self.final_utility_score, 6),
            "fits_cumulative_quota": self.fits_cumulative_quota,
            "tariff_revision_hash": self.tariff_revision_hash,
        }


@dataclass(frozen=True)
class BlockedBorderItem:
    """Candidate removed from purchasable output due to embargo, port, stock, or quota."""

    sku_id: str
    title: str
    hs_code: str
    port_code: str
    block_stage: str
    reason_code: str
    reason_detail: str
    tariff_revision_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "title": self.title,
            "hs_code": self.hs_code,
            "port_code": self.port_code,
            "block_stage": self.block_stage,
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "tariff_revision_hash": self.tariff_revision_hash,
        }


@dataclass(frozen=True)
class RecallQualityMetrics:
    """Safe IR evaluation metrics resilient to empty-eligible and zero-relevant sets (TRAP-43)."""

    status: str
    eval_k: int
    total_candidates: int
    eligible_count: int
    relevant_total: int
    pass_through_rate: float
    precision_at_k: float
    recall_at_k: float
    ndcg_at_k: float
    mrr: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "eval_k": self.eval_k,
            "total_candidates": self.total_candidates,
            "eligible_count": self.eligible_count,
            "relevant_total": self.relevant_total,
            "pass_through_rate": round(self.pass_through_rate, 6),
            "precision_at_k": round(self.precision_at_k, 6),
            "recall_at_k": round(self.recall_at_k, 6),
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "mrr": round(self.mrr, 6),
        }


@dataclass(frozen=True)
class DutyMergeRequest:
    """Inputs required to merge calibrated recall candidates with clearance verdicts."""

    buyer_id: str
    candidates: tuple[CalibratedCandidate, ...]
    verdicts: tuple[ClearanceVerdict, ...]
    intent: HsIntentResult
    ground_truth_relevant_skus: tuple[str, ...] = ()
    top_k: int = 10


@dataclass(frozen=True)
class DutyMergeResult:
    """Final merged cross-border purchasable recall list, blocked items, and safe IR metrics."""

    buyer_id: str
    tariff_revision_id: str
    tariff_revision_hash: str
    buyer_quota_epoch: int
    buyer_annual_remaining_cny: Decimal
    ranked_items: tuple[RankedBorderItem, ...] = field(default_factory=tuple)
    blocked_items: tuple[BlockedBorderItem, ...] = field(default_factory=tuple)
    metrics: RecallQualityMetrics | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "buyer_id": self.buyer_id,
            "tariff_revision_id": self.tariff_revision_id,
            "tariff_revision_hash": self.tariff_revision_hash,
            "buyer_quota_epoch": self.buyer_quota_epoch,
            "buyer_annual_remaining_cny": str(self.buyer_annual_remaining_cny),
            "ranked_items": [item.to_dict() for item in self.ranked_items],
            "blocked_items": [item.to_dict() for item in self.blocked_items],
            "metrics": self.metrics.to_dict() if self.metrics else None,
        }
