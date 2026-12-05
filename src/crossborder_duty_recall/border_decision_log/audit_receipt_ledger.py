"""Tamper-evident decision receipt assembly, chain verification, and revision diffing."""

from __future__ import annotations

from typing import Any, Sequence

from crossborder_duty_recall.border_decision_log.contracts import (
    BorderDecisionRecord,
    DecisionReplayReport,
    RejectionReceipt,
    RevisionImpactSummary,
)
from crossborder_duty_recall.core import canonical_sha256
from crossborder_duty_recall.customs_clearance_check.contracts import BatchClearanceSummary
from crossborder_duty_recall.duty_adjusted_merger.contracts import DutyMergeResult
from crossborder_duty_recall.hs_intent_mapper.contracts import HsIntentResult
from crossborder_duty_recall.port_quota_enforcer.contracts import (
    BuyerQuotaSnapshot,
    QuotaConsumeReceipt,
)


def extract_rejection_receipts(
    intent: HsIntentResult,
    merge_result: DutyMergeResult,
) -> tuple[RejectionReceipt, ...]:
    """Collect structured rejection receipts from HS OOD gating and customs/quota blockers."""
    receipts: list[RejectionReceipt] = []
    if intent.is_ood_rejected and intent.ood_rejection is not None:
        receipts.append(
            RejectionReceipt(
                sku_id="__QUERY_INTENT__",
                stage="HS_INTENT_OOD",
                reason_code=intent.ood_rejection.reason_code,
                detail=intent.ood_rejection.detail,
                tariff_revision_hash=merge_result.tariff_revision_hash,
            )
        )
    for blocked in merge_result.blocked_items:
        receipts.append(
            RejectionReceipt(
                sku_id=blocked.sku_id,
                stage=blocked.block_stage,
                reason_code=blocked.reason_code,
                detail=blocked.reason_detail,
                tariff_revision_hash=blocked.tariff_revision_hash,
            )
        )
    return tuple(receipts)


def build_decision_payload(
    port_code: str,
    intent: HsIntentResult,
    quota_snapshot: BuyerQuotaSnapshot,
    clearance_summary: BatchClearanceSummary,
    merge_result: DutyMergeResult,
    quota_receipt: QuotaConsumeReceipt | None = None,
) -> dict[str, Any]:
    """Assemble cross-module structured audit payload covering M1, M3, M4/M5, and M6."""
    return {
        "port_code": port_code,
        "intent": intent.to_dict(),
        "quota_snapshot": quota_snapshot.to_dict(),
        "quota_consume_receipt": quota_receipt.to_dict() if quota_receipt else None,
        "clearance_stats": {
            "active_tariff_revision_id": clearance_summary.active_tariff_revision_id,
            "active_tariff_revision_hash": clearance_summary.active_tariff_revision_hash,
            "buyer_quota_epoch": clearance_summary.buyer_quota_epoch,
            "total_checked": clearance_summary.total_checked,
            "cleared_count": clearance_summary.cleared_count,
            "blocked_count": clearance_summary.blocked_count,
            "cache_hits": clearance_summary.cache_hits,
            "cache_misses": clearance_summary.cache_misses,
            "stale_evictions": clearance_summary.stale_evictions,
        },
        "ranked_skus": [item.sku_id for item in merge_result.ranked_items],
        "blocked_skus": [item.sku_id for item in merge_result.blocked_items],
        "metrics": merge_result.metrics.to_dict() if merge_result.metrics else None,
    }


def compute_chain_digest(
    previous_digest: str,
    decision_id: str,
    buyer_id: str,
    tariff_revision_hash: str,
    buyer_quota_epoch: int,
    payload: dict[str, Any],
) -> str:
    """Compute SHA-256 tamper-evident chain digest linking each decision to its predecessor."""
    return canonical_sha256(
        {
            "prev": previous_digest,
            "decision_id": decision_id,
            "buyer_id": buyer_id,
            "tariff_revision_hash": tariff_revision_hash,
            "buyer_quota_epoch": buyer_quota_epoch,
            "payload": payload,
        }
    )


def verify_decision_chain(records_in_order: Sequence[BorderDecisionRecord]) -> DecisionReplayReport:
    """Recompute chain digests sequentially to detect tampering or payload mismatch."""
    prev = "GENESIS"
    valid = 0
    corrupted: list[str] = []

    for rec in records_in_order:
        expected = compute_chain_digest(
            previous_digest=prev,
            decision_id=rec.decision_id,
            buyer_id=rec.buyer_id,
            tariff_revision_hash=rec.tariff_revision_hash,
            buyer_quota_epoch=rec.buyer_quota_epoch,
            payload=rec.payload,
        )
        if expected == rec.chain_digest:
            valid += 1
        else:
            corrupted.append(rec.decision_id)
        prev = rec.chain_digest

    return DecisionReplayReport(
        checked_records=len(records_in_order),
        valid_records=valid,
        corrupted_decision_ids=tuple(corrupted),
    )


def diff_revision_decisions(
    baseline: BorderDecisionRecord,
    updated: BorderDecisionRecord,
) -> RevisionImpactSummary:
    """Compare eligible SKU sets between a baseline and updated tariff revision decision."""
    base_ranked = set(baseline.payload.get("ranked_skus", ()))
    upd_ranked = set(updated.payload.get("ranked_skus", ()))
    newly_blocked = tuple(sorted(base_ranked - upd_ranked))
    newly_cleared = tuple(sorted(upd_ranked - base_ranked))
    retained = tuple(sorted(base_ranked & upd_ranked))
    return RevisionImpactSummary(
        baseline_decision_id=baseline.decision_id,
        updated_decision_id=updated.decision_id,
        baseline_revision_hash=baseline.tariff_revision_hash,
        updated_revision_hash=updated.tariff_revision_hash,
        newly_blocked_skus=newly_blocked,
        newly_cleared_skus=newly_cleared,
        retained_cleared_skus=retained,
    )
