"""SQLite WAL clearance verification service with automatic revision-hash cache invalidation."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Sequence

from crossborder_duty_recall.core import CustomsStore
from crossborder_duty_recall.customs_clearance_check.clearance_cache_verifier import (
    build_clearance_cache_key,
    check_port_facility_readiness,
    synthesize_clearance_verdict,
    verify_cache_entry_freshness,
)
from crossborder_duty_recall.customs_clearance_check.contracts import (
    BatchClearanceSummary,
    CacheInvalidationReport,
    ClearanceCacheEntry,
    ClearanceCandidateInput,
    ClearanceVerdict,
)
from crossborder_duty_recall.port_quota_enforcer.contracts import DutyLineItem
from crossborder_duty_recall.port_quota_enforcer.service import PortQuotaEnforcerService
from crossborder_duty_recall.tariff_contraband_gate.service import TariffContrabandGateService


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class CustomsClearanceCheckService:
    """Verifies bonded port clearance and invalidates cached verdicts on tariff revision change."""

    def __init__(
        self,
        store: CustomsStore,
        tariff_gate: TariffContrabandGateService,
        quota_enforcer: PortQuotaEnforcerService,
        ports_config: dict[str, Any],
    ) -> None:
        self._store = store
        self._tariff_gate = tariff_gate
        self._quota_enforcer = quota_enforcer
        self._ports_config = ports_config

    def invalidate_stale_cache(self, active_revision_hash: str | None = None) -> CacheInvalidationReport:
        """Delete all cached clearance verdicts bound to superseded tariff revision hashes (TRAP-54)."""
        target_hash = active_revision_hash
        if target_hash is None:
            active = self._tariff_gate.get_active_revision()
            if active is None:
                raise ValueError("No active tariff revision available for cache invalidation")
            target_hash = active.revision_hash

        with self._store.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM clearance_cache WHERE tariff_revision_hash != ?",
                (target_hash,),
            )
            evicted = int(cursor.rowcount or 0)
            rem_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM clearance_cache WHERE tariff_revision_hash = ?",
                (target_hash,),
            ).fetchone()
            remaining = int(rem_row["cnt"]) if rem_row else 0

        return CacheInvalidationReport(
            active_tariff_revision_hash=target_hash,
            evicted_count=evicted,
            remaining_valid_count=remaining,
        )

    def fetch_cache_entry_strict(
        self,
        cache_key: str,
        expected_revision_hash: str,
        expected_quota_epoch: int,
    ) -> ClearanceVerdict | None:
        """Read a cache entry and raise ClearanceCacheStaleError if revision/epoch mismatches."""
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM clearance_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        verdict = ClearanceVerdict.from_dict(json.loads(str(row["verdict_json"])), from_cache=True)
        entry = ClearanceCacheEntry(
            cache_key=str(row["cache_key"]),
            port_code=str(row["port_code"]),
            sku_id=str(row["sku_id"]),
            hs_code=str(row["hs_code"]),
            tariff_revision_hash=str(row["tariff_revision_hash"]),
            buyer_quota_epoch=int(row["buyer_quota_epoch"]),
            verdict=verdict,
            cached_at=str(row["cached_at"]),
        )
        verify_cache_entry_freshness(
            entry=entry,
            expected_tariff_revision_hash=expected_revision_hash,
            expected_buyer_quota_epoch=expected_quota_epoch,
            raise_on_stale=True,
        )
        return verdict

    def verify_candidate(
        self,
        candidate: ClearanceCandidateInput,
        buyer_id: str,
        evaluation_date: str,
    ) -> tuple[ClearanceVerdict, int]:
        """Verify one candidate using revision-bound SQLite cache; returns (verdict, stale_evictions)."""
        active = self._tariff_gate.get_active_revision()
        if active is None:
            raise ValueError("No active tariff revision published")

        inv_report = self.invalidate_stale_cache(active.revision_hash)
        quota_snapshot = self._quota_enforcer.get_or_init_buyer_quota(buyer_id)
        cache_key = build_clearance_cache_key(
            port_code=candidate.port_code,
            sku_id=candidate.sku_id,
            hs_code=candidate.hs_code,
            origin_country=candidate.origin_country,
            buyer_id=buyer_id,
            evaluation_date=evaluation_date,
            tariff_revision_hash=active.revision_hash,
            buyer_quota_epoch=quota_snapshot.quota_epoch,
        )

        cached = self.fetch_cache_entry_strict(
            cache_key=cache_key,
            expected_revision_hash=active.revision_hash,
            expected_quota_epoch=quota_snapshot.quota_epoch,
        )
        if cached is not None:
            return cached, inv_report.evicted_count

        port_ready = check_port_facility_readiness(candidate, self._ports_config)
        contraband = self._tariff_gate.evaluate_candidate(
            sku_id=candidate.sku_id,
            port_code=candidate.port_code,
            hs_code=candidate.hs_code,
            origin_country=candidate.origin_country,
            evaluation_date=evaluation_date,
        )
        quota_eval = None
        if port_ready[0] and contraband.allowed:
            line_item = DutyLineItem(
                sku_id=candidate.sku_id,
                hs_code=candidate.hs_code,
                declared_price_cny=candidate.declared_price_cny,
                shipping_cny=candidate.shipping_cny,
                quantity=1,
                vat_rate=contraband.vat_rate,
                consumption_tax_rate=contraband.consumption_tax_rate,
            )
            quota_eval = self._quota_enforcer.evaluate_item_quota(buyer_id, line_item)

        verdict = synthesize_clearance_verdict(
            candidate=candidate,
            buyer_id=buyer_id,
            port_ready=port_ready,
            contraband=contraband,
            quota_eval=quota_eval,
            buyer_quota_epoch=quota_snapshot.quota_epoch,
        )

        now = _utc_now_iso()
        with self._store.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO clearance_cache (
                    cache_key, port_code, sku_id, hs_code,
                    tariff_revision_hash, buyer_quota_epoch, verdict_json, cached_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cache_key,
                    candidate.port_code,
                    candidate.sku_id,
                    candidate.hs_code,
                    active.revision_hash,
                    quota_snapshot.quota_epoch,
                    json.dumps(verdict.to_dict(), ensure_ascii=False),
                    now,
                ),
            )
        return verdict, inv_report.evicted_count

    def verify_batch(
        self,
        candidates: Sequence[ClearanceCandidateInput],
        buyer_id: str,
        evaluation_date: str,
    ) -> BatchClearanceSummary:
        """Verify a batch of candidates, collecting cache hit/miss and stale eviction stats."""
        active = self._tariff_gate.get_active_revision()
        if active is None:
            raise ValueError("No active tariff revision published")

        total_evicted = self.invalidate_stale_cache(active.revision_hash).evicted_count
        quota_snapshot = self._quota_enforcer.get_or_init_buyer_quota(buyer_id)
        verdicts: list[ClearanceVerdict] = []
        cache_hits = 0
        cache_misses = 0

        for cand in candidates:
            verdict, ev = self.verify_candidate(cand, buyer_id, evaluation_date)
            total_evicted += ev
            if verdict.from_cache:
                cache_hits += 1
            else:
                cache_misses += 1
            verdicts.append(verdict)

        cleared_count = sum(1 for v in verdicts if v.cleared)
        return BatchClearanceSummary(
            active_tariff_revision_id=active.revision_id,
            active_tariff_revision_hash=active.revision_hash,
            buyer_quota_epoch=quota_snapshot.quota_epoch,
            total_checked=len(verdicts),
            cleared_count=cleared_count,
            blocked_count=len(verdicts) - cleared_count,
            cache_hits=cache_hits,
            cache_misses=cache_misses,
            stale_evictions=total_evicted,
            verdicts=tuple(verdicts),
        )
