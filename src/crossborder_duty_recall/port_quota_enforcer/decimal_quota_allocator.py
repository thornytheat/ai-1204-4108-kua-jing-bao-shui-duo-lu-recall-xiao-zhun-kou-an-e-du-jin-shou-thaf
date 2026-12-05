"""Exact Decimal customs composite tax calculator and largest-remainder allocator (TRAP-24)."""

from __future__ import annotations

from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Sequence

from crossborder_duty_recall.port_quota_enforcer.contracts import (
    BuyerQuotaSnapshot,
    DutyAllocationLine,
    DutyLineItem,
    QuotaEvaluationResult,
)

CENT = Decimal("0.01")
RATE_QUANT = Decimal("0.000001")
ZERO = Decimal("0.00")


def quantize_cny(amount: Decimal) -> Decimal:
    """Round any Decimal currency value to exact Chinese Yuan cents using ROUND_HALF_UP."""
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def compute_bonded_composite_tax_rate(
    vat_rate: Decimal,
    consumption_tax_rate: Decimal,
    bonded_discount_rate: Decimal = Decimal("0.70"),
) -> Decimal:
    """Compute China cross-border retail bonded composite tax rate within statutory quota.

    Formula: ((VAT + ConsumptionTax) / (1 - ConsumptionTax)) * bonded_discount_rate.
    """
    if vat_rate < Decimal("0") or consumption_tax_rate < Decimal("0"):
        raise ValueError("Tax rates must be non-negative")
    if consumption_tax_rate >= Decimal("1"):
        raise ValueError("consumption_tax_rate must be strictly less than 1")
    if bonded_discount_rate <= Decimal("0") or bonded_discount_rate > Decimal("1"):
        raise ValueError("bonded_discount_rate must be in (0, 1]")

    denom = Decimal("1") - consumption_tax_rate
    statutory = (vat_rate + consumption_tax_rate) / denom
    discounted = statutory * bonded_discount_rate
    return discounted.quantize(RATE_QUANT, rounding=ROUND_HALF_UP)


def compute_line_duty(
    item: DutyLineItem,
    bonded_discount_rate: Decimal = Decimal("0.70"),
) -> tuple[Decimal, Decimal, Decimal]:
    """Compute (dutiable_value_cny, composite_tax_rate, estimated_duty_cny) using Decimal."""
    if item.quantity <= 0:
        raise ValueError("Item quantity must be positive")
    if item.declared_price_cny < Decimal("0") or item.shipping_cny < Decimal("0"):
        raise ValueError("Declared price and shipping must be non-negative")
    dutiable_value = quantize_cny(item.dutiable_value_cny)
    rate = compute_bonded_composite_tax_rate(
        vat_rate=item.vat_rate,
        consumption_tax_rate=item.consumption_tax_rate,
        bonded_discount_rate=bonded_discount_rate,
    )
    duty_cny = quantize_cny(dutiable_value * rate)
    return dutiable_value, rate, duty_cny


