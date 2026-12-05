"""Service facade for duty-adjusted reranking and empty-safe IR metric evaluation."""

from __future__ import annotations

from typing import Any

from crossborder_duty_recall.duty_adjusted_merger.contracts import (
    DutyMergeRequest,
    DutyMergeResult,
    DutyRerankConfig,
)
from crossborder_duty_recall.duty_adjusted_merger.landed_cost_reranker import (
    evaluate_recall_metrics_safe,
    merge_and_rerank_candidates,
)
from crossborder_duty_recall.port_quota_enforcer.service import PortQuotaEnforcerService


class DutyAdjustedMergerService:
    """Reranks customs-cleared recall candidates by duty-adjusted utility and computes safe metrics."""

    def __init__(
        self,
        quota_enforcer: PortQuotaEnforcerService,
        config: DutyRerankConfig | None = None,
    ) -> None:
        self._quota_enforcer = quota_enforcer
        self._config = config or DutyRerankConfig()
        self._config.validate()

    @classmethod
    def from_config(
        cls,
        quota_enforcer: PortQuotaEnforcerService,
        app_config: dict[str, Any],
    ) -> DutyAdjustedMergerService:
        """Instantiate merger service from bonded_ports.json duty_rerank section."""
        sec = app_config.get("duty_rerank", {})
        cfg = DutyRerankConfig(
            recall_weight=float(sec.get("recall_weight", 0.50)),
            intent_weight=float(sec.get("intent_weight", 0.22)),
            duty_penalty_weight=float(sec.get("duty_penalty_weight", 0.18)),
            stock_headroom_weight=float(sec.get("stock_headroom_weight", 0.10)),
            max_duty_ratio_cap=float(sec.get("max_duty_ratio_cap", 0.45)),
        )
        return cls(quota_enforcer=quota_enforcer, config=cfg)

    @property
    def config(self) -> DutyRerankConfig:
        """Return active duty-rerank weight configuration."""
        return self._config

    def merge_recall(self, request: DutyMergeRequest) -> DutyMergeResult:
        """Merge calibrated recall hits with clearance verdicts under buyer remaining quota."""
        quota_snapshot = self._quota_enforcer.get_or_init_buyer_quota(request.buyer_id)
        ranked, blocked = merge_and_rerank_candidates(
            candidates=request.candidates,
            verdicts=request.verdicts,
            intent=request.intent,
            annual_remaining_cny=quota_snapshot.annual_remaining_cny,
            config=self._config,
            top_k=request.top_k,
        )

        metrics = evaluate_recall_metrics_safe(
            ranked_skus=[item.sku_id for item in ranked],
            relevant_skus=request.ground_truth_relevant_skus,
            total_candidates=len(request.candidates),
            eval_k=request.top_k,
        )

        rev_id = request.verdicts[0].tariff_revision_id if request.verdicts else "UNPUBLISHED"
        rev_hash = request.verdicts[0].tariff_revision_hash if request.verdicts else "none"

        return DutyMergeResult(
            buyer_id=request.buyer_id,
            tariff_revision_id=rev_id,
            tariff_revision_hash=rev_hash,
            buyer_quota_epoch=quota_snapshot.quota_epoch,
            buyer_annual_remaining_cny=quota_snapshot.annual_remaining_cny,
            ranked_items=ranked,
            blocked_items=blocked,
            metrics=metrics,
        )

    def summarize_duty_savings(self, result: DutyMergeResult) -> dict[str, Any]:
        """Compute average landed duty ratio and basket affordability summary."""
        if not result.ranked_items:
            return {
                "eligible_items": 0,
                "blocked_items": len(result.blocked_items),
                "mean_duty_ratio": 0.0,
                "affordable_prefix_count": 0,
                "metric_status": result.metrics.status if result.metrics else "UNKNOWN",
            }
        mean_ratio = sum(item.duty_ratio for item in result.ranked_items) / len(result.ranked_items)
        affordable_count = sum(1 for item in result.ranked_items if item.fits_cumulative_quota)
        return {
            "eligible_items": len(result.ranked_items),
            "blocked_items": len(result.blocked_items),
            "mean_duty_ratio": round(mean_ratio, 6),
            "affordable_prefix_count": affordable_count,
            "metric_status": result.metrics.status if result.metrics else "UNKNOWN",
        }
