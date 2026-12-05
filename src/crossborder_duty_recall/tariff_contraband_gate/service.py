"""SQLite WAL service managing versioned customs tariff revisions and embargo gating."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Sequence

from crossborder_duty_recall.core import CustomsStore, canonical_sha256
from crossborder_duty_recall.tariff_contraband_gate.contracts import (
    ContrabandVerdict,
    TariffPublishReceipt,
    TariffRevisionRecord,
    TariffRuleSpec,
)
from crossborder_duty_recall.tariff_contraband_gate.embargo_rule_engine import (
    arbitrate_contraband_verdict,
    validate_rule_windows,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TariffContrabandGateService:
    """Publishes versioned customs rules in SQLite WAL and enforces embargo/positive-list checks."""

    def __init__(self, store: CustomsStore) -> None:
        self._store = store

    def publish_revision(
        self,
        revision_id: str,
        rules: Sequence[TariffRuleSpec],
        published_by: str = "customs_ops",
        notes: str = "",
    ) -> TariffPublishReceipt:
        """Validate effective windows (TRAP-25), compute revision hash, and activate atomically."""
        if not revision_id.strip():
            raise ValueError("revision_id cannot be empty")
        if not rules:
            raise ValueError("Cannot publish an empty tariff revision")

        buckets_verified = validate_rule_windows(rules)
        sorted_rule_dicts = sorted(
            (r.to_dict() for r in rules),
            key=lambda item: item["rule_id"],
        )
        revision_hash = canonical_sha256(
            {
                "revision_id": revision_id,
                "rules": sorted_rule_dicts,
            }
        )
        now = _utc_now_iso()

        with self._store.transaction() as conn:
            prev_row = conn.execute(
                "SELECT revision_hash FROM tariff_revisions WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            prev_hash = str(prev_row["revision_hash"]) if prev_row else None

            existing_row = conn.execute(
                "SELECT * FROM tariff_revisions WHERE revision_id = ?",
                (revision_id,),
            ).fetchone()
            if existing_row is not None:
                if str(existing_row["revision_hash"]) != revision_hash:
                    raise ValueError(
                        f"Revision {revision_id} already exists with a different content hash"
                    )
                conn.execute("UPDATE tariff_revisions SET is_active = 0 WHERE is_active = 1")
                conn.execute(
                    "UPDATE tariff_revisions SET is_active = 1 WHERE revision_id = ?",
                    (revision_id,),
                )
                record = TariffRevisionRecord(
                    revision_seq=int(existing_row["revision_seq"]),
                    revision_id=str(existing_row["revision_id"]),
                    revision_hash=str(existing_row["revision_hash"]),
                    published_by=str(existing_row["published_by"]),
                    notes=str(existing_row["notes"]),
                    is_active=True,
                    rule_count=len(rules),
                    created_at=str(existing_row["created_at"]),
                )
                return TariffPublishReceipt(
                    revision=record,
                    previous_revision_hash=prev_hash,
                    rules_published=len(rules),
                    overlap_checks_passed=buckets_verified,
                    warnings=("Idempotent replay of existing tariff revision",),
                )

            conn.execute("UPDATE tariff_revisions SET is_active = 0 WHERE is_active = 1")
            cursor = conn.execute(
                """
                INSERT INTO tariff_revisions (
                    revision_id, revision_hash, published_by, notes, is_active, created_at
                ) VALUES (?, ?, ?, ?, 1, ?)
                """,
                (revision_id, revision_hash, published_by, notes, now),
            )
            revision_seq = int(cursor.lastrowid or 1)

            for rule in rules:
                conn.execute(
                    """
                    INSERT INTO tariff_rules (
                        revision_id, rule_id, port_code, hs_code, origin_country, sku_id,
                        rule_type, severity, vat_rate, consumption_tax_rate,
                        effective_from, effective_to, reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        revision_id,
                        rule.rule_id,
                        rule.port_code,
                        rule.hs_code,
                        rule.origin_country,
                        rule.sku_id,
                        rule.rule_type,
                        rule.severity,
                        str(rule.vat_rate),
                        str(rule.consumption_tax_rate),
                        rule.effective_from,
                        rule.effective_to,
                        rule.reason,
                    ),
                )

        record = TariffRevisionRecord(
            revision_seq=revision_seq,
            revision_id=revision_id,
            revision_hash=revision_hash,
            published_by=published_by,
            notes=notes,
            is_active=True,
            rule_count=len(rules),
            created_at=now,
        )
        return TariffPublishReceipt(
            revision=record,
            previous_revision_hash=prev_hash,
            rules_published=len(rules),
            overlap_checks_passed=buckets_verified,
        )

    def publish_from_payload(self, payload: dict[str, Any]) -> TariffPublishReceipt:
        """Parse dictionary revision payload and publish via publish_revision()."""
        rules = [TariffRuleSpec.from_dict(r) for r in payload.get("rules", ())]
        return self.publish_revision(
            revision_id=str(payload["revision_id"]),
            rules=rules,
            published_by=str(payload.get("published_by", "customs_ops")),
            notes=str(payload.get("notes", "")),
        )

    def get_active_revision(self) -> TariffRevisionRecord | None:
        """Return currently active tariff revision metadata from SQLite WAL."""
        with self._store.transaction() as conn:
            row = conn.execute(
                """
                SELECT r.*, (SELECT COUNT(*) FROM tariff_rules tr WHERE tr.revision_id = r.revision_id) AS cnt
                FROM tariff_revisions r
                WHERE r.is_active = 1
                ORDER BY r.revision_seq DESC
                LIMIT 1
                """
            ).fetchone()
        if row is None:
            return None
        return TariffRevisionRecord(
            revision_seq=int(row["revision_seq"]),
            revision_id=str(row["revision_id"]),
            revision_hash=str(row["revision_hash"]),
            published_by=str(row["published_by"]),
            notes=str(row["notes"]),
            is_active=bool(row["is_active"]),
            rule_count=int(row["cnt"]),
            created_at=str(row["created_at"]),
        )

    def load_active_rules(self) -> tuple[TariffRevisionRecord, tuple[TariffRuleSpec, ...]]:
        """Load the active revision record alongside all its persisted rules."""
        active = self.get_active_revision()
        if active is None:
            raise ValueError("No active tariff revision published in CustomsStore")
        with self._store.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM tariff_rules WHERE revision_id = ? ORDER BY rule_id ASC",
                (active.revision_id,),
            ).fetchall()
        specs = tuple(
            TariffRuleSpec(
                rule_id=str(row["rule_id"]),
                port_code=str(row["port_code"]),
                hs_code=str(row["hs_code"]),
                origin_country=str(row["origin_country"]),
                sku_id=str(row["sku_id"]) if row["sku_id"] is not None else None,
                rule_type=str(row["rule_type"]),
                severity=str(row["severity"]),
                vat_rate=Decimal(str(row["vat_rate"])),
                consumption_tax_rate=Decimal(str(row["consumption_tax_rate"])),
                effective_from=str(row["effective_from"]),
                effective_to=str(row["effective_to"]),
                reason=str(row["reason"]),
            )
            for row in rows
        )
        return active, specs

    def evaluate_candidate(
        self,
        sku_id: str,
        port_code: str,
        hs_code: str,
        origin_country: str,
        evaluation_date: str,
    ) -> ContrabandVerdict:
        """Evaluate candidate against active SQLite WAL tariff revision with TRAP-19 arbitration."""
        active, rules = self.load_active_rules()
        return arbitrate_contraband_verdict(
            rules=rules,
            revision_id=active.revision_id,
            revision_hash=active.revision_hash,
            sku_id=sku_id,
            port_code=port_code,
            hs_code=hs_code,
            origin_country=origin_country,
            evaluation_date=evaluation_date,
        )
