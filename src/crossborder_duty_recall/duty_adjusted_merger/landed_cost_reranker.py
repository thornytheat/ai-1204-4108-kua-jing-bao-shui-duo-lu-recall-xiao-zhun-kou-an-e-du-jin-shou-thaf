"""Landed-cost duty-adjusted reranker and empty-eligible / zero-relevant safe evaluator (TRAP-43)."""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Sequence

from crossborder_duty_recall.bonded_recall_calibrator.contracts import CalibratedCandidate
from crossborder_duty_recall.customs_clearance_check.contracts import ClearanceVerdict
from crossborder_duty_recall.duty_adjusted_merger.contracts import (
    BlockedBorderItem,
    DutyRerankConfig,
    RankedBorderItem,
    RecallQualityMetrics,
)
from crossborder_duty_recall.hs_intent_mapper.contracts import HsIntentResult


def hs_intent_alignment(intent: HsIntentResult, hs_code: str) -> float:
    """Compute bounded HS alignment score in [0, 1] without importing sibling internals."""
    if intent.is_ood_rejected or not intent.primary_hs_code:
        return 0.0
    for cand in intent.candidates:
        if cand.hs_code == hs_code:
            return max(0.0, min(1.0, cand.calibrated_prob))
    if hs_code[:4] == intent.primary_hs_code[:4]:
        return max(0.0, min(1.0, intent.primary_confidence * 0.55))
    if hs_code[:2] == intent.primary_hs_code[:2]:
        return max(0.0, min(1.0, intent.primary_confidence * 0.25))
    return 0.05


def compute_duty_adjusted_utility(
    candidate: CalibratedCandidate,
    verdict: ClearanceVerdict,
    intent: HsIntentResult,
    annual_remaining_cny: Decimal,
    config: DutyRerankConfig,
) -> tuple[float, float, float]:
    """Compute (final_utility, duty_ratio, hs_alignment) favoring low-duty, high-intent items."""
    dutiable = candidate.declared_price_cny + candidate.shipping_cny
    if dutiable > Decimal("0.00"):
        duty_ratio = float(verdict.estimated_duty_cny / dutiable)
    else:
        duty_ratio = 0.0
    duty_ratio = max(0.0, duty_ratio)

    normalized_duty_burden = min(1.0, duty_ratio / config.max_duty_ratio_cap)
    duty_efficiency = 1.0 - normalized_duty_burden
    alignment = hs_intent_alignment(intent, candidate.hs_code)

    stock_score = min(1.0, math.log1p(max(candidate.stock_qty, 0)) / math.log1p(500.0))
    if annual_remaining_cny > Decimal("0.00"):
        headroom = max(0.0, min(1.0, 1.0 - float(dutiable / annual_remaining_cny)))
    else:
        headroom = 0.0
    stock_headroom = 0.55 * stock_score + 0.45 * headroom

    utility = (
        config.recall_weight * candidate.fused_score
        + config.intent_weight * alignment
        + config.duty_penalty_weight * duty_efficiency
        + config.stock_headroom_weight * stock_headroom
    )
    return max(0.0, min(1.0, utility)), duty_ratio, alignment


def evaluate_recall_metrics_safe(
    ranked_skus: Sequence[str],
    relevant_skus: Sequence[str],
    total_candidates: int,
    eval_k: int = 10,
) -> RecallQualityMetrics:
    """Compute NDCG@K, Precision@K, Recall@K, MRR safely under empty-eligible or zero-relevant sets (TRAP-43)."""
    k = max(int(eval_k), 1)
    eligible_count = len(ranked_skus)
    rel_set = {sku for sku in relevant_skus if sku}
    relevant_total = len(rel_set)
    pass_through = (eligible_count / total_candidates) if total_candidates > 0 else 0.0

    # TRAP-43: Guard every denominator against empty inputs, zero-eligible recalls, and zero relevant labels.
    if total_candidates <= 0:
        return RecallQualityMetrics(
            status="EMPTY_INPUT",
            eval_k=k,
            total_candidates=0,
            eligible_count=0,
            relevant_total=relevant_total,
            pass_through_rate=0.0,
            precision_at_k=0.0,
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            mrr=0.0,
        )

    if eligible_count == 0:
        return RecallQualityMetrics(
            status="EMPTY_ELIGIBLE",
            eval_k=k,
            total_candidates=total_candidates,
            eligible_count=0,
            relevant_total=relevant_total,
            pass_through_rate=0.0,
            precision_at_k=0.0,
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            mrr=0.0,
        )

    if relevant_total == 0:
        return RecallQualityMetrics(
            status="NO_RELEVANT_GROUND_TRUTH",
            eval_k=k,
            total_candidates=total_candidates,
            eligible_count=eligible_count,
            relevant_total=0,
            pass_through_rate=pass_through,
            precision_at_k=0.0,
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            mrr=0.0,
        )

    top_slice = list(ranked_skus[:k])
    hits = 0
    dcg = 0.0
    mrr = 0.0
    for pos, sku in enumerate(top_slice, start=1):
        if sku in rel_set:
            hits += 1
            dcg += 1.0 / math.log2(pos + 1.0)
            if mrr == 0.0:
                mrr = 1.0 / float(pos)

    ideal_hits = min(relevant_total, k)
    idcg = sum(1.0 / math.log2(pos + 1.0) for pos in range(1, ideal_hits + 1))
    ndcg = (dcg / idcg) if idcg > 0.0 else 0.0
    precision = hits / float(len(top_slice)) if top_slice else 0.0
    recall = hits / float(relevant_total) if relevant_total > 0 else 0.0

    return RecallQualityMetrics(
        status="OK",
        eval_k=k,
        total_candidates=total_candidates,
        eligible_count=eligible_count,
        relevant_total=relevant_total,
        pass_through_rate=pass_through,
        precision_at_k=precision,
        recall_at_k=recall,
        ndcg_at_k=ndcg,
        mrr=mrr,
    )


