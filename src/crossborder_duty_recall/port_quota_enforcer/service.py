"""SQLite WAL backed service for buyer customs quota tracking and Decimal duty allocation."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Sequence

from crossborder_duty_recall.core import CustomsQuotaExceededError, CustomsStore, canonical_sha256
from crossborder_duty_recall.port_quota_enforcer.contracts import (
    BuyerQuotaSnapshot,
    DutyAllocationLine,
    DutyLineItem,
    QuotaConsumeReceipt,
    QuotaEvaluationResult,
)
from crossborder_duty_recall.port_quota_enforcer.decimal_quota_allocator import (
    allocate_largest_remainder_cny,
    compute_line_duty,
    evaluate_quota_against_snapshot,
    quantize_cny,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class PortQuotaEnforcerService:
    """Persists buyer annual/single-order customs quotas in SQLite WAL and allocates duties."""

    def __init__(
        self,
        store: CustomsStore,
        single_order_limit_cny: Decimal = Decimal("5000.00"),
        annual_limit_cny: Decimal = Decimal("26000.00"),
        bonded_discount_rate: Decimal = Decimal("0.70"),
        annual_year: int = 2026,
    ) -> None:
        self._store = store
        self._single_order_limit = quantize_cny(single_order_limit_cny)
        self._annual_limit = quantize_cny(annual_limit_cny)
        self._bonded_discount = bonded_discount_rate
        self._annual_year = annual_year
        self._cross_year_service: Any | None = None

    @classmethod
    def from_config(cls, store: CustomsStore, config: dict[str, Any]) -> PortQuotaEnforcerService:
        """Instantiate quota service from bonded_ports.json statutory_limits section."""
        sec = config.get("statutory_limits", {})
        return cls(
            store=store,
            single_order_limit_cny=Decimal(str(sec.get("single_order_limit_cny", "5000.00"))),
            annual_limit_cny=Decimal(str(sec.get("annual_buyer_limit_cny", "26000.00"))),
            bonded_discount_rate=Decimal(str(sec.get("bonded_tax_discount_rate", "0.70"))),
        )

    def get_or_init_buyer_quota(self, buyer_id: str) -> BuyerQuotaSnapshot:
        """Fetch buyer quota snapshot from SQLite WAL, creating a fresh row if absent."""
        now = _utc_now_iso()
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM buyer_quota_ledger WHERE buyer_id = ?",
                (buyer_id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO buyer_quota_ledger (
                        buyer_id, annual_year, annual_limit_cny, annual_used_cny,
                        single_order_limit_cny, quota_epoch, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        buyer_id,
                        self._annual_year,
                        str(self._annual_limit),
                        "0.00",
                        str(self._single_order_limit),
                        1,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM buyer_quota_ledger WHERE buyer_id = ?",
                    (buyer_id,),
                ).fetchone()
        return BuyerQuotaSnapshot(
            buyer_id=str(row["buyer_id"]),
            annual_year=int(row["annual_year"]),
            annual_limit_cny=Decimal(str(row["annual_limit_cny"])),
            annual_used_cny=Decimal(str(row["annual_used_cny"])),
            single_order_limit_cny=Decimal(str(row["single_order_limit_cny"])),
            quota_epoch=int(row["quota_epoch"]),
            updated_at=str(row["updated_at"]),
        )

    def seed_buyer_usage(self, buyer_id: str, annual_used_cny: Decimal) -> BuyerQuotaSnapshot:
        """Set buyer annual used quota explicitly and bump quota_epoch for cache coherence."""
        used = quantize_cny(annual_used_cny)
        if used < Decimal("0.00"):
            raise ValueError("annual_used_cny must be non-negative")
        snapshot = self.get_or_init_buyer_quota(buyer_id)
        now = _utc_now_iso()
        next_epoch = snapshot.quota_epoch + 1
        with self._store.transaction() as conn:
            conn.execute(
                """
                UPDATE buyer_quota_ledger
                SET annual_used_cny = ?, quota_epoch = ?, updated_at = ?
                WHERE buyer_id = ?
                """,
                (str(used), next_epoch, now, buyer_id),
            )
        return self.get_or_init_buyer_quota(buyer_id)

    def evaluate_item_quota(self, buyer_id: str, item: DutyLineItem) -> QuotaEvaluationResult:
        """Evaluate whether a candidate SKU satisfies buyer single-order and annual quotas."""
        snapshot = self.get_or_init_buyer_quota(buyer_id)
        return evaluate_quota_against_snapshot(snapshot, item, self._bonded_discount)

    def allocate_basket_duty(
        self,
        total_shared_duty_cny: Decimal,
        items: Sequence[DutyLineItem],
    ) -> tuple[DutyAllocationLine, ...]:
        """Distribute consolidated customs duty across basket items via largest-remainder."""
        weights = [(item.sku_id, item.dutiable_value_cny) for item in items]
        return allocate_largest_remainder_cny(total_shared_duty_cny, weights)

    def consume_quota(
        self,
        buyer_id: str,
        items: Sequence[DutyLineItem],
        idempotency_key: str,
        tariff_revision_hash: str,
    ) -> QuotaConsumeReceipt:
        """Atomically deduct buyer customs quota in SQLite WAL with idempotency protection."""
        if not items:
            raise ValueError("At least one DutyLineItem is required to consume quota")
        snapshot = self.get_or_init_buyer_quota(buyer_id)

        with self._store.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM quota_reservations WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                raw_allocs = json.loads(str(existing["allocation_json"]))
                allocs = tuple(
                    DutyAllocationLine(
                        sku_id=str(a["sku_id"]),
                        dutiable_value_cny=Decimal(str(a["dutiable_value_cny"])),
                        weight_ratio=Decimal(str(a["weight_ratio"])),
                        allocated_amount_cny=Decimal(str(a["allocated_amount_cny"])),
                        remainder_fraction=Decimal(str(a["remainder_fraction"])),
                    )
                    for a in raw_allocs
                )
                return QuotaConsumeReceipt(
                    reservation_id=str(existing["reservation_id"]),
                    buyer_id=str(existing["buyer_id"]),
                    idempotency_key=str(existing["idempotency_key"]),
                    order_value_cny=Decimal(str(existing["order_value_cny"])),
                    duty_total_cny=Decimal(str(existing["duty_total_cny"])),
                    tariff_revision_hash=str(existing["tariff_revision_hash"]),
                    new_annual_used_cny=snapshot.annual_used_cny,
                    new_quota_epoch=snapshot.quota_epoch,
                    allocations=allocs,
                    created_at=str(existing["created_at"]),
                )

            order_value = Decimal("0.00")
            duty_total = Decimal("0.00")
            weights: list[tuple[str, Decimal]] = []
            for item in items:
                val, _rate, duty = compute_line_duty(item, self._bonded_discount)
                order_value += val
                duty_total += duty
                weights.append((item.sku_id, val))
            order_value = quantize_cny(order_value)
            duty_total = quantize_cny(duty_total)

            if order_value > snapshot.single_order_limit_cny:
                raise CustomsQuotaExceededError(
                    f"Order value {order_value} exceeds single-order limit {snapshot.single_order_limit_cny}"
                )
            if order_value > snapshot.annual_remaining_cny:
                raise CustomsQuotaExceededError(
                    f"Order value {order_value} exceeds annual remaining quota {snapshot.annual_remaining_cny}"
                )

            allocations = allocate_largest_remainder_cny(duty_total, weights)
            new_used = quantize_cny(snapshot.annual_used_cny + order_value)
            new_epoch = snapshot.quota_epoch + 1
            now = _utc_now_iso()
            reservation_id = "QRES-" + canonical_sha256(
                {"buyer_id": buyer_id, "key": idempotency_key, "epoch": new_epoch}
            )[:12].upper()

            conn.execute(
                """
                UPDATE buyer_quota_ledger
                SET annual_used_cny = ?, quota_epoch = ?, updated_at = ?
                WHERE buyer_id = ?
                """,
                (str(new_used), new_epoch, now, buyer_id),
            )
            conn.execute(
                """
                INSERT INTO quota_reservations (
                    reservation_id, buyer_id, idempotency_key, order_value_cny,
                    duty_total_cny, tariff_revision_hash, allocation_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    reservation_id,
                    buyer_id,
                    idempotency_key,
                    str(order_value),
                    str(duty_total),
                    tariff_revision_hash,
                    json.dumps([a.to_dict() for a in allocations], ensure_ascii=False),
                    now,
                ),
            )

        return QuotaConsumeReceipt(
            reservation_id=reservation_id,
            buyer_id=buyer_id,
            idempotency_key=idempotency_key,
            order_value_cny=order_value,
            duty_total_cny=duty_total,
            tariff_revision_hash=tariff_revision_hash,
            new_annual_used_cny=new_used,
            new_quota_epoch=new_epoch,
            allocations=allocations,
            created_at=now,
        )

    # --------------------------------------------------------------- M8 facade
    # Cross-year attribution / merged-order / clearance / refund capabilities are
    # implemented by the independent ``cross_year_quota`` M8 package over the same
    # SQLite WAL store.  These delegates keep the original M3 service as a single
    # quota entry point for callers and tests.

    @property
    def cross_year(self) -> Any:
        """Lazily create the M8 CrossYearQuotaService sharing this store and limits."""
        if self._cross_year_service is None:
            from crossborder_duty_recall.cross_year_quota import CrossYearQuotaService

            self._cross_year_service = CrossYearQuotaService(
                store=self._store,
                single_order_limit_cny=self._single_order_limit,
                annual_limit_cny=self._annual_limit,
                bonded_discount_rate=self._bonded_discount,
            )
        return self._cross_year_service

    def adjudicate_cross_year_attribution(self, *args: Any, **kwargs: Any) -> Any:
        """Delegate to the M8 deterministic cross-year attribution ruling."""
        from crossborder_duty_recall.cross_year_quota import (
            adjudicate_cross_year_attribution as _adjudicate,
        )

        return _adjudicate(*args, **kwargs)

    def submit_merged_order(self, buyer_id: str, items: Sequence[DutyLineItem], idempotency_key: str, **kwargs: Any) -> Any:
        """Submit a multi-item merged order through the year-partitioned M8 ledger."""
        return self.cross_year.submit_merged_order(buyer_id, items, idempotency_key, **kwargs)

    #: Readable alias for the merged-order quota consumption entry.
    consume_merged_order = submit_merged_order

    def record_cross_year_clearance(self, order_id: str, **kwargs: Any) -> Any:
        """Register a clearance event (possibly crossing a natural-year boundary)."""
        return self.cross_year.record_clearance(order_id, **kwargs)

    #: Short alias matching the M8 service method name.
    record_clearance = record_cross_year_clearance

    def refund_quota(
        self,
        buyer_id: str,
        order_id: str,
        idempotency_key: str,
        refund_amount_cny: Decimal | str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Return quota to the original order year; retry-safe via idempotency key."""
        return self.cross_year.refund_quota(
            buyer_id,
            order_id,
            idempotency_key,
            refund_amount_cny,
            **kwargs,
        )

    def close_buyer_year(self, buyer_id: str, annual_year: int | None = None, **kwargs: Any) -> Any:
        """Freeze one buyer's natural-year quota ledger."""
        return self.cross_year.close_year(buyer_id, annual_year, **kwargs)

    #: Alias matching the M8 service method name.
    close_year = close_buyer_year

    def get_year_quota_snapshot(self, buyer_id: str, annual_year: int | None = None) -> Any:
        """Fetch the independent quota snapshot for one natural year."""
        return self.cross_year.get_year_snapshot(buyer_id, annual_year)

    #: Alias matching the M8 service method name.
    get_year_snapshot = get_year_quota_snapshot
