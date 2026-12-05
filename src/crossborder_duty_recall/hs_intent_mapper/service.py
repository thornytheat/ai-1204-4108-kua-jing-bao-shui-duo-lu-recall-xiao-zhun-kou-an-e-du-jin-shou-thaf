"""Service facade for HS tariff intent classification and OOD auditing."""

from __future__ import annotations

from typing import Any, Sequence

from crossborder_duty_recall.hs_intent_mapper.contracts import (
    HsIntentRequest,
    HsIntentResult,
    HsTaxonomyEntry,
    IntentCalibrationParams,
)
from crossborder_duty_recall.hs_intent_mapper.tariff_intent_classifier import (
    classify_hs_intent,
    default_hs_taxonomy,
)


class HsIntentMapperService:
    """Manages HS taxonomy registry and calibrated intent classification with OOD rejection."""

    def __init__(
        self,
        taxonomy: Sequence[HsTaxonomyEntry] | None = None,
        params: IntentCalibrationParams | None = None,
    ) -> None:
        self._params = params or IntentCalibrationParams()
        self._params.validate()
        self._taxonomy: dict[str, HsTaxonomyEntry] = {}
        for entry in taxonomy or default_hs_taxonomy():
            self._taxonomy[entry.hs_code] = entry
        self._total_requests = 0
        self._ood_rejections = 0

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> HsIntentMapperService:
        """Instantiate service from bonded_ports.json intent_calibration section."""
        sec = config.get("intent_calibration", {})
        params = IntentCalibrationParams(
            temperature=float(sec.get("temperature", 0.65)),
            min_confidence=float(sec.get("min_confidence", 0.52)),
            max_normalized_entropy=float(sec.get("max_normalized_entropy", 0.72)),
            min_top2_margin=float(sec.get("min_top2_margin", 0.14)),
            min_lexical_signal=float(sec.get("min_lexical_signal", 0.25)),
        )
        return cls(params=params)

    def register_entry(self, entry: HsTaxonomyEntry) -> None:
        """Register or replace an HS taxonomy entry."""
        if not entry.hs_code or not entry.hs_code.isdigit():
            raise ValueError(f"Invalid HS code: {entry.hs_code!r}")
        self._taxonomy[entry.hs_code] = entry

    def list_taxonomy(self) -> tuple[HsTaxonomyEntry, ...]:
        """Return all registered HS taxonomy entries sorted by HS code."""
        return tuple(self._taxonomy[code] for code in sorted(self._taxonomy))

    def map_intent(self, request: HsIntentRequest) -> HsIntentResult:
        """Resolve HS tariff intent for a single user query or product title."""
        entries = self.list_taxonomy()
        result = classify_hs_intent(
            query_text=request.query_text,
            entries=entries,
            params=self._params,
            top_k=request.top_k,
        )
        self._total_requests += 1
        if result.is_ood_rejected:
            self._ood_rejections += 1
        return result

    def map_batch(self, requests: Sequence[HsIntentRequest]) -> list[HsIntentResult]:
        """Resolve HS intents for a batch of requests in order."""
        return [self.map_intent(req) for req in requests]

    def compute_hs_alignment(self, intent: HsIntentResult, candidate_hs_code: str) -> float:
        """Compute alignment score in [0, 1] between resolved HS intent and a candidate SKU HS code."""
        if intent.is_ood_rejected or not intent.primary_hs_code:
            return 0.0
        for cand in intent.candidates:
            if cand.hs_code == candidate_hs_code:
                return min(1.0, max(0.0, cand.calibrated_prob))
        if candidate_hs_code[:4] == intent.primary_hs_code[:4]:
            return round(intent.primary_confidence * 0.55, 6)
        if candidate_hs_code[:2] == intent.primary_hs_code[:2]:
            return round(intent.primary_confidence * 0.25, 6)
        return 0.05

    def ood_statistics(self) -> dict[str, Any]:
        """Return cumulative OOD rejection metrics for operational monitoring."""
        rate = (self._ood_rejections / self._total_requests) if self._total_requests else 0.0
        return {
            "total_requests": self._total_requests,
            "ood_rejections": self._ood_rejections,
            "ood_rejection_rate": round(rate, 6),
            "taxonomy_size": len(self._taxonomy),
        }
