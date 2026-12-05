"""Service facade for multi-channel bonded recall calibration and fusion."""

from __future__ import annotations

from typing import Any, Sequence

from crossborder_duty_recall.bonded_recall_calibrator.contracts import (
    CalibrationConfig,
    ChannelFeed,
    RecallCalibrationSummary,
)
from crossborder_duty_recall.bonded_recall_calibrator.rrf_score_calibrator import (
    fuse_multi_channel_feeds,
)


class BondedRecallCalibratorService:
    """Calibrates heterogeneous recall channel scores and performs weighted RRF fusion."""

    def __init__(self, config: CalibrationConfig | None = None) -> None:
        self._config = config or CalibrationConfig()
        self._config.validate()

    @classmethod
    def from_config(cls, app_config: dict[str, Any]) -> BondedRecallCalibratorService:
        """Instantiate calibrator service from bonded_ports.json recall_calibration block."""
        sec = app_config.get("recall_calibration", {})
        weights = {str(k): float(v) for k, v in sec.get("channel_weights", {}).items()}
        cfg = CalibrationConfig(
            rrf_k=int(sec.get("rrf_k", 60)),
            channel_weights=weights or CalibrationConfig().channel_weights,
            calibrated_score_blend=float(sec.get("calibrated_score_blend", 0.35)),
            rrf_rank_blend=float(sec.get("rrf_rank_blend", 0.65)),
        )
        return cls(config=cfg)

    @property
    def config(self) -> CalibrationConfig:
        """Return active calibration configuration."""
        return self._config

    def fuse_feeds(
        self,
        feeds: Sequence[ChannelFeed],
        target_port: str | None = None,
        top_n: int | None = None,
    ) -> RecallCalibrationSummary:
        """Fuse structured channel feeds, optionally filtering to one bonded port and top-N."""
        filtered_feeds: list[ChannelFeed] = []
        for feed in feeds:
            if target_port:
                port_hits = tuple(h for h in feed.hits if h.port_code == target_port)
                filtered_feeds.append(
                    ChannelFeed(
                        channel_name=feed.channel_name,
                        score_scale=feed.score_scale,
                        hits=port_hits,
                    )
                )
            else:
                filtered_feeds.append(feed)

        summary = fuse_multi_channel_feeds(filtered_feeds, self._config)
        if top_n is not None and top_n >= 0 and len(summary.candidates) > top_n:
            return RecallCalibrationSummary(
                total_raw_hits=summary.total_raw_hits,
                unique_candidates=summary.unique_candidates,
                channels_used=summary.channels_used,
                sanitized_non_finite_scores=summary.sanitized_non_finite_scores,
                candidates=summary.candidates[:top_n],
            )
        return summary

    def fuse_from_payload(
        self,
        raw_feeds: Sequence[dict[str, Any]],
        target_port: str | None = None,
        top_n: int | None = None,
    ) -> RecallCalibrationSummary:
        """Parse JSON-like channel feed dictionaries and run calibration + RRF fusion."""
        parsed = [ChannelFeed.from_dict(item) for item in raw_feeds]
        return self.fuse_feeds(parsed, target_port=target_port, top_n=top_n)

    def channel_contribution_report(self, summary: RecallCalibrationSummary) -> dict[str, Any]:
        """Summarize per-channel hit counts and top-1 dominance ratio for diagnostics."""
        counts: dict[str, int] = {ch: 0 for ch in summary.channels_used}
        multi_channel_hits = 0
        for cand in summary.candidates:
            if len(cand.channel_ranks) >= 2:
                multi_channel_hits += 1
            for ch in cand.channel_ranks:
                counts[ch] = counts.get(ch, 0) + 1
        top_sku = summary.candidates[0].sku_id if summary.candidates else None
        return {
            "channels": counts,
            "multi_channel_consensus_count": multi_channel_hits,
            "top_fused_sku": top_sku,
            "sanitized_non_finite_scores": summary.sanitized_non_finite_scores,
        }
