"""Public contracts for cross-border recall decision audit logs and rejection receipts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RejectionReceipt:
    """Audit receipt explaining why a candidate or query was blocked at a specific stage."""

    sku_id: str
    stage: str
    reason_code: str
    detail: str
    tariff_revision_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "stage": self.stage,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "tariff_revision_hash": self.tariff_revision_hash,
        }


@dataclass(frozen=True)
class BorderDecisionRecord:
    """Immutable cross-module audit envelope persisted in SQLite WAL for every recall call."""

    decision_id: str
    buyer_id: str
    port_code: str
    query_text: str
    tariff_revision_id: str
    tariff_revision_hash: str
    buyer_quota_epoch: int
    eligible_count: int
    blocked_count: int
    ood_rejected: bool
    chain_digest: str
    created_at: str
    rejection_receipts: tuple[RejectionReceipt, ...] = field(default_factory=tuple)
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "buyer_id": self.buyer_id,
            "port_code": self.port_code,
            "query_text": self.query_text,
            "tariff_revision_id": self.tariff_revision_id,
            "tariff_revision_hash": self.tariff_revision_hash,
            "buyer_quota_epoch": self.buyer_quota_epoch,
            "eligible_count": self.eligible_count,
            "blocked_count": self.blocked_count,
            "ood_rejected": self.ood_rejected,
            "chain_digest": self.chain_digest,
            "created_at": self.created_at,
            "rejection_receipts": [r.to_dict() for r in self.rejection_receipts],
            "payload": self.payload,
        }


@dataclass(frozen=True)
class DecisionAuditQuery:
    """Filter criteria for querying persisted cross-border recall decisions."""

    buyer_id: str | None = None
    port_code: str | None = None
    tariff_revision_hash: str | None = None
    only_ood_rejected: bool = False
    limit: int = 20


@dataclass(frozen=True)
class RevisionImpactSummary:
    """Diff comparing recall eligibility outcomes across two tariff revision hashes."""

    baseline_decision_id: str
    updated_decision_id: str
    baseline_revision_hash: str
    updated_revision_hash: str
    newly_blocked_skus: tuple[str, ...]
    newly_cleared_skus: tuple[str, ...]
    retained_cleared_skus: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_decision_id": self.baseline_decision_id,
            "updated_decision_id": self.updated_decision_id,
            "baseline_revision_hash": self.baseline_revision_hash,
            "updated_revision_hash": self.updated_revision_hash,
            "newly_blocked_skus": list(self.newly_blocked_skus),
            "newly_cleared_skus": list(self.newly_cleared_skus),
            "retained_cleared_skus": list(self.retained_cleared_skus),
        }


@dataclass(frozen=True)
class DecisionReplayReport:
    """Verification report checking tamper-evident chain digest integrity over stored records."""

    checked_records: int
    valid_records: int
    corrupted_decision_ids: tuple[str, ...]

    @property
    def is_intact(self) -> bool:
        return len(self.corrupted_decision_ids) == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_records": self.checked_records,
            "valid_records": self.valid_records,
            "corrupted_decision_ids": list(self.corrupted_decision_ids),
            "is_intact": self.is_intact,
        }
