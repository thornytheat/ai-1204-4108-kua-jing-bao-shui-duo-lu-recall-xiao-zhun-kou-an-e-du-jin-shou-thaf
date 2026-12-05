"""Effective-date overlap validator (TRAP-25) and priority rule arbiter (TRAP-19)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Sequence

from crossborder_duty_recall.core import TariffWindowOverlapError
from crossborder_duty_recall.tariff_contraband_gate.contracts import (
    ContrabandVerdict,
    RuleArbitrationTrace,
    TariffRuleSpec,
)

SEVERITY_PRIORITY: dict[str, int] = {
    "HARD_EMBARGO": 400,
    "QUARANTINE_HOLD": 300,
    "POSITIVE_LIST_REQUIRED": 200,
    "DUTY_OVERRIDE": 100,
}

BLOCKING_RULE_TYPES = frozenset({"HARD_BLOCK", "QUARANTINE_BLOCK"})
ALLOW_RULE_TYPES = frozenset({"POSITIVE_LIST_ALLOW", "DUTY_RATE_OVERRIDE"})


def parse_iso_date(value: str) -> date:
    """Parse strict YYYY-MM-DD date string for customs effective window comparison."""
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise TariffWindowOverlapError(f"Invalid ISO date format: {value!r}") from exc


def validate_rule_windows(rules: Sequence[TariffRuleSpec]) -> int:
    """Ensure no two rules sharing the same target scope have overlapping effective windows (TRAP-25).

    Returns the number of scope buckets verified without overlap.
    """
    seen_ids: set[str] = set()
    buckets: dict[tuple[str, str, str, str, str], list[tuple[date, date, TariffRuleSpec]]] = {}

    for rule in rules:
        if rule.rule_id in seen_ids:
            raise TariffWindowOverlapError(f"Duplicate rule_id in revision: {rule.rule_id}")
        seen_ids.add(rule.rule_id)

        if rule.severity not in SEVERITY_PRIORITY:
            raise TariffWindowOverlapError(f"Unknown severity {rule.severity!r} in rule {rule.rule_id}")

        start_dt = parse_iso_date(rule.effective_from)
        end_dt = parse_iso_date(rule.effective_to)
        if start_dt > end_dt:
            raise TariffWindowOverlapError(
                f"Rule {rule.rule_id} has reversed effective window: {rule.effective_from} > {rule.effective_to}"
            )

        scope_key = (
            rule.port_code,
            rule.hs_code,
            rule.origin_country,
            rule.sku_id or "",
            rule.rule_type,
        )
        buckets.setdefault(scope_key, []).append((start_dt, end_dt, rule))

    # TRAP-25: Sort intervals per scope and reject any inclusive overlap [a, b] ∩ [c, d] != ∅.
    for scope_key, intervals in buckets.items():
        intervals.sort(key=lambda item: (item[0], item[1], item[2].rule_id))
        for idx in range(1, len(intervals)):
            prev_start, prev_end, prev_rule = intervals[idx - 1]
            curr_start, curr_end, curr_rule = intervals[idx]
            if prev_end >= curr_start:
                raise TariffWindowOverlapError(
                    f"Overlapping effective windows for scope {scope_key}: "
                    f"{prev_rule.rule_id} [{prev_start.isoformat()}..{prev_end.isoformat()}] "
                    f"overlaps {curr_rule.rule_id} [{curr_start.isoformat()}..{curr_end.isoformat()}]"
                )
    return len(buckets)


def _rule_matches_candidate(
    rule: TariffRuleSpec,
    port_code: str,
    hs_code: str,
    origin_country: str,
    sku_id: str,
    eval_date: date,
) -> bool:
    start_dt = parse_iso_date(rule.effective_from)
    end_dt = parse_iso_date(rule.effective_to)
    if not (start_dt <= eval_date <= end_dt):
        return False
    if rule.port_code != "*" and rule.port_code != port_code:
        return False
    if rule.origin_country != "*" and rule.origin_country != origin_country:
        return False
    if rule.sku_id is not None and rule.sku_id != sku_id:
        return False
    if rule.hs_code != "*" and not hs_code.startswith(rule.hs_code):
        return False
    return True


def rule_arbitration_rank(rule: TariffRuleSpec) -> tuple[int, int, str]:
    """Compute deterministic priority rank tuple: (severity_rank, specificity_rank, rule_id).

    Higher severity wins (HARD_EMBARGO > QUARANTINE_HOLD > POSITIVE_LIST_REQUIRED > DUTY_OVERRIDE).
    Within identical severity, higher specificity wins (SKU > exact port > exact origin > longer HS).
    Remaining ties break deterministically by lexicographically smallest rule_id (TRAP-19).
    """
    severity_rank = SEVERITY_PRIORITY.get(rule.severity, 0)
    specificity = 0
    if rule.sku_id is not None:
        specificity += 40
    if rule.port_code != "*":
        specificity += 20
    if rule.origin_country != "*":
        specificity += 10
    if rule.hs_code != "*":
        specificity += min(len(rule.hs_code), 10)
    return (severity_rank, specificity, rule.rule_id)


def arbitrate_contraband_verdict(
    rules: Sequence[TariffRuleSpec],
    revision_id: str,
    revision_hash: str,
    sku_id: str,
    port_code: str,
    hs_code: str,
    origin_country: str,
    evaluation_date: str,
) -> ContrabandVerdict:
    """Evaluate all active rules for a candidate and arbitrate conflicts deterministically (TRAP-19)."""
    eval_dt = parse_iso_date(evaluation_date)
    matched = [
        rule
        for rule in rules
        if _rule_matches_candidate(rule, port_code, hs_code, origin_country, sku_id, eval_dt)
    ]

    if not matched:
        trace = RuleArbitrationTrace(
            matched_rule_ids=(),
            winning_rule_id=None,
            shadowed_rule_ids=(),
            arbitration_key=(0, 0, ""),
        )
        return ContrabandVerdict(
            sku_id=sku_id,
            port_code=port_code,
            hs_code=hs_code,
            origin_country=origin_country,
            allowed=False,
            decision_code="NOT_IN_POSITIVE_LIST",
            reason=f"HS {hs_code} at port {port_code} has no active positive-list rule on {evaluation_date}",
            vat_rate=Decimal("0.00"),
            consumption_tax_rate=Decimal("0.00"),
            revision_id=revision_id,
            revision_hash=revision_hash,
            trace=trace,
        )

    # TRAP-19: Strict deterministic sort by (-severity_rank, -specificity_rank, rule_id).
    ranked = sorted(
        matched,
        key=lambda r: (-rule_arbitration_rank(r)[0], -rule_arbitration_rank(r)[1], r.rule_id),
    )
    winner = ranked[0]
    shadowed = tuple(r.rule_id for r in ranked[1:])
    win_key = rule_arbitration_rank(winner)
    trace = RuleArbitrationTrace(
        matched_rule_ids=tuple(r.rule_id for r in ranked),
        winning_rule_id=winner.rule_id,
        shadowed_rule_ids=shadowed,
        arbitration_key=win_key,
    )

    if winner.rule_type in BLOCKING_RULE_TYPES:
        return ContrabandVerdict(
            sku_id=sku_id,
            port_code=port_code,
            hs_code=hs_code,
            origin_country=origin_country,
            allowed=False,
            decision_code=winner.severity,
            reason=winner.reason or f"Blocked by customs rule {winner.rule_id}",
            vat_rate=Decimal("0.00"),
            consumption_tax_rate=Decimal("0.00"),
            revision_id=revision_id,
            revision_hash=revision_hash,
            trace=trace,
        )

    # If allowed by positive list, check if a more specific DUTY_OVERRIDE adjusts VAT/consumption tax.
    vat_rate = winner.vat_rate
    consumption_rate = winner.consumption_tax_rate
    for candidate_override in ranked[1:]:
        if candidate_override.rule_type == "DUTY_RATE_OVERRIDE":
            vat_rate = candidate_override.vat_rate
            consumption_rate = candidate_override.consumption_tax_rate
            break

    return ContrabandVerdict(
        sku_id=sku_id,
        port_code=port_code,
        hs_code=hs_code,
        origin_country=origin_country,
        allowed=True,
        decision_code="POSITIVE_LIST_CLEARED",
        reason=winner.reason or f"Cleared under positive-list rule {winner.rule_id}",
        vat_rate=vat_rate,
        consumption_tax_rate=consumption_rate,
        revision_id=revision_id,
        revision_hash=revision_hash,
        trace=trace,
    )
