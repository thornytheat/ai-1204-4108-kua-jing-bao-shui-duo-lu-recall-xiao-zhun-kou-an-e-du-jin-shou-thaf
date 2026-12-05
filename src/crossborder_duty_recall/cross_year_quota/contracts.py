"""Public contracts for cross-year quota attribution, merged orders, clearance and refunds.

This module is the M8 extension of the M3 ``port_quota_enforcer`` ledger.  It keeps
calendar-year quota rows independent (one row per ``(buyer_id, annual_year)``), binds
every debit and refund to the adjudicated attribution year, and issues digest-bound
quota receipts for every state transition.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from crossborder_duty_recall.port_quota_enforcer.contracts import (
    DutyAllocationLine,
    DutyLineItem,
)

# ---------------------------------------------------------------------------
# Attribution policy identifiers (the system's adjudicated cross-year caliber)
# ---------------------------------------------------------------------------

#: Default adjudicated caliber: quota occupation is locked to the order's natural
#: year (Beijing time); customs clearance is recorded as an event in the clearance
#: year but never moves the quota debit; refunds reverse the original debit year;
#: closed years accept only audited post-close adjustment entries.
POLICY_ORDER_YEAR_LOCK_ADJUSTMENT = "ORDER_YEAR_LOCK_WITH_POST_CLOSE_ADJUSTMENT"

#: Alternative caliber evaluated by the adjudication: quota is attributed to the
#: natural year in which customs clearance happens.  Kept as an explicit, tested
#: option so the ruling basis can be compared, but not selected as the default
#: because year-end large baskets can be shifted into the next year.
POLICY_CLEARANCE_YEAR_SETTLE = "CLEARANCE_YEAR_AT_CUSTOMS"

DEFAULT_ATTRIBUTION_POLICY = POLICY_ORDER_YEAR_LOCK_ADJUSTMENT

POLICY_NAMES_ZH: dict[str, str] = {
    POLICY_ORDER_YEAR_LOCK_ADJUSTMENT: "下单年额度锁定＋清关事件登记＋关账后调整",
    POLICY_CLEARANCE_YEAR_SETTLE: "按清关时刻归属自然年",
}

CLEARANCE_STATUS_PLACED = "PLACED"
CLEARANCE_STATUS_CLEARED = "CLEARED"

REFUND_STATUS_NONE = "NONE"
REFUND_STATUS_PARTIAL = "PARTIAL"
REFUND_STATUS_FULL = "FULL"

RECEIPT_TYPE_DEBIT = "QUOTA_DEBIT_RECEIPT"
RECEIPT_TYPE_CLEARANCE = "QUOTA_CLEARANCE_EVENT_RECEIPT"
RECEIPT_TYPE_REFUND = "QUOTA_REFUND_RECEIPT"
RECEIPT_TYPE_YEAR_CLOSE = "QUOTA_YEAR_CLOSE_RECEIPT"

ZERO_CNY = Decimal("0.00")


def _decimal(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


@dataclass(frozen=True)
class AttributionBasis:
    """One explicit basis (statutory rule or system invariant) for the ruling."""

    code: str
    title: str
    detail: str
    reference: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "title": self.title,
            "detail": self.detail,
            "reference": self.reference,
        }


@dataclass(frozen=True)
class AttributionReason:
    """A single reasoning step in the adjudication, including rejected alternatives."""

    code: str
    statement: str

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "statement": self.statement}


@dataclass(frozen=True)
class CrossYearAttributionRuling:
    """Deterministic system ruling on the cross-year quota attribution caliber."""

    ruling_id: str
    policy_id: str
    policy_name_zh: str
    order_placed_at: str | None
    clearance_at: str | None
    refunded_at: str | None
    order_year: int | None
    clearance_year: int | None
    refund_event_year: int | None
    debit_attribution_year: int
    refund_attribution_year: int
    clearance_event_year: int | None
    is_cross_year_clearance: bool
    is_cross_year_refund: bool
    ruling_conclusion: str
    rationale: tuple[AttributionReason, ...]
    basis: tuple[AttributionBasis, ...]
    ruling_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ruling_id": self.ruling_id,
            "policy_id": self.policy_id,
            "policy_name_zh": self.policy_name_zh,
            "order_placed_at": self.order_placed_at,
            "clearance_at": self.clearance_at,
            "refunded_at": self.refunded_at,
            "order_year": self.order_year,
            "clearance_year": self.clearance_year,
            "refund_event_year": self.refund_event_year,
            "debit_attribution_year": self.debit_attribution_year,
            "refund_attribution_year": self.refund_attribution_year,
            "clearance_event_year": self.clearance_event_year,
            "is_cross_year_clearance": self.is_cross_year_clearance,
            "is_cross_year_refund": self.is_cross_year_refund,
            "ruling_conclusion": self.ruling_conclusion,
            "rationale": [r.to_dict() for r in self.rationale],
            "basis": [b.to_dict() for b in self.basis],
            "ruling_digest": self.ruling_digest,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CrossYearAttributionRuling":
        return cls(
            ruling_id=str(data["ruling_id"]),
            policy_id=str(data["policy_id"]),
            policy_name_zh=str(data.get("policy_name_zh", "")),
            order_placed_at=data.get("order_placed_at"),
            clearance_at=data.get("clearance_at"),
            refunded_at=data.get("refunded_at"),
            order_year=data.get("order_year"),
            clearance_year=data.get("clearance_year"),
            refund_event_year=data.get("refund_event_year"),
            debit_attribution_year=int(data["debit_attribution_year"]),
            refund_attribution_year=int(data["refund_attribution_year"]),
            clearance_event_year=data.get("clearance_event_year"),
            is_cross_year_clearance=bool(data.get("is_cross_year_clearance", False)),
            is_cross_year_refund=bool(data.get("is_cross_year_refund", False)),
            ruling_conclusion=str(data.get("ruling_conclusion", "")),
            rationale=tuple(
                AttributionReason(code=str(r["code"]), statement=str(r["statement"]))
                for r in data.get("rationale", ())
            ),
            basis=tuple(
                AttributionBasis(
                    code=str(b["code"]),
                    title=str(b.get("title", "")),
                    detail=str(b.get("detail", "")),
                    reference=str(b.get("reference", "")),
                )
                for b in data.get("basis", ())
            ),
            ruling_digest=str(data["ruling_digest"]),
        )


@dataclass(frozen=True)
class BasketLineReport:
    """Per-line exact duty report inside a consolidated merged basket."""

    sku_id: str
    hs_code: str
    quantity: int
    dutiable_value_cny: Decimal
    composite_tax_rate: Decimal
    duty_cny: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "hs_code": self.hs_code,
            "quantity": self.quantity,
            "dutiable_value_cny": str(self.dutiable_value_cny),
            "composite_tax_rate": str(self.composite_tax_rate),
            "duty_cny": str(self.duty_cny),
        }


@dataclass(frozen=True)
class MergedBasket:
    """A deterministic-sorted multi-item basket evaluated against the 5,000 limit."""

    items: tuple[DutyLineItem, ...]
    line_reports: tuple[BasketLineReport, ...]
    allocations: tuple[DutyAllocationLine, ...]
    basket_value_cny: Decimal
    duty_total_cny: Decimal
    single_order_limit_cny: Decimal
    sort_by: str
    within_single_order_limit: bool

    @property
    def exceeds_single_order_limit(self) -> bool:
        return not self.within_single_order_limit

    def to_dict(self) -> dict[str, Any]:
        return {
            "sort_by": self.sort_by,
            "line_reports": [line.to_dict() for line in self.line_reports],
            "duty_allocations": [a.to_dict() for a in self.allocations],
            "basket_value_cny": str(self.basket_value_cny),
            "duty_total_cny": str(self.duty_total_cny),
            "single_order_limit_cny": str(self.single_order_limit_cny),
            "within_single_order_limit": self.within_single_order_limit,
        }


@dataclass(frozen=True)
class YearQuotaSnapshot:
    """Independent natural-year quota state for one buyer and one calendar year."""

    buyer_id: str
    annual_year: int
    annual_limit_cny: Decimal
    used_cny: Decimal
    debited_cny: Decimal
    refunded_cny: Decimal
    post_close_adjustment_cny: Decimal
    closed: bool
    closed_at: str | None
    closed_used_cny: Decimal | None
    quota_epoch: int
    updated_at: str

    @property
    def annual_remaining_cny(self) -> Decimal:
        remaining = self.annual_limit_cny - self.used_cny
        return remaining if remaining > ZERO_CNY else ZERO_CNY

    @property
    def closed_remaining_cny(self) -> Decimal | None:
        if self.closed_used_cny is None:
            return None
        remaining = self.annual_limit_cny - self.closed_used_cny
        return remaining if remaining > ZERO_CNY else ZERO_CNY

    def to_dict(self) -> dict[str, Any]:
        return {
            "buyer_id": self.buyer_id,
            "annual_year": self.annual_year,
            "annual_limit_cny": str(self.annual_limit_cny),
            "used_cny": str(self.used_cny),
            "debited_cny": str(self.debited_cny),
            "refunded_cny": str(self.refunded_cny),
            "post_close_adjustment_cny": str(self.post_close_adjustment_cny),
            "annual_remaining_cny": str(self.annual_remaining_cny),
            "closed": self.closed,
            "closed_at": self.closed_at,
            "closed_used_cny": str(self.closed_used_cny) if self.closed_used_cny is not None else None,
            "closed_remaining_cny": (
                str(self.closed_remaining_cny) if self.closed_remaining_cny is not None else None
            ),
            "quota_epoch": self.quota_epoch,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class MergedOrderQuotaReceipt:
    """Immutable quota debit receipt delivered for a consolidated merged order."""

    receipt_no: str
    receipt_type: str
    order_id: str
    order_no: str
    buyer_id: str
    idempotency_key: str
    issued_at: str
    order_placed_at: str
    order_year: int
    attribution_policy_id: str
    ruling: CrossYearAttributionRuling
    basket: MergedBasket
    year_snapshot_after: YearQuotaSnapshot
    annual_remaining_after_cny: Decimal
    tariff_revision_hash: str
    idempotent_replay: bool
    receipt_digest: str
    export_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_no": self.receipt_no,
            "receipt_type": self.receipt_type,
            "order_id": self.order_id,
            "order_no": self.order_no,
            "buyer_id": self.buyer_id,
            "idempotency_key": self.idempotency_key,
            "issued_at": self.issued_at,
            "order_placed_at": self.order_placed_at,
            "order_year": self.order_year,
            "attribution_policy_id": self.attribution_policy_id,
            "attribution_ruling": self.ruling.to_dict(),
            "basket": self.basket.to_dict(),
            "year_snapshot_after": self.year_snapshot_after.to_dict(),
            "annual_remaining_after_cny": str(self.annual_remaining_after_cny),
            "tariff_revision_hash": self.tariff_revision_hash,
            "idempotent_replay": self.idempotent_replay,
            "receipt_digest": self.receipt_digest,
            "export_path": self.export_path,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MergedOrderQuotaReceipt":
        ruling = CrossYearAttributionRuling.from_dict(data["attribution_ruling"])
        basket_data = data["basket"]
        basket = MergedBasket(
            items=(),  # item inputs are reconstructed from persisted items_json when needed;
            # receipts only need reports/allocations for replay presentation.
            line_reports=tuple(
                BasketLineReport(
                    sku_id=str(r["sku_id"]),
                    hs_code=str(r.get("hs_code", "")),
                    quantity=int(r.get("quantity", 1)),
                    dutiable_value_cny=_decimal(r["dutiable_value_cny"]),
                    composite_tax_rate=_decimal(r["composite_tax_rate"]),
                    duty_cny=_decimal(r["duty_cny"]),
                )
                for r in basket_data.get("line_reports", ())
            ),
            allocations=tuple(
                DutyAllocationLine(
                    sku_id=str(a["sku_id"]),
                    dutiable_value_cny=_decimal(a["dutiable_value_cny"]),
                    weight_ratio=_decimal(a["weight_ratio"]),
                    allocated_amount_cny=_decimal(a["allocated_amount_cny"]),
                    remainder_fraction=_decimal(a["remainder_fraction"]),
                )
                for a in basket_data.get("duty_allocations", ())
            ),
            basket_value_cny=_decimal(basket_data["basket_value_cny"]),
            duty_total_cny=_decimal(basket_data["duty_total_cny"]),
            single_order_limit_cny=_decimal(basket_data["single_order_limit_cny"]),
            sort_by=str(basket_data.get("sort_by", "sku_id")),
            within_single_order_limit=bool(basket_data.get("within_single_order_limit", True)),
        )
        snap_data = data["year_snapshot_after"]
        snapshot = YearQuotaSnapshot(
            buyer_id=str(snap_data["buyer_id"]),
            annual_year=int(snap_data["annual_year"]),
            annual_limit_cny=_decimal(snap_data["annual_limit_cny"]),
            used_cny=_decimal(snap_data["used_cny"]),
            debited_cny=_decimal(snap_data.get("debited_cny", "0.00")),
            refunded_cny=_decimal(snap_data.get("refunded_cny", "0.00")),
            post_close_adjustment_cny=_decimal(snap_data.get("post_close_adjustment_cny", "0.00")),
            closed=bool(snap_data.get("closed", False)),
            closed_at=snap_data.get("closed_at"),
            closed_used_cny=_decimal(snap_data["closed_used_cny"]) if snap_data.get("closed_used_cny") else None,
            quota_epoch=int(snap_data["quota_epoch"]),
            updated_at=str(snap_data["updated_at"]),
        )
        return cls(
            receipt_no=str(data["receipt_no"]),
            receipt_type=str(data.get("receipt_type", RECEIPT_TYPE_DEBIT)),
            order_id=str(data["order_id"]),
            order_no=str(data.get("order_no", data["order_id"])),
            buyer_id=str(data["buyer_id"]),
            idempotency_key=str(data["idempotency_key"]),
            issued_at=str(data["issued_at"]),
            order_placed_at=str(data["order_placed_at"]),
            order_year=int(data["order_year"]),
            attribution_policy_id=str(data["attribution_policy_id"]),
            ruling=ruling,
            basket=basket,
            year_snapshot_after=snapshot,
            annual_remaining_after_cny=_decimal(data["annual_remaining_after_cny"]),
            tariff_revision_hash=str(data.get("tariff_revision_hash", "")),
            idempotent_replay=bool(data.get("idempotent_replay", False)),
            receipt_digest=str(data["receipt_digest"]),
            export_path=data.get("export_path"),
        )

    def as_replay(self) -> "MergedOrderQuotaReceipt":
        """Return a copy marked as an idempotent replay of the original receipt."""
        return replace(self, idempotent_replay=True)


@dataclass(frozen=True)
class ClearanceEventReceipt:
    """Receipt for a customs clearance event, carrying the finalized cross-year ruling."""

    receipt_no: str
    receipt_type: str
    event_id: str
    order_id: str
    order_no: str
    buyer_id: str
    clearance_at: str
    clearance_year: int
    declaration_no: str
    port_code: str
    order_year: int
    is_cross_year: bool
    quota_attribution_year: int
    quota_unchanged: bool
    ruling: CrossYearAttributionRuling
    idempotent_replay: bool
    issued_at: str
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_no": self.receipt_no,
            "receipt_type": self.receipt_type,
            "event_id": self.event_id,
            "order_id": self.order_id,
            "order_no": self.order_no,
            "buyer_id": self.buyer_id,
            "clearance_at": self.clearance_at,
            "clearance_year": self.clearance_year,
            "declaration_no": self.declaration_no,
            "port_code": self.port_code,
            "order_year": self.order_year,
            "is_cross_year": self.is_cross_year,
            "quota_attribution_year": self.quota_attribution_year,
            "quota_unchanged": self.quota_unchanged,
            "attribution_ruling": self.ruling.to_dict(),
            "idempotent_replay": self.idempotent_replay,
            "issued_at": self.issued_at,
            "receipt_digest": self.receipt_digest,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ClearanceEventReceipt":
        return cls(
            receipt_no=str(data["receipt_no"]),
            receipt_type=str(data.get("receipt_type", RECEIPT_TYPE_CLEARANCE)),
            event_id=str(data["event_id"]),
            order_id=str(data["order_id"]),
            order_no=str(data.get("order_no", data["order_id"])),
            buyer_id=str(data["buyer_id"]),
            clearance_at=str(data["clearance_at"]),
            clearance_year=int(data["clearance_year"]),
            declaration_no=str(data.get("declaration_no", "")),
            port_code=str(data.get("port_code", "")),
            order_year=int(data["order_year"]),
            is_cross_year=bool(data["is_cross_year"]),
            quota_attribution_year=int(data["quota_attribution_year"]),
            quota_unchanged=bool(data.get("quota_unchanged", True)),
            ruling=CrossYearAttributionRuling.from_dict(data["attribution_ruling"]),
            idempotent_replay=bool(data.get("idempotent_replay", False)),
            issued_at=str(data["issued_at"]),
            receipt_digest=str(data["receipt_digest"]),
        )

    def as_replay(self) -> "ClearanceEventReceipt":
        return replace(self, idempotent_replay=True)


@dataclass(frozen=True)
class QuotaRefundReceipt:
    """Immutable receipt for a quota return (refund) bound to the original debit year."""

    receipt_no: str
    receipt_type: str
    refund_id: str
    idempotency_key: str
    order_id: str
    order_no: str
    buyer_id: str
    attribution_year: int
    refund_amount_cny: Decimal
    reason_code: str
    reason_detail: str
    refunded_at: str
    post_close_adjustment: bool
    year_snapshot_after: YearQuotaSnapshot
    annual_remaining_after_cny: Decimal
    order_refunded_cny_after: Decimal
    order_refund_status: str
    ruling: CrossYearAttributionRuling | None
    idempotent_replay: bool
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_no": self.receipt_no,
            "receipt_type": self.receipt_type,
            "refund_id": self.refund_id,
            "idempotency_key": self.idempotency_key,
            "order_id": self.order_id,
            "order_no": self.order_no,
            "buyer_id": self.buyer_id,
            "attribution_year": self.attribution_year,
            "refund_amount_cny": str(self.refund_amount_cny),
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "refunded_at": self.refunded_at,
            "post_close_adjustment": self.post_close_adjustment,
            "year_snapshot_after": self.year_snapshot_after.to_dict(),
            "annual_remaining_after_cny": str(self.annual_remaining_after_cny),
            "order_refunded_cny_after": str(self.order_refunded_cny_after),
            "order_refund_status": self.order_refund_status,
            "attribution_ruling": self.ruling.to_dict() if self.ruling is not None else None,
            "idempotent_replay": self.idempotent_replay,
            "receipt_digest": self.receipt_digest,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "QuotaRefundReceipt":
        snap_data = data["year_snapshot_after"]
        snapshot = YearQuotaSnapshot(
            buyer_id=str(snap_data["buyer_id"]),
            annual_year=int(snap_data["annual_year"]),
            annual_limit_cny=_decimal(snap_data["annual_limit_cny"]),
            used_cny=_decimal(snap_data["used_cny"]),
            debited_cny=_decimal(snap_data.get("debited_cny", "0.00")),
            refunded_cny=_decimal(snap_data.get("refunded_cny", "0.00")),
            post_close_adjustment_cny=_decimal(snap_data.get("post_close_adjustment_cny", "0.00")),
            closed=bool(snap_data.get("closed", False)),
            closed_at=snap_data.get("closed_at"),
            closed_used_cny=_decimal(snap_data["closed_used_cny"]) if snap_data.get("closed_used_cny") else None,
            quota_epoch=int(snap_data["quota_epoch"]),
            updated_at=str(snap_data["updated_at"]),
        )
        ruling_data = data.get("attribution_ruling")
        return cls(
            receipt_no=str(data["receipt_no"]),
            receipt_type=str(data.get("receipt_type", RECEIPT_TYPE_REFUND)),
            refund_id=str(data["refund_id"]),
            idempotency_key=str(data["idempotency_key"]),
            order_id=str(data["order_id"]),
            order_no=str(data.get("order_no", data["order_id"])),
            buyer_id=str(data["buyer_id"]),
            attribution_year=int(data["attribution_year"]),
            refund_amount_cny=_decimal(data["refund_amount_cny"]),
            reason_code=str(data.get("reason_code", "")),
            reason_detail=str(data.get("reason_detail", "")),
            refunded_at=str(data["refunded_at"]),
            post_close_adjustment=bool(data.get("post_close_adjustment", False)),
            year_snapshot_after=snapshot,
            annual_remaining_after_cny=_decimal(data["annual_remaining_after_cny"]),
            order_refunded_cny_after=_decimal(data.get("order_refunded_cny_after", "0.00")),
            order_refund_status=str(data.get("order_refund_status", REFUND_STATUS_NONE)),
            ruling=CrossYearAttributionRuling.from_dict(ruling_data) if ruling_data else None,
            idempotent_replay=bool(data.get("idempotent_replay", False)),
            receipt_digest=str(data["receipt_digest"]),
        )

    def as_replay(self) -> "QuotaRefundReceipt":
        return replace(self, idempotent_replay=True)


@dataclass(frozen=True)
class YearCloseReceipt:
    """Receipt freezing one buyer's natural-year quota ledger."""

    receipt_no: str
    receipt_type: str
    buyer_id: str
    annual_year: int
    closed: bool
    already_closed: bool
    closed_at: str
    closed_used_cny: Decimal
    closed_remaining_cny: Decimal
    quota_epoch: int
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_no": self.receipt_no,
            "receipt_type": self.receipt_type,
            "buyer_id": self.buyer_id,
            "annual_year": self.annual_year,
            "closed": self.closed,
            "already_closed": self.already_closed,
            "closed_at": self.closed_at,
            "closed_used_cny": str(self.closed_used_cny),
            "closed_remaining_cny": str(self.closed_remaining_cny),
            "quota_epoch": self.quota_epoch,
            "receipt_digest": self.receipt_digest,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "YearCloseReceipt":
        return cls(
            receipt_no=str(data["receipt_no"]),
            receipt_type=str(data.get("receipt_type", RECEIPT_TYPE_YEAR_CLOSE)),
            buyer_id=str(data["buyer_id"]),
            annual_year=int(data["annual_year"]),
            closed=bool(data.get("closed", True)),
            already_closed=bool(data.get("already_closed", False)),
            closed_at=str(data["closed_at"]),
            closed_used_cny=_decimal(data["closed_used_cny"]),
            closed_remaining_cny=_decimal(data["closed_remaining_cny"]),
            quota_epoch=int(data["quota_epoch"]),
            receipt_digest=str(data["receipt_digest"]),
        )

    def as_replay(self) -> "YearCloseReceipt":
        return replace(self, already_closed=True)