def allocate_largest_remainder_cny(
    total_amount_cny: Decimal,
    weights: Sequence[tuple[str, Decimal]],
) -> tuple[DutyAllocationLine, ...]:
    """Allocate a total CNY amount across weighted SKU lines via Hamilton largest-remainder method.

    Guarantees exact cent conservation: sum(line.allocated_amount_cny) == quantize_cny(total_amount_cny)
    with zero rounding drift (TRAP-24).
    """
    if not weights:
        return ()
    target_total = quantize_cny(total_amount_cny)
    if target_total < ZERO:
        raise ValueError("total_amount_cny must be non-negative")

    weight_sum = sum((w for _, w in weights), Decimal("0"))
    if weight_sum <= Decimal("0"):
        raise ValueError("Sum of allocation weights must be strictly positive")

    total_cents = int((target_total * 100).to_integral_value(rounding=ROUND_HALF_UP))
    raw_entries: list[tuple[int, str, Decimal, Decimal, int, Decimal]] = []
    floor_sum = 0

    for idx, (sku_id, weight) in enumerate(weights):
        if weight < Decimal("0"):
            raise ValueError(f"Negative allocation weight for {sku_id}")
        ratio = (weight / weight_sum).quantize(RATE_QUANT, rounding=ROUND_HALF_UP)
        exact_cents = (Decimal(total_cents) * weight) / weight_sum
        floor_cents = int(exact_cents.to_integral_value(rounding=ROUND_DOWN))
        remainder = exact_cents - Decimal(floor_cents)
        floor_sum += floor_cents
        raw_entries.append((idx, sku_id, quantize_cny(weight), ratio, floor_cents, remainder))

    leftover_cents = total_cents - floor_sum
    # Distribute leftover cents by largest fractional remainder, tie-break deterministically by sku_id.
    ranked_for_extra = sorted(
        range(len(raw_entries)),
        key=lambda pos: (-raw_entries[pos][5], raw_entries[pos][1], raw_entries[pos][0]),
    )
    bonus = [0] * len(raw_entries)
    for pos in ranked_for_extra[:leftover_cents]:
        bonus[pos] = 1

    allocated_lines: list[DutyAllocationLine] = []
    for pos, (_idx, sku_id, dutiable_val, ratio, floor_cents, remainder) in enumerate(raw_entries):
        final_cents = floor_cents + bonus[pos]
        allocated_cny = (Decimal(final_cents) / Decimal("100")).quantize(CENT)
        allocated_lines.append(
            DutyAllocationLine(
                sku_id=sku_id,
                dutiable_value_cny=dutiable_val,
                weight_ratio=ratio,
                allocated_amount_cny=allocated_cny,
                remainder_fraction=remainder.quantize(RATE_QUANT, rounding=ROUND_HALF_UP),
            )
        )
    return tuple(allocated_lines)


def evaluate_quota_against_snapshot(
    snapshot: BuyerQuotaSnapshot,
    item: DutyLineItem,
    bonded_discount_rate: Decimal = Decimal("0.70"),
) -> QuotaEvaluationResult:
    """Check whether a single SKU purchase fits within single-order and annual customs quotas."""
    dutiable_value, composite_rate, duty_cny = compute_line_duty(item, bonded_discount_rate)
    landed_total = quantize_cny(dutiable_value + duty_cny)
    remaining_before = snapshot.annual_remaining_cny

    if dutiable_value > snapshot.single_order_limit_cny:
        return QuotaEvaluationResult(
            buyer_id=snapshot.buyer_id,
            sku_id=item.sku_id,
            eligible=False,
            reason_code="EXCEEDS_SINGLE_ORDER_LIMIT",
            dutiable_value_cny=dutiable_value,
            composite_tax_rate=composite_rate,
            estimated_duty_cny=duty_cny,
            landed_total_cny=landed_total,
            annual_remaining_after_cny=remaining_before,
            quota_epoch=snapshot.quota_epoch,
        )

    if dutiable_value > remaining_before:
        return QuotaEvaluationResult(
            buyer_id=snapshot.buyer_id,
            sku_id=item.sku_id,
            eligible=False,
            reason_code="EXCEEDS_ANNUAL_QUOTA",
            dutiable_value_cny=dutiable_value,
            composite_tax_rate=composite_rate,
            estimated_duty_cny=duty_cny,
            landed_total_cny=landed_total,
            annual_remaining_after_cny=remaining_before,
            quota_epoch=snapshot.quota_epoch,
        )

    remaining_after = quantize_cny(remaining_before - dutiable_value)
    return QuotaEvaluationResult(
        buyer_id=snapshot.buyer_id,
        sku_id=item.sku_id,
        eligible=True,
        reason_code="QUOTA_OK",
        dutiable_value_cny=dutiable_value,
        composite_tax_rate=composite_rate,
        estimated_duty_cny=duty_cny,
        landed_total_cny=landed_total,
        annual_remaining_after_cny=remaining_after,
        quota_epoch=snapshot.quota_epoch,
    )
