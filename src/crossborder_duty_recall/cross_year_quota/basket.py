"""Deterministic merged-basket preparation and sorting for the quota entry.

A "合单" (consolidated order) bundles multiple SKU line items into one customs
declaration / one quota check.  The single-order statutory limit (5,000 CNY) is
enforced against the **sum of dutiable values of every line in the basket**; the
boundary is inclusive (a basket of exactly 5,000.00 is admissible, 5,000.01 is not).
Line duty is computed with the existing Decimal composite-tax calculator and the
shared duty total is split by the Hamilton largest-remainder allocator (TRAP-24).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Sequence

from crossborder_duty_recall.port_quota_enforcer.contracts import DutyLineItem
from crossborder_duty_recall.port_quota_enforcer.decimal_quota_allocator import (
    allocate_largest_remainder_cny,
    compute_line_duty,
    quantize_cny,
)
from crossborder_duty_recall.cross_year_quota.contracts import (
    MergedBasket,
    BasketLineReport,
    ZERO_CNY,
)

SORT_SKU_ID = "sku_id"
SORT_VALUE_DESC = "dutiable_value_desc"
SUPPORTED_SORT_KEYS = (SORT_SKU_ID, SORT_VALUE_DESC)


def _value_desc_key(item: DutyLineItem) -> tuple[int, str]:
    value_cents = int(
        (quantize_cny(item.dutiable_value_cny) * 100).to_integral_value()
    )
    return (-value_cents, item.sku_id)


def sort_basket_items(
    items: Sequence[DutyLineItem],
    sort_by: str = SORT_SKU_ID,
) -> tuple[DutyLineItem, ...]:
    """Return basket items in the deterministic processing order.

    ``sku_id`` (default) gives a stable lexical order and matches the allocator's
    cent tie-break; ``dutiable_value_desc`` puts high-value lines first for customs
    declaration review, with ``(value desc, sku_id asc)`` as the total tie-break.
    """
    if sort_by == SORT_SKU_ID:
        return tuple(sorted(items, key=lambda item: (item.sku_id, item.hs_code)))
    if sort_by == SORT_VALUE_DESC:
        return tuple(sorted(items, key=_value_desc_key))
    raise ValueError(
        f"Unsupported basket sort_by {sort_by!r}; expected one of {SUPPORTED_SORT_KEYS}"
    )


def prepare_merged_basket(
    items: Sequence[DutyLineItem],
    single_order_limit_cny: Decimal = Decimal("5000.00"),
    bonded_discount_rate: Decimal = Decimal("0.70"),
    sort_by: str = SORT_SKU_ID,
) -> MergedBasket:
    """Validate, sort, tax and allocate a consolidated multi-item basket.

    Raises ``ValueError`` for an empty/invalid basket or unknown sort key.  The
    5,000 CNY limit is reported on the returned basket (``within_single_order_limit``)
    so the service layer can raise the domain quota error with full context; this
    function stays a pure calculator.
    """
    if not items:
        raise ValueError("At least one DutyLineItem is required for a merged order")
    if sort_by not in SUPPORTED_SORT_KEYS:
        raise ValueError(
            f"Unsupported basket sort_by {sort_by!r}; expected one of {SUPPORTED_SORT_KEYS}"
        )

    limit = quantize_cny(single_order_limit_cny)
    ordered = sort_basket_items(items, sort_by)

    reports: list[BasketLineReport] = []
    weights: list[tuple[str, Decimal]] = []
    basket_value = ZERO_CNY
    duty_total = ZERO_CNY

    for item in ordered:
        dutiable_value, rate, duty = compute_line_duty(item, bonded_discount_rate)
        reports.append(
            BasketLineReport(
                sku_id=item.sku_id,
                hs_code=item.hs_code,
                quantity=item.quantity,
                dutiable_value_cny=dutiable_value,
                composite_tax_rate=rate,
                duty_cny=duty,
            )
        )
        weights.append((item.sku_id, dutiable_value))
        basket_value += dutiable_value
        duty_total += duty

    basket_value = quantize_cny(basket_value)
    duty_total = quantize_cny(duty_total)
    allocations = allocate_largest_remainder_cny(duty_total, weights)

    return MergedBasket(
        items=ordered,
        line_reports=tuple(reports),
        allocations=allocations,
        basket_value_cny=basket_value,
        duty_total_cny=duty_total,
        single_order_limit_cny=limit,
        sort_by=sort_by,
        within_single_order_limit=basket_value <= limit,
    )