def merge_and_rerank_candidates(
    candidates: Sequence[CalibratedCandidate],
    verdicts: Sequence[ClearanceVerdict],
    intent: HsIntentResult,
    annual_remaining_cny: Decimal,
    config: DutyRerankConfig,
    top_k: int = 10,
) -> tuple[tuple[RankedBorderItem, ...], tuple[BlockedBorderItem, ...]]:
    """Partition candidates into cleared vs blocked, rerank cleared items, and annotate basket quota fit."""
    config.validate()
    verdict_by_key = {(v.sku_id, v.port_code): v for v in verdicts}
    scored_cleared: list[tuple[float, float, float, CalibratedCandidate, ClearanceVerdict]] = []
    blocked: list[BlockedBorderItem] = []

    for cand in candidates:
        verdict = verdict_by_key.get((cand.sku_id, cand.port_code))
        if verdict is None:
            blocked.append(
                BlockedBorderItem(
                    sku_id=cand.sku_id,
                    title=cand.title,
                    hs_code=cand.hs_code,
                    port_code=cand.port_code,
                    block_stage="CLEARANCE_MISSING",
                    reason_code="MISSING_VERDICT",
                    reason_detail="Candidate lacked a customs clearance verdict",
                    tariff_revision_hash="unknown",
                )
            )
            continue

        if not verdict.cleared:
            blocked.append(
                BlockedBorderItem(
                    sku_id=cand.sku_id,
                    title=cand.title,
                    hs_code=cand.hs_code,
                    port_code=cand.port_code,
                    block_stage=verdict.block_stage or "CUSTOMS_BLOCK",
                    reason_code=verdict.reason_code,
                    reason_detail=verdict.reason_detail,
                    tariff_revision_hash=verdict.tariff_revision_hash,
                )
            )
            continue

        utility, duty_ratio, alignment = compute_duty_adjusted_utility(
            candidate=cand,
            verdict=verdict,
            intent=intent,
            annual_remaining_cny=annual_remaining_cny,
            config=config,
        )
        scored_cleared.append((utility, duty_ratio, alignment, cand, verdict))

    # Deterministic descending utility sort with landed-cost and SKU tie-breaking.
    scored_cleared.sort(
        key=lambda row: (
            -round(row[0], 10),
            row[4].landed_total_cny,
            row[3].sku_id,
        )
    )

    ranked: list[RankedBorderItem] = []
    cumulative_dutiable = Decimal("0.00")
    for idx, (utility, duty_ratio, alignment, cand, verdict) in enumerate(
        scored_cleared[: max(top_k, 0)],
        start=1,
    ):
        item_dutiable = cand.declared_price_cny + cand.shipping_cny
        fits_cumulative = (cumulative_dutiable + item_dutiable) <= annual_remaining_cny
        if fits_cumulative:
            cumulative_dutiable += item_dutiable
        ranked.append(
            RankedBorderItem(
                final_rank=idx,
                sku_id=cand.sku_id,
                title=cand.title,
                hs_code=cand.hs_code,
                port_code=cand.port_code,
                warehouse_id=cand.warehouse_id,
                declared_price_cny=cand.declared_price_cny,
                shipping_cny=cand.shipping_cny,
                estimated_duty_cny=verdict.estimated_duty_cny,
                landed_total_cny=verdict.landed_total_cny,
                composite_tax_rate=verdict.composite_tax_rate,
                duty_ratio=duty_ratio,
                fused_recall_score=cand.fused_score,
                hs_alignment_score=alignment,
                final_utility_score=utility,
                fits_cumulative_quota=fits_cumulative,
                tariff_revision_hash=verdict.tariff_revision_hash,
            )
        )

    return tuple(ranked), tuple(blocked)
