"""Bonded port clearance rules and tariff-revision cache coherence verifier (TRAP-54)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from crossborder_duty_recall.core import ClearanceCacheStaleError, canonical_sha256
from crossborder_duty_recall.customs_clearance_check.contracts import (
    ClearanceCacheEntry,
    ClearanceCandidateInput,
    ClearanceVerdict,
)
from crossborder_duty_recall.port_quota_enforcer.contracts import QuotaEvaluationResult
from crossborder_duty_recall.tariff_contraband_gate.contracts import ContrabandVerdict


def build_clearance_cache_key(
    port_code: str,
    sku_id: str,
    hs_code: str,
    origin_country: str,
    buyer_id: str,
    evaluation_date: str,
    tariff_revision_hash: str,
    buyer_quota_epoch: int,
) -> str:
    """Build deterministic cache key tightly bound to tariff revision hash and quota epoch (TRAP-54)."""
    return canonical_sha256(
        {
            "port_code": port_code,
            "sku_id": sku_id,
            "hs_code": hs_code,
            "origin_country": origin_country,
            "buyer_id": buyer_id,
            "evaluation_date": evaluation_date,
            "tariff_revision_hash": tariff_revision_hash,
            "buyer_quota_epoch": buyer_quota_epoch,
        }
    )


def verify_cache_entry_freshness(
    entry: ClearanceCacheEntry,
    expected_tariff_revision_hash: str,
    expected_buyer_quota_epoch: int,
    raise_on_stale: bool = False,
) -> bool:
    """Verify a cached clearance record matches the active tariff revision hash and quota epoch (TRAP-54)."""
    rev_match = entry.tariff_revision_hash == expected_tariff_revision_hash
    epoch_match = entry.buyer_quota_epoch == expected_buyer_quota_epoch
    if rev_match and epoch_match:
        return True
    if raise_on_stale:
        raise ClearanceCacheStaleError(
            f"Stale clearance cache entry for {entry.sku_id}: "
            f"cached_rev={entry.tariff_revision_hash[:12]} vs active_rev={expected_tariff_revision_hash[:12]}, "
            f"cached_epoch={entry.buyer_quota_epoch} vs active_epoch={expected_buyer_quota_epoch}"
        )
    return False


def check_port_facility_readiness(
    candidate: ClearanceCandidateInput,
    ports_config: dict[str, Any],
) -> tuple[bool, str, str]:
    """Verify port registration, warehouse membership, customs mode, cold-chain, and stock."""
    ports = ports_config.get("ports", {})
    port_meta = ports.get(candidate.port_code)
    if port_meta is None:
        return False, "UNKNOWN_BONDED_PORT", f"Port {candidate.port_code} is not configured"

    supported_modes = set(port_meta.get("supported_modes", ()))
    if candidate.customs_mode not in supported_modes:
        return (
            False,
            "UNSUPPORTED_CUSTOMS_MODE",
            f"Port {candidate.port_code} does not support customs mode {candidate.customs_mode}",
        )

    warehouses = set(port_meta.get("bonded_warehouses", ()))
    if warehouses and candidate.warehouse_id not in warehouses:
        return (
            False,
            "WAREHOUSE_PORT_MISMATCH",
            f"Warehouse {candidate.warehouse_id} is not registered under port {candidate.port_code}",
        )

    if candidate.requires_cold_chain and not bool(port_meta.get("cold_chain_ready", False)):
        return (
            False,
            "COLD_CHAIN_UNAVAILABLE",
            f"Port {candidate.port_code} lacks cold-chain clearance capability for {candidate.sku_id}",
        )

    if candidate.stock_qty <= 0:
        return (
            False,
            "OUT_OF_BONDED_STOCK",
            f"SKU {candidate.sku_id} has zero available bonded inventory at {candidate.warehouse_id}",
        )

    return True, "PORT_READY", "Bonded port and warehouse facility checks passed"


def synthesize_clearance_verdict(
    candidate: ClearanceCandidateInput,
    buyer_id: str,
    port_ready: tuple[bool, str, str],
    contraband: ContrabandVerdict,
    quota_eval: QuotaEvaluationResult | None,
    buyer_quota_epoch: int,
) -> ClearanceVerdict:
    """Combine facility readiness, tariff embargo verdict, and buyer quota check into one verdict."""
    is_port_ok, port_code_reason, port_detail = port_ready
    if not is_port_ok:
        return ClearanceVerdict(
            sku_id=candidate.sku_id,
            port_code=candidate.port_code,
            hs_code=candidate.hs_code,
            buyer_id=buyer_id,
            cleared=False,
            block_stage="PORT_FACILITY",
            reason_code=port_code_reason,
            reason_detail=port_detail,
            tariff_revision_id=contraband.revision_id,
            tariff_revision_hash=contraband.revision_hash,
            buyer_quota_epoch=buyer_quota_epoch,
            vat_rate=Decimal("0.00"),
            consumption_tax_rate=Decimal("0.00"),
            composite_tax_rate=Decimal("0.000000"),
            estimated_duty_cny=Decimal("0.00"),
            landed_total_cny=candidate.declared_price_cny + candidate.shipping_cny,
            winning_rule_id=contraband.trace.winning_rule_id,
            from_cache=False,
        )

    if not contraband.allowed:
        return ClearanceVerdict(
            sku_id=candidate.sku_id,
            port_code=candidate.port_code,
            hs_code=candidate.hs_code,
            buyer_id=buyer_id,
            cleared=False,
            block_stage="TARIFF_CONTRABAND",
            reason_code=contraband.decision_code,
            reason_detail=contraband.reason,
            tariff_revision_id=contraband.revision_id,
            tariff_revision_hash=contraband.revision_hash,
            buyer_quota_epoch=buyer_quota_epoch,
            vat_rate=contraband.vat_rate,
            consumption_tax_rate=contraband.consumption_tax_rate,
            composite_tax_rate=Decimal("0.000000"),
            estimated_duty_cny=Decimal("0.00"),
            landed_total_cny=candidate.declared_price_cny + candidate.shipping_cny,
            winning_rule_id=contraband.trace.winning_rule_id,
            from_cache=False,
        )

    assert quota_eval is not None
    if not quota_eval.eligible:
        return ClearanceVerdict(
            sku_id=candidate.sku_id,
            port_code=candidate.port_code,
            hs_code=candidate.hs_code,
            buyer_id=buyer_id,
            cleared=False,
            block_stage="BUYER_QUOTA",
            reason_code=quota_eval.reason_code,
            reason_detail=(
                f"Dutiable value {quota_eval.dutiable_value_cny} CNY violates {quota_eval.reason_code}"
            ),
            tariff_revision_id=contraband.revision_id,
            tariff_revision_hash=contraband.revision_hash,
            buyer_quota_epoch=quota_eval.quota_epoch,
            vat_rate=contraband.vat_rate,
            consumption_tax_rate=contraband.consumption_tax_rate,
            composite_tax_rate=quota_eval.composite_tax_rate,
            estimated_duty_cny=quota_eval.estimated_duty_cny,
            landed_total_cny=quota_eval.landed_total_cny,
            winning_rule_id=contraband.trace.winning_rule_id,
            from_cache=False,
        )

    return ClearanceVerdict(
        sku_id=candidate.sku_id,
        port_code=candidate.port_code,
        hs_code=candidate.hs_code,
        buyer_id=buyer_id,
        cleared=True,
        block_stage=None,
        reason_code="CLEARANCE_APPROVED",
        reason_detail=contraband.reason,
        tariff_revision_id=contraband.revision_id,
        tariff_revision_hash=contraband.revision_hash,
        buyer_quota_epoch=quota_eval.quota_epoch,
        vat_rate=contraband.vat_rate,
        consumption_tax_rate=contraband.consumption_tax_rate,
        composite_tax_rate=quota_eval.composite_tax_rate,
        estimated_duty_cny=quota_eval.estimated_duty_cny,
        landed_total_cny=quota_eval.landed_total_cny,
        winning_rule_id=contraband.trace.winning_rule_id,
        from_cache=False,
    )
