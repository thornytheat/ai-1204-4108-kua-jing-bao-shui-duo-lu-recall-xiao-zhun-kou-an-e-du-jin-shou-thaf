"""Per-channel score calibration and weighted RRF rank fusion (TRAP-50)."""

from __future__ import annotations

import math
from statistics import mean, pstdev
from typing import Sequence

from crossborder_duty_recall.bonded_recall_calibrator.contracts import (
    CalibratedCandidate,
    CalibrationConfig,
    ChannelFeed,
    ChannelHit,
    RecallCalibrationSummary,
)


def _sanitize_score(value: float) -> tuple[float, bool]:
    """Replace NaN or infinite raw scores with 0.0 and report sanitization."""
    if not math.isfinite(value):
        return 0.0, True
    return float(value), False


def calibrate_channel_scores(hits: Sequence[ChannelHit]) -> tuple[dict[tuple[str, str], float], dict[tuple[str, str], int], int]:
    """Normalize a single channel's raw scores onto [0, 1] using hybrid z-sigmoid + rank-order scaling.

    This neutralizes incompatible raw score scales across lexical BM25, cosine vector similarity,
    and 30-day bonded warehouse sales volume before cross-channel fusion (TRAP-50).
    """
    if not hits:
        return {}, {}, 0

    sanitized_count = 0
    dedup_best: dict[tuple[str, str], tuple[float, int, ChannelHit]] = {}
    for idx, hit in enumerate(hits, start=1):
        clean_score, was_bad = _sanitize_score(hit.raw_score)
        if was_bad:
            sanitized_count += 1
        key = (hit.sku_id, hit.port_code)
        eff_rank = hit.rank if hit.rank > 0 else idx
        existing = dedup_best.get(key)
        if existing is None or clean_score > existing[0] or (
            clean_score == existing[0] and eff_rank < existing[1]
        ):
            dedup_best[key] = (clean_score, eff_rank, hit)

    ordered = sorted(
        dedup_best.items(),
        key=lambda item: (-item[1][0], item[1][1], item[0][0], item[0][1]),
    )
    scores = [entry[1][0] for entry in ordered]
    mu = mean(scores)
    sigma = pstdev(scores) if len(scores) > 1 else 0.0
    lo, hi = min(scores), max(scores)
    span = hi - lo

    calibrated: dict[tuple[str, str], float] = {}
    ranks: dict[tuple[str, str], int] = {}
    n = len(ordered)

    for dense_rank, (key, (score, _orig_rank, _hit)) in enumerate(ordered, start=1):
        ranks[key] = dense_rank
        if span <= 1e-12 or sigma <= 1e-12:
            # Degenerate constant-score channel: fall back smoothly to reciprocal rank quantile.
            rank_norm = 1.0 - ((dense_rank - 1) / max(n, 1))
            calibrated[key] = max(0.05, min(1.0, 0.5 + 0.45 * (rank_norm - 0.5)))
        else:
            z_val = max(-6.0, min(6.0, (score - mu) / sigma))
            z_sigmoid = 1.0 / (1.0 + math.exp(-z_val))
            minmax = (score - lo) / span
            calibrated[key] = max(0.0, min(1.0, 0.6 * z_sigmoid + 0.4 * minmax))

    return calibrated, ranks, sanitized_count


