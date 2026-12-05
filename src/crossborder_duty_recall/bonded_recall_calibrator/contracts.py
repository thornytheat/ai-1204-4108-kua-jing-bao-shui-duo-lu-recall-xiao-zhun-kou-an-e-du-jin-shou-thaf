"""Public contracts for multi-channel bonded recall calibration and RRF fusion."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class CalibrationConfig:
    """Hyperparameters governing per-channel calibration and RRF fusion."""

    rrf_k: int = 60
    channel_weights: dict[str, float] = field(
        default_factory=lambda: {
            "lexical_search": 1.0,
            "semantic_vector": 1.25,
            "bonded_warehouse_pop": 0.9,
            "crossborder_repurchase": 1.1,
        }
    )
    calibrated_score_blend: float = 0.35
    rrf_rank_blend: float = 0.65

    def validate(self) -> None:
        if self.rrf_k <= 0:
            raise ValueError("rrf_k must be positive")
        if self.calibrated_score_blend < 0.0 or self.rrf_rank_blend < 0.0:
            raise ValueError("blend weights must be non-negative")
        total = self.calibrated_score_blend + self.rrf_rank_blend
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"blend weights must sum to 1.0, got {total}")


@dataclass(frozen=True)
class ChannelHit:
    """Raw candidate item emitted by a single recall channel."""

    sku_id: str
    title: str
    hs_code: str
    origin_country: str
    port_code: str
    warehouse_id: str
    customs_mode: str
    declared_price_cny: Decimal
    shipping_cny: Decimal
    stock_qty: int
    raw_score: float
    rank: int
    requires_cold_chain: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ChannelHit:
        return cls(
            sku_id=str(raw["sku_id"]),
            title=str(raw["title"]),
            hs_code=str(raw["hs_code"]),
            origin_country=str(raw["origin_country"]),
            port_code=str(raw["port_code"]),
            warehouse_id=str(raw.get("warehouse_id", "WH-DEFAULT")),
            customs_mode=str(raw.get("customs_mode", "1210")),
            declared_price_cny=Decimal(str(raw["declared_price_cny"])),
            shipping_cny=Decimal(str(raw.get("shipping_cny", "0.00"))),
            stock_qty=int(raw.get("stock_qty", 0)),
            raw_score=float(raw["raw_score"]),
            rank=int(raw.get("rank", 1)),
            requires_cold_chain=bool(raw.get("requires_cold_chain", False)),
        )


@dataclass(frozen=True)
class ChannelFeed:
    """Batch of ranked hits from one upstream recall channel."""

    channel_name: str
    score_scale: str
    hits: tuple[ChannelHit, ...]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ChannelFeed:
        hits = tuple(ChannelHit.from_dict(item) for item in raw.get("hits", ()))
        return cls(
            channel_name=str(raw["channel_name"]),
            score_scale=str(raw.get("score_scale", "unknown")),
            hits=hits,
        )


@dataclass(frozen=True)
class CalibratedCandidate:
    """Deduplicated cross-border SKU with calibrated multi-channel score and RRF rank."""

    sku_id: str
    title: str
    hs_code: str
    origin_country: str
    port_code: str
    warehouse_id: str
    customs_mode: str
    declared_price_cny: Decimal
    shipping_cny: Decimal
    stock_qty: int
    requires_cold_chain: bool
    rrf_score: float
    calibrated_channel_score: float
    fused_score: float
    channel_ranks: dict[str, int]
    channel_calibrated_scores: dict[str, float]
    fused_rank: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "title": self.title,
            "hs_code": self.hs_code,
            "origin_country": self.origin_country,
            "port_code": self.port_code,
            "warehouse_id": self.warehouse_id,
            "customs_mode": self.customs_mode,
            "declared_price_cny": str(self.declared_price_cny),
            "shipping_cny": str(self.shipping_cny),
            "stock_qty": self.stock_qty,
            "requires_cold_chain": self.requires_cold_chain,
            "rrf_score": round(self.rrf_score, 6),
            "calibrated_channel_score": round(self.calibrated_channel_score, 6),
            "fused_score": round(self.fused_score, 6),
            "channel_ranks": dict(self.channel_ranks),
            "channel_calibrated_scores": {
                k: round(v, 6) for k, v in self.channel_calibrated_scores.items()
            },
            "fused_rank": self.fused_rank,
        }


@dataclass(frozen=True)
class RecallCalibrationSummary:
    """Output envelope from multi-channel score calibration and RRF fusion."""

    total_raw_hits: int
    unique_candidates: int
    channels_used: tuple[str, ...]
    sanitized_non_finite_scores: int
    candidates: tuple[CalibratedCandidate, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_raw_hits": self.total_raw_hits,
            "unique_candidates": self.unique_candidates,
            "channels_used": list(self.channels_used),
            "sanitized_non_finite_scores": self.sanitized_non_finite_scores,
            "candidates": [c.to_dict() for c in self.candidates],
        }
