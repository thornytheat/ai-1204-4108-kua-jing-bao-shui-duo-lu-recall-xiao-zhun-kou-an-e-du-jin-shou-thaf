"""Temperature-calibrated HS tariff intent classifier with OOD unknown-goods gating."""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Sequence

from crossborder_duty_recall.hs_intent_mapper.contracts import (
    HsClassificationCandidate,
    HsIntentResult,
    HsTaxonomyEntry,
    IntentCalibrationParams,
    OodRejectionRecord,
)

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]{2,}", re.IGNORECASE)
_CJK_SPAN_RE = re.compile(r"[\u4e00-\u9fff]+")


def default_hs_taxonomy() -> tuple[HsTaxonomyEntry, ...]:
    """Return built-in cross-border retail HS taxonomy entries."""
    return (
        HsTaxonomyEntry(
            hs_code="33049900",
            category_name="general_skincare_serum",
            chapter="33",
            keywords=("精华", "精华液", "保湿", "玻尿酸", "敏感肌", "舒缓", "安瓶", "面膜", "修护", "护肤", "乳液", "爽肤水"),
            synonyms=("serum", "essence", "ampoule", "hydrating", "skincare", "lotion", "mask", "b5", "积雪草"),
        ),
        HsTaxonomyEntry(
            hs_code="33049910",
            category_name="luxury_cosmetics",
            chapter="33",
            keywords=("高端", "奢华", "贵妇", "抗老", "鱼子酱", "菁纯", "面霜", "眼霜", "香水", "高档化妆"),
            synonyms=("luxury", "prestige", "antiaging", "cream", "perfume", "vitc", "修丽可"),
        ),
        HsTaxonomyEntry(
            hs_code="19011010",
            category_name="infant_formula",
            chapter="19",
            keywords=("奶粉", "婴幼儿", "配方", "段", "爱他美", "母婴", "宝宝", "乳铁蛋白"),
            synonyms=("formula", "infant", "aptamil", "baby", "milkpowder"),
        ),
        HsTaxonomyEntry(
            hs_code="21069090",
            category_name="health_supplements",
            chapter="21",
            keywords=("鱼油", "保健", "膳食", "补充剂", "钙片", "益生菌", "辅酶", "维生素", "护肝片"),
            synonyms=("supplement", "omega", "vitamin", "probiotic", "coq10", "swisse"),
        ),
        HsTaxonomyEntry(
            hs_code="22042100",
            category_name="bottled_wine",
            chapter="22",
            keywords=("红酒", "葡萄酒", "干红", "起泡酒", "波尔多", "赤霞珠", "酒庄"),
            synonyms=("wine", "bordeaux", "cabernet", "merlot", "vintage"),
        ),
        HsTaxonomyEntry(
            hs_code="85094090",
            category_name="small_kitchen_appliances",
            chapter="85",
            keywords=("咖啡机", "榨汁机", "破壁机", "料理机", "搅拌机", "小家电", "电水壶"),
            synonyms=("blender", "espresso", "juicer", "mixer", "kettle"),
        ),
        HsTaxonomyEntry(
            hs_code="30049090",
            category_name="prescription_medicine_restricted",
            chapter="30",
            keywords=("处方药", "注射液", "抗生素", "胰岛素", "抗病毒", "处方"),
            synonyms=("prescription", "injection", "antibiotic", "insulin", "rx"),
            is_restricted_hint=True,
        ),
    )


def extract_multilingual_tokens(text: str) -> tuple[set[str], list[str]]:
    """Extract normalized lowercase ASCII words plus Chinese bigrams and trigrams."""
    cleaned = text.strip().lower()
    if not cleaned:
        return set(), []
    tokens: list[str] = []
    tokens.extend(_ASCII_TOKEN_RE.findall(cleaned))
    for span in _CJK_SPAN_RE.findall(cleaned):
        if len(span) == 1:
            tokens.append(span)
            continue
        for idx in range(len(span) - 1):
            tokens.append(span[idx : idx + 2])
        for idx in range(len(span) - 2):
            tokens.append(span[idx : idx + 3])
        if len(span) <= 6:
            tokens.append(span)
    return set(tokens), tokens


def _build_idf_table(entries: Sequence[HsTaxonomyEntry]) -> dict[str, float]:
    doc_freq: Counter[str] = Counter()
    total_docs = max(len(entries), 1)
    for entry in entries:
        entry_tokens: set[str] = set()
        for term in entry.all_terms():
            tset, _ = extract_multilingual_tokens(term)
            entry_tokens.update(tset)
            entry_tokens.add(term.lower())
        for tok in entry_tokens:
            doc_freq[tok] += 1
    idf: dict[str, float] = {}
    for tok, df in doc_freq.items():
        idf[tok] = math.log((total_docs + 1.0) / (df + 0.5)) + 1.0
    return idf


def score_taxonomy_logits(
    query_text: str,
    entries: Sequence[HsTaxonomyEntry],
) -> list[tuple[HsTaxonomyEntry, float, tuple[str, ...]]]:
    """Compute lexical + n-gram IDF logits for each HS taxonomy entry."""
    lowered = query_text.strip().lower()
    query_token_set, query_token_list = extract_multilingual_tokens(lowered)
    query_counts = Counter(query_token_list)
    idf = _build_idf_table(entries)
    scored: list[tuple[HsTaxonomyEntry, float, tuple[str, ...]]] = []

    for entry in entries:
        logit = 0.0
        matched: list[str] = []
        for idx, term in enumerate(entry.all_terms()):
            term_l = term.lower()
            weight = 1.35 if idx < len(entry.keywords) else 1.0
            if term_l and term_l in lowered:
                term_idf = idf.get(term_l, 1.4)
                length_bonus = 1.0 + 0.12 * min(len(term_l), 6)
                logit += weight * term_idf * length_bonus
                matched.append(term)
                continue
            tset, _ = extract_multilingual_tokens(term_l)
            overlap = query_token_set & tset
            if overlap:
                partial = sum(idf.get(tok, 1.0) * min(query_counts[tok], 2) for tok in overlap)
                logit += 0.35 * weight * (partial / max(len(tset), 1))
                matched.append(term)
        dedup_matched = tuple(dict.fromkeys(matched))
        scored.append((entry, logit, dedup_matched))

    scored.sort(key=lambda row: (-row[1], row[0].hs_code))
    return scored