def fuse_multi_channel_feeds(
    feeds: Sequence[ChannelFeed],
    config: CalibrationConfig,
) -> RecallCalibrationSummary:
    """Fuse multi-channel hits using calibrated scores and weighted RRF (TRAP-50)."""
    config.validate()
    total_raw_hits = sum(len(feed.hits) for feed in feeds)
    channels_used = tuple(feed.channel_name for feed in feeds if feed.hits)
    if not channels_used:
        return RecallCalibrationSummary(
            total_raw_hits=0,
            unique_candidates=0,
            channels_used=(),
            sanitized_non_finite_scores=0,
            candidates=(),
        )

    hit_registry: dict[tuple[str, str], ChannelHit] = {}
    per_channel_cal: dict[str, dict[tuple[str, str], float]] = {}
    per_channel_rank: dict[str, dict[tuple[str, str], int]] = {}
    total_sanitized = 0

    for feed in feeds:
        if not feed.hits:
            continue
        cal_map, rank_map, sanitized = calibrate_channel_scores(feed.hits)
        total_sanitized += sanitized
        per_channel_cal[feed.channel_name] = cal_map
        per_channel_rank[feed.channel_name] = rank_map
        for hit in feed.hits:
            key = (hit.sku_id, hit.port_code)
            existing = hit_registry.get(key)
            if existing is None or hit.stock_qty > existing.stock_qty:
                hit_registry[key] = hit

    # Compute maximum possible weighted RRF so fused_score stays normalized in [0, 1].
    total_weight = sum(
        config.channel_weights.get(ch, 1.0) for ch in per_channel_cal
    )
    max_possible_rrf = total_weight / (config.rrf_k + 1.0) if total_weight > 0.0 else 1.0

    scored_rows: list[tuple[float, float, float, tuple[str, str], dict[str, int], dict[str, float]]] = []
    for key in sorted(hit_registry):
        raw_rrf = 0.0
        weighted_cal_num = 0.0
        weighted_cal_den = 0.0
        ch_ranks: dict[str, int] = {}
        ch_scores: dict[str, float] = {}

        for ch_name in sorted(per_channel_cal):
            weight = config.channel_weights.get(ch_name, 1.0)
            if key in per_channel_rank[ch_name]:
                rank = per_channel_rank[ch_name][key]
                cal = per_channel_cal[ch_name][key]
                raw_rrf += weight / (config.rrf_k + rank)
                weighted_cal_num += weight * cal
                weighted_cal_den += weight
                ch_ranks[ch_name] = rank
                ch_scores[ch_name] = cal

        norm_rrf = min(1.0, raw_rrf / max_possible_rrf) if max_possible_rrf > 0.0 else 0.0
        # Penalize single-channel-only items modestly compared to multi-channel consensus.
        coverage_factor = weighted_cal_den / total_weight if total_weight > 0.0 else 0.0
        mean_cal = (weighted_cal_num / weighted_cal_den) if weighted_cal_den > 0.0 else 0.0
        calibrated_channel_score = mean_cal * (0.45 + 0.55 * coverage_factor)
        fused = (
            config.rrf_rank_blend * norm_rrf
            + config.calibrated_score_blend * calibrated_channel_score
        )
        scored_rows.append((fused, norm_rrf, calibrated_channel_score, key, ch_ranks, ch_scores))

    # Deterministic tie-breaking by (-fused, -norm_rrf, sku_id, port_code).
    scored_rows.sort(key=lambda row: (-round(row[0], 10), -round(row[1], 10), row[3][0], row[3][1]))

    calibrated_candidates: list[CalibratedCandidate] = []
    for idx, (fused, norm_rrf, cal_score, key, ch_ranks, ch_scores) in enumerate(scored_rows, start=1):
        meta = hit_registry[key]
        calibrated_candidates.append(
            CalibratedCandidate(
                sku_id=meta.sku_id,
                title=meta.title,
                hs_code=meta.hs_code,
                origin_country=meta.origin_country,
                port_code=meta.port_code,
                warehouse_id=meta.warehouse_id,
                customs_mode=meta.customs_mode,
                declared_price_cny=meta.declared_price_cny,
                shipping_cny=meta.shipping_cny,
                stock_qty=meta.stock_qty,
                requires_cold_chain=meta.requires_cold_chain,
                rrf_score=norm_rrf,
                calibrated_channel_score=cal_score,
                fused_score=fused,
                channel_ranks=ch_ranks,
                channel_calibrated_scores=ch_scores,
                fused_rank=idx,
            )
        )

    return RecallCalibrationSummary(
        total_raw_hits=total_raw_hits,
        unique_candidates=len(calibrated_candidates),
        channels_used=channels_used,
        sanitized_non_finite_scores=total_sanitized,
        candidates=tuple(calibrated_candidates),
    )
