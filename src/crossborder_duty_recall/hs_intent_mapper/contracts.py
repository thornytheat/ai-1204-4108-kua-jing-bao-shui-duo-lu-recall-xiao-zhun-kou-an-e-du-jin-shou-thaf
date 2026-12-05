"""Public contracts for cross-border HS tariff intent mapping and OOD rejection."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class IntentCalibrationParams:
    """Calibration and OOD gating thresholds for HS intent classification."""

    temperature: float = 0.65
    min_confidence: float = 0.52
    max_normalized_entropy: float = 0.72
    min_top2_margin: float = 0.14
    min_lexical_signal: float = 0.25

    def validate(self) -> None:
        if self.temperature <= 0.0:
            raise ValueError("temperature must be positive")
        if not (0.0 < self.min_confidence <= 1.0):
            raise ValueError("min_confidence must be in (0, 1]")
        if not (0.0 < self.max_normalized_entropy <= 1.0):
            raise ValueError("max_normalized_entropy must be in (0, 1]")
        if self.min_top2_margin < 0.0:
            raise ValueError("min_top2_margin must be non-negative")


@dataclass(frozen=True)
class HsTaxonomyEntry:
    """Canonical HS code entry with multilingual keywords and risk flags."""

    hs_code: str
    category_name: str
    chapter: str
    keywords: tuple[str, ...]
    synonyms: tuple[str, ...] = ()
    is_restricted_hint: bool = False

    def all_terms(self) -> tuple[str, ...]:
        return self.keywords + self.synonyms

    def to_dict(self) -> dict[str, Any]:
        return {
            "hs_code": self.hs_code,
            "category_name": self.category_name,
            "chapter": self.chapter,
            "keywords": list(self.keywords),
            "synonyms": list(self.synonyms),
            "is_restricted_hint": self.is_restricted_hint,
        }


@dataclass(frozen=True)
class HsIntentRequest:
    """Input query or commodity title for HS intent resolution."""

    query_text: str
    port_code: str = "NGB_BEILUN"
    top_k: int = 3
    allow_ood_fallback: bool = False


@dataclass(frozen=True)
class HsClassificationCandidate:
    """Single HS classification hypothesis with raw and calibrated scores."""

    hs_code: str
    category_name: str
    raw_logit: float
    calibrated_prob: float
    matched_terms: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "hs_code": self.hs_code,
            "category_name": self.category_name,
            "raw_logit": round(self.raw_logit, 6),
            "calibrated_prob": round(self.calibrated_prob, 6),
            "matched_terms": list(self.matched_terms),
        }


@dataclass(frozen=True)
class OodRejectionRecord:
    """Structured diagnostic when a query is rejected as out-of-distribution."""

    query_text: str
    reason_code: str
    max_prob: float
    normalized_entropy: float
    top2_margin: float
    max_raw_logit: float
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_text": self.query_text,
            "reason_code": self.reason_code,
            "max_prob": round(self.max_prob, 6),
            "normalized_entropy": round(self.normalized_entropy, 6),
            "top2_margin": round(self.top2_margin, 6),
            "max_raw_logit": round(self.max_raw_logit, 6),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class HsIntentResult:
    """Outcome of HS intent mapping including calibrated probabilities or OOD rejection."""

    query_text: str
    is_ood_rejected: bool
    primary_hs_code: str | None
    primary_category: str | None
    primary_confidence: float
    normalized_entropy: float
    top2_margin: float
    candidates: tuple[HsClassificationCandidate, ...] = field(default_factory=tuple)
    ood_rejection: OodRejectionRecord | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_text": self.query_text,
            "is_ood_rejected": self.is_ood_rejected,
            "primary_hs_code": self.primary_hs_code,
            "primary_category": self.primary_category,
            "primary_confidence": round(self.primary_confidence, 6),
            "normalized_entropy": round(self.normalized_entropy, 6),
            "top2_margin": round(self.top2_margin, 6),
            "candidates": [c.to_dict() for c in self.candidates],
            "ood_rejection": self.ood_rejection.to_dict() if self.ood_rejection else None,
        }