def temperature_calibrated_softmax(logits: Sequence[float], temperature: float) -> list[float]:
    """Compute numerically stable temperature-scaled softmax probabilities."""
    if not logits:
        return []
    scaled = [val / temperature for val in logits]
    peak = max(scaled)
    exps = [math.exp(val - peak) for val in scaled]
    denom = sum(exps)
    if denom <= 0.0:
        return [1.0 / len(logits)] * len(logits)
    return [val / denom for val in exps]


def normalized_shannon_entropy(probs: Sequence[float]) -> float:
    """Return Shannon entropy normalized into [0, 1] by log(N)."""
    n = len(probs)
    if n <= 1:
        return 0.0
    entropy = 0.0
    for p in probs:
        if p > 1e-12:
            entropy -= p * math.log(p)
    return max(0.0, min(1.0, entropy / math.log(n)))


def classify_hs_intent(
    query_text: str,
    entries: Sequence[HsTaxonomyEntry],
    params: IntentCalibrationParams,
    top_k: int = 3,
) -> HsIntentResult:
    """Classify query into HS tariff intent with calibrated probabilities and TRAP-44 OOD gate."""
    params.validate()
    if not entries:
        rejection = OodRejectionRecord(
            query_text=query_text,
            reason_code="EMPTY_TAXONOMY",
            max_prob=0.0,
            normalized_entropy=1.0,
            top2_margin=0.0,
            max_raw_logit=0.0,
            detail="HS taxonomy registry is empty",
        )
        return HsIntentResult(
            query_text=query_text,
            is_ood_rejected=True,
            primary_hs_code=None,
            primary_category=None,
            primary_confidence=0.0,
            normalized_entropy=1.0,
            top2_margin=0.0,
            candidates=(),
            ood_rejection=rejection,
        )

    scored = score_taxonomy_logits(query_text, entries)
    logits = [row[1] for row in scored]
    probs = temperature_calibrated_softmax(logits, params.temperature)
    norm_entropy = normalized_shannon_entropy(probs)
    max_logit = logits[0] if logits else 0.0
    max_prob = probs[0] if probs else 0.0
    second_prob = probs[1] if len(probs) > 1 else 0.0
    top2_margin = max(0.0, max_prob - second_prob)

    candidates = tuple(
        HsClassificationCandidate(
            hs_code=entry.hs_code,
            category_name=entry.category_name,
            raw_logit=raw_logit,
            calibrated_prob=prob,
            matched_terms=matched,
        )
        for (entry, raw_logit, matched), prob in zip(scored[: max(top_k, 1)], probs[: max(top_k, 1)])
    )

    # TRAP-44: Calibrated OOD / unknown-commodity rejection instead of forced top-1 classification.
    rejection_reason: str | None = None
    rejection_detail = ""
    if not query_text.strip() or max_logit < params.min_lexical_signal:
        rejection_reason = "OOD_NO_TAXONOMY_SIGNAL"
        rejection_detail = (
            f"Query lacks recognizable HS lexical signal (max_logit={max_logit:.4f} < {params.min_lexical_signal:.4f})"
        )
    elif max_prob < params.min_confidence:
        rejection_reason = "OOD_LOW_CONFIDENCE"
        rejection_detail = (
            f"Calibrated confidence {max_prob:.4f} below floor {params.min_confidence:.4f}"
        )
    elif norm_entropy > params.max_normalized_entropy:
        rejection_reason = "OOD_HIGH_ENTROPY"
        rejection_detail = (
            f"Normalized entropy {norm_entropy:.4f} exceeds ceiling {params.max_normalized_entropy:.4f}"
        )
    elif top2_margin < params.min_top2_margin:
        rejection_reason = "OOD_AMBIGUOUS_MARGIN"
        rejection_detail = (
            f"Top-2 probability margin {top2_margin:.4f} below minimum {params.min_top2_margin:.4f}"
        )

    if rejection_reason is not None:
        return HsIntentResult(
            query_text=query_text,
            is_ood_rejected=True,
            primary_hs_code=None,
            primary_category=None,
            primary_confidence=max_prob,
            normalized_entropy=norm_entropy,
            top2_margin=top2_margin,
            candidates=candidates,
            ood_rejection=OodRejectionRecord(
                query_text=query_text,
                reason_code=rejection_reason,
                max_prob=max_prob,
                normalized_entropy=norm_entropy,
                top2_margin=top2_margin,
                max_raw_logit=max_logit,
                detail=rejection_detail,
            ),
        )

    best = candidates[0]
    return HsIntentResult(
        query_text=query_text,
        is_ood_rejected=False,
        primary_hs_code=best.hs_code,
        primary_category=best.category_name,
        primary_confidence=best.calibrated_prob,
        normalized_entropy=norm_entropy,
        top2_margin=top2_margin,
        candidates=candidates,
        ood_rejection=None,
    )
