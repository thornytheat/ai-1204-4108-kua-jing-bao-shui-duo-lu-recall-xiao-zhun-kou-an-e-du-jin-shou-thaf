"""SQLite WAL service persisting cross-border recall decision logs and JSON manifests."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from crossborder_duty_recall.border_decision_log.audit_receipt_ledger import (
    build_decision_payload,
    compute_chain_digest,
    diff_revision_decisions,
    extract_rejection_receipts,
    verify_decision_chain,
)
from crossborder_duty_recall.border_decision_log.contracts import (
    BorderDecisionRecord,
    DecisionAuditQuery,
    DecisionReplayReport,
    RejectionReceipt,
    RevisionImpactSummary,
)
from crossborder_duty_recall.core import CustomsStore, canonical_sha256, write_atomic_json
from crossborder_duty_recall.customs_clearance_check.contracts import BatchClearanceSummary
from crossborder_duty_recall.duty_adjusted_merger.contracts import DutyMergeResult
from crossborder_duty_recall.hs_intent_mapper.contracts import HsIntentResult
from crossborder_duty_recall.port_quota_enforcer.contracts import (
    BuyerQuotaSnapshot,
    QuotaConsumeReceipt,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class BorderDecisionLogService:
    """Persists tamper-evident cross-border recall audit logs and rejection receipts in SQLite WAL."""

    def __init__(self, store: CustomsStore, manifest_dir: str | Path | None = None) -> None:
        self._store = store
        self._manifest_dir = Path(manifest_dir) if manifest_dir is not None else None

    def record_decision(
        self,
        buyer_id: str,
        port_code: str,
        query_text: str,
        intent: HsIntentResult,
        quota_snapshot: BuyerQuotaSnapshot,
        clearance_summary: BatchClearanceSummary,
        merge_result: DutyMergeResult,
        quota_receipt: QuotaConsumeReceipt | None = None,
    ) -> BorderDecisionRecord:
        """Persist a full cross-module recall decision record and its rejection receipts."""
        now = _utc_now_iso()
        receipts = extract_rejection_receipts(intent, merge_result)
        payload = build_decision_payload(
            port_code=port_code,
            intent=intent,
            quota_snapshot=quota_snapshot,
            clearance_summary=clearance_summary,
            merge_result=merge_result,
            quota_receipt=quota_receipt,
        )

        with self._store.transaction() as conn:
            prev_row = conn.execute(
                "SELECT chain_digest FROM border_decision_logs ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            prev_digest = str(prev_row["chain_digest"]) if prev_row else "GENESIS"
            seq_row = conn.execute("SELECT COUNT(*) AS cnt FROM border_decision_logs").fetchone()
            seq_num = int(seq_row["cnt"]) + 1 if seq_row else 1

            decision_id = f"BDEC-{seq_num:05d}-" + canonical_sha256(
                {
                    "seq": seq_num,
                    "buyer_id": buyer_id,
                    "rev": merge_result.tariff_revision_hash,
                    "query": query_text,
                }
            )[:8].upper()

            chain_digest = compute_chain_digest(
                previous_digest=prev_digest,
                decision_id=decision_id,
                buyer_id=buyer_id,
                tariff_revision_hash=merge_result.tariff_revision_hash,
                buyer_quota_epoch=quota_snapshot.quota_epoch,
                payload=payload,
            )

            conn.execute(
                """
                INSERT INTO border_decision_logs (
                    decision_id, buyer_id, port_code, query_text,
                    tariff_revision_id, tariff_revision_hash, buyer_quota_epoch,
                    eligible_count, blocked_count, ood_rejected,
                    chain_digest, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    decision_id,
                    buyer_id,
                    port_code,
                    query_text,
                    merge_result.tariff_revision_id,
                    merge_result.tariff_revision_hash,
                    quota_snapshot.quota_epoch,
                    len(merge_result.ranked_items),
                    len(merge_result.blocked_items),
                    1 if intent.is_ood_rejected else 0,
                    chain_digest,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    now,
                ),
            )
            for rec in receipts:
                conn.execute(
                    """
                    INSERT INTO decision_rejection_receipts (
                        decision_id, sku_id, stage, reason_code, detail, tariff_revision_hash
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        decision_id,
                        rec.sku_id,
                        rec.stage,
                        rec.reason_code,
                        rec.detail,
                        rec.tariff_revision_hash,
                    ),
                )

        record = BorderDecisionRecord(
            decision_id=decision_id,
            buyer_id=buyer_id,
            port_code=port_code,
            query_text=query_text,
            tariff_revision_id=merge_result.tariff_revision_id,
            tariff_revision_hash=merge_result.tariff_revision_hash,
            buyer_quota_epoch=quota_snapshot.quota_epoch,
            eligible_count=len(merge_result.ranked_items),
            blocked_count=len(merge_result.blocked_items),
            ood_rejected=intent.is_ood_rejected,
            chain_digest=chain_digest,
            created_at=now,
            rejection_receipts=receipts,
            payload=payload,
        )

        if self._manifest_dir is not None:
            write_atomic_json(
                self._manifest_dir / f"{decision_id}.json",
                record.to_dict(),
            )
        return record

    def _hydrate_record(self, conn: Any, row: Any) -> BorderDecisionRecord:
        rec_rows = conn.execute(
            """
            SELECT sku_id, stage, reason_code, detail, tariff_revision_hash
            FROM decision_rejection_receipts
            WHERE decision_id = ?
            ORDER BY id ASC
            """,
            (str(row["decision_id"]),),
        ).fetchall()
        receipts = tuple(
            RejectionReceipt(
                sku_id=str(r["sku_id"]),
                stage=str(r["stage"]),
                reason_code=str(r["reason_code"]),
                detail=str(r["detail"]),
                tariff_revision_hash=str(r["tariff_revision_hash"]),
            )
            for r in rec_rows
        )
        return BorderDecisionRecord(
            decision_id=str(row["decision_id"]),
            buyer_id=str(row["buyer_id"]),
            port_code=str(row["port_code"]),
            query_text=str(row["query_text"]),
            tariff_revision_id=str(row["tariff_revision_id"]),
            tariff_revision_hash=str(row["tariff_revision_hash"]),
            buyer_quota_epoch=int(row["buyer_quota_epoch"]),
            eligible_count=int(row["eligible_count"]),
            blocked_count=int(row["blocked_count"]),
            ood_rejected=bool(row["ood_rejected"]),
            chain_digest=str(row["chain_digest"]),
            created_at=str(row["created_at"]),
            rejection_receipts=receipts,
            payload=json.loads(str(row["payload_json"])),
        )

    def query_decisions(self, query: DecisionAuditQuery | None = None) -> tuple[BorderDecisionRecord, ...]:
        """Query persisted decision records with optional buyer, port, revision, or OOD filters."""
        q = query or DecisionAuditQuery()
        clauses: list[str] = []
        params: list[Any] = []
        if q.buyer_id:
            clauses.append("buyer_id = ?")
            params.append(q.buyer_id)
        if q.port_code:
            clauses.append("port_code = ?")
            params.append(q.port_code)
        if q.tariff_revision_hash:
            clauses.append("tariff_revision_hash = ?")
            params.append(q.tariff_revision_hash)
        if q.only_ood_rejected:
            clauses.append("ood_rejected = 1")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM border_decision_logs {where_sql} ORDER BY rowid DESC LIMIT ?"
        params.append(max(q.limit, 1))

        with self._store.transaction() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return tuple(self._hydrate_record(conn, row) for row in rows)

    def verify_integrity(self) -> DecisionReplayReport:
        """Verify tamper-evident SHA-256 chain integrity across all stored decision records."""
        with self._store.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM border_decision_logs ORDER BY rowid ASC"
            ).fetchall()
            records = tuple(self._hydrate_record(conn, row) for row in rows)
        return verify_decision_chain(records)

    def compare_decisions(
        self,
        baseline_decision_id: str,
        updated_decision_id: str,
    ) -> RevisionImpactSummary:
        """Compare eligibility impact between two persisted decisions."""
        with self._store.transaction() as conn:
            row_a = conn.execute(
                "SELECT * FROM border_decision_logs WHERE decision_id = ?",
                (baseline_decision_id,),
            ).fetchone()
            row_b = conn.execute(
                "SELECT * FROM border_decision_logs WHERE decision_id = ?",
                (updated_decision_id,),
            ).fetchone()
            if row_a is None or row_b is None:
                raise KeyError("One or both decision IDs were not found in ledger")
            rec_a = self._hydrate_record(conn, row_a)
            rec_b = self._hydrate_record(conn, row_b)
        return diff_revision_decisions(rec_a, rec_b)
