"""Public contracts for bonded port clearance verification and revision-bound caching."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class ClearanceCandidateInput:
    """Candidate commodity attributes required for bonded port clearance verification."""

    sku_id: str
    title: str
    hs_code: str
    origin_country: str
    port_code: str
    warehouse_id: str
    customs_mode: str
    declared_price_cny: Decimal
    shipping_cny: Decimal
    stock_qty: int
    requires_cold_chain: bool = False


@dataclass(frozen=True)
class ClearanceVerdict:
    """Complete bonded port clearance verdict for one candidate SKU and buyer."""

    sku_id: str
    port_code: str
    hs_code: str
    buyer_id: str
    cleared: bool
    block_stage: str | None
    reason_code: str
    reason_detail: str
    tariff_revision_id: str
    tariff_revision_hash: str
    buyer_quota_epoch: int
    vat_rate: Decimal
    consumption_tax_rate: Decimal
    composite_tax_rate: Decimal
    estimated_duty_cny: Decimal
    landed_total_cny: Decimal
    winning_rule_id: str | None
    from_cache: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "port_code": self.port_code,
            "hs_code": self.hs_code,
            "buyer_id": self.buyer_id,
            "cleared": self.cleared,
            "block_stage": self.block_stage,
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "tariff_revision_id": self.tariff_revision_id,
            "tariff_revision_hash": self.tariff_revision_hash,
            "buyer_quota_epoch": self.buyer_quota_epoch,
            "vat_rate": str(self.vat_rate),
            "consumption_tax_rate": str(self.consumption_tax_rate),
            "composite_tax_rate": str(self.composite_tax_rate),
            "estimated_duty_cny": str(self.estimated_duty_cny),
            "landed_total_cny": str(self.landed_total_cny),
            "winning_rule_id": self.winning_rule_id,
            "from_cache": self.from_cache,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], from_cache: bool = True) -> ClearanceVerdict:
        return cls(
            sku_id=str(raw["sku_id"]),
            port_code=str(raw["port_code"]),
            hs_code=str(raw["hs_code"]),
            buyer_id=str(raw["buyer_id"]),
            cleared=bool(raw["cleared"]),
            block_stage=raw.get("block_stage"),
            reason_code=str(raw["reason_code"]),
            reason_detail=str(raw["reason_detail"]),
            tariff_revision_id=str(raw["tariff_revision_id"]),
            tariff_revision_hash=str(raw["tariff_revision_hash"]),
            buyer_quota_epoch=int(raw["buyer_quota_epoch"]),
            vat_rate=Decimal(str(raw["vat_rate"])),
            consumption_tax_rate=Decimal(str(raw["consumption_tax_rate"])),
            composite_tax_rate=Decimal(str(raw["composite_tax_rate"])),
            estimated_duty_cny=Decimal(str(raw["estimated_duty_cny"])),
            landed_total_cny=Decimal(str(raw["landed_total_cny"])),
            winning_rule_id=raw.get("winning_rule_id"),
            from_cache=from_cache,
        )


@dataclass(frozen=True)
class ClearanceCacheEntry:
    """Persisted clearance cache record bound to tariff revision hash and buyer quota epoch."""

    cache_key: str
    port_code: str
    sku_id: str
    hs_code: str
    tariff_revision_hash: str
    buyer_quota_epoch: int
    verdict: ClearanceVerdict
    cached_at: str


@dataclass(frozen=True)
class CacheInvalidationReport:
    """Report emitted when stale clearance cache rows are purged on revision/epoch advance."""

    active_tariff_revision_hash: str
    evicted_count: int
    remaining_valid_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_tariff_revision_hash": self.active_tariff_revision_hash,
            "evicted_count": self.evicted_count,
            "remaining_valid_count": self.remaining_valid_count,
        }


@dataclass(frozen=True)
class BatchClearanceSummary:
    """Aggregate clearance result over a batch of recall candidates."""

    active_tariff_revision_id: str
    active_tariff_revision_hash: str
    buyer_quota_epoch: int
    total_checked: int
    cleared_count: int
    blocked_count: int
    cache_hits: int
    cache_misses: int
    stale_evictions: int
    verdicts: tuple[ClearanceVerdict, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_tariff_revision_id": self.active_tariff_revision_id,
            "active_tariff_revision_hash": self.active_tariff_revision_hash,
            "buyer_quota_epoch": self.buyer_quota_epoch,
            "total_checked": self.total_checked,
            "cleared_count": self.cleared_count,
            "blocked_count": self.blocked_count,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "stale_evictions": self.stale_evictions,
            "verdicts": [v.to_dict() for v in self.verdicts],
        }
