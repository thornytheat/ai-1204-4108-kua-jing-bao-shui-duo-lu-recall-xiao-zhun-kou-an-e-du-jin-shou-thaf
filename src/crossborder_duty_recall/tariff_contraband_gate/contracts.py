"""Public contracts for versioned customs embargo rules, window checks, and arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class TariffRuleSpec:
    """Declarative customs positive-list, duty override, or embargo rule."""

    rule_id: str
    port_code: str
    hs_code: str
    origin_country: str
    sku_id: str | None
    rule_type: str
    severity: str
    vat_rate: Decimal
    consumption_tax_rate: Decimal
    effective_from: str
    effective_to: str
    reason: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TariffRuleSpec:
        sku_val = raw.get("sku_id")
        return cls(
            rule_id=str(raw["rule_id"]),
            port_code=str(raw["port_code"]),
            hs_code=str(raw["hs_code"]),
            origin_country=str(raw.get("origin_country", "*")),
            sku_id=str(sku_val) if sku_val is not None and str(sku_val).strip() else None,
            rule_type=str(raw["rule_type"]),
            severity=str(raw["severity"]),
            vat_rate=Decimal(str(raw.get("vat_rate", "0.13"))),
            consumption_tax_rate=Decimal(str(raw.get("consumption_tax_rate", "0.00"))),
            effective_from=str(raw["effective_from"]),
            effective_to=str(raw["effective_to"]),
            reason=str(raw.get("reason", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "port_code": self.port_code,
            "hs_code": self.hs_code,
            "origin_country": self.origin_country,
            "sku_id": self.sku_id,
            "rule_type": self.rule_type,
            "severity": self.severity,
            "vat_rate": str(self.vat_rate),
            "consumption_tax_rate": str(self.consumption_tax_rate),
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class TariffRevisionRecord:
    """Published revision header stored in SQLite WAL."""

    revision_seq: int
    revision_id: str
    revision_hash: str
    published_by: str
    notes: str
    is_active: bool
    rule_count: int
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision_seq": self.revision_seq,
            "revision_id": self.revision_id,
            "revision_hash": self.revision_hash,
            "published_by": self.published_by,
            "notes": self.notes,
            "is_active": self.is_active,
            "rule_count": self.rule_count,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class RuleArbitrationTrace:
    """Audit trace recording winning rule and all shadowed rules during conflict arbitration."""

    matched_rule_ids: tuple[str, ...]
    winning_rule_id: str | None
    shadowed_rule_ids: tuple[str, ...]
    arbitration_key: tuple[int, int, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "matched_rule_ids": list(self.matched_rule_ids),
            "winning_rule_id": self.winning_rule_id,
            "shadowed_rule_ids": list(self.shadowed_rule_ids),
            "arbitration_key": list(self.arbitration_key),
        }


@dataclass(frozen=True)
class ContrabandVerdict:
    """Customs tariff and embargo gate verdict for one candidate SKU at a port."""

    sku_id: str
    port_code: str
    hs_code: str
    origin_country: str
    allowed: bool
    decision_code: str
    reason: str
    vat_rate: Decimal
    consumption_tax_rate: Decimal
    revision_id: str
    revision_hash: str
    trace: RuleArbitrationTrace

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "port_code": self.port_code,
            "hs_code": self.hs_code,
            "origin_country": self.origin_country,
            "allowed": self.allowed,
            "decision_code": self.decision_code,
            "reason": self.reason,
            "vat_rate": str(self.vat_rate),
            "consumption_tax_rate": str(self.consumption_tax_rate),
            "revision_id": self.revision_id,
            "revision_hash": self.revision_hash,
            "trace": self.trace.to_dict(),
        }


@dataclass(frozen=True)
class TariffPublishReceipt:
    """Confirmation payload emitted after publishing a validated tariff revision."""

    revision: TariffRevisionRecord
    previous_revision_hash: str | None
    rules_published: int
    overlap_checks_passed: int = 0
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision.to_dict(),
            "previous_revision_hash": self.previous_revision_hash,
            "rules_published": self.rules_published,
            "overlap_checks_passed": self.overlap_checks_passed,
            "warnings": list(self.warnings),
        }
