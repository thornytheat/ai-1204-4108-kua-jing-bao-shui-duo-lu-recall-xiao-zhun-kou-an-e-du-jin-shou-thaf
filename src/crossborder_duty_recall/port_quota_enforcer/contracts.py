"""Public contracts for buyer customs quota enforcement and exact Decimal duty allocation."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class BuyerQuotaSnapshot:
    """Point-in-time statutory customs quota state for a cross-border buyer."""

    buyer_id: str
    annual_year: int
    annual_limit_cny: Decimal
    annual_used_cny: Decimal
    single_order_limit_cny: Decimal
    quota_epoch: int
    updated_at: str

    @property
    def annual_remaining_cny(self) -> Decimal:
        remaining = self.annual_limit_cny - self.annual_used_cny
        return remaining if remaining > Decimal("0.00") else Decimal("0.00")

    def to_dict(self) -> dict[str, Any]:
        return {
            "buyer_id": self.buyer_id,
            "annual_year": self.annual_year,
            "annual_limit_cny": str(self.annual_limit_cny),
            "annual_used_cny": str(self.annual_used_cny),
            "annual_remaining_cny": str(self.annual_remaining_cny),
            "single_order_limit_cny": str(self.single_order_limit_cny),
            "quota_epoch": self.quota_epoch,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class DutyLineItem:
    """Single SKU line item for customs valuation and composite duty calculation."""

    sku_id: str
    hs_code: str
    declared_price_cny: Decimal
    shipping_cny: Decimal
    quantity: int = 1
    vat_rate: Decimal = Decimal("0.13")
    consumption_tax_rate: Decimal = Decimal("0.00")

    @property
    def dutiable_value_cny(self) -> Decimal:
        return (self.declared_price_cny * self.quantity) + self.shipping_cny


@dataclass(frozen=True)
class DutyAllocationLine:
    """Exact Decimal largest-remainder allocation result for one basket line."""

    sku_id: str
    dutiable_value_cny: Decimal
    weight_ratio: Decimal
    allocated_amount_cny: Decimal
    remainder_fraction: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "dutiable_value_cny": str(self.dutiable_value_cny),
            "weight_ratio": str(self.weight_ratio),
            "allocated_amount_cny": str(self.allocated_amount_cny),
            "remainder_fraction": str(self.remainder_fraction),
        }


@dataclass(frozen=True)
class QuotaEvaluationResult:
    """Eligibility and landed duty breakdown for a candidate under buyer quota limits."""

    buyer_id: str
    sku_id: str
    eligible: bool
    reason_code: str
    dutiable_value_cny: Decimal
    composite_tax_rate: Decimal
    estimated_duty_cny: Decimal
    landed_total_cny: Decimal
    annual_remaining_after_cny: Decimal
    quota_epoch: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "buyer_id": self.buyer_id,
            "sku_id": self.sku_id,
            "eligible": self.eligible,
            "reason_code": self.reason_code,
            "dutiable_value_cny": str(self.dutiable_value_cny),
            "composite_tax_rate": str(self.composite_tax_rate),
            "estimated_duty_cny": str(self.estimated_duty_cny),
            "landed_total_cny": str(self.landed_total_cny),
            "annual_remaining_after_cny": str(self.annual_remaining_after_cny),
            "quota_epoch": self.quota_epoch,
        }


@dataclass(frozen=True)
class QuotaConsumeReceipt:
    """Immutable receipt persisted when buyer customs quota is reserved/consumed."""

    reservation_id: str
    buyer_id: str
    idempotency_key: str
    order_value_cny: Decimal
    duty_total_cny: Decimal
    tariff_revision_hash: str
    new_annual_used_cny: Decimal
    new_quota_epoch: int
    allocations: tuple[DutyAllocationLine, ...]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "reservation_id": self.reservation_id,
            "buyer_id": self.buyer_id,
            "idempotency_key": self.idempotency_key,
            "order_value_cny": str(self.order_value_cny),
            "duty_total_cny": str(self.duty_total_cny),
            "tariff_revision_hash": self.tariff_revision_hash,
            "new_annual_used_cny": str(self.new_annual_used_cny),
            "new_quota_epoch": self.new_quota_epoch,
            "allocations": [line.to_dict() for line in self.allocations],
            "created_at": self.created_at,
        }
