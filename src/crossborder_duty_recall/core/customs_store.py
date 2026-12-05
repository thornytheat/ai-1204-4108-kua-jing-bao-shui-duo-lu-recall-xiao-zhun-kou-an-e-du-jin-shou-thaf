"""SQLite WAL storage engine, schema bootstrapper, and atomic manifest IO."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


class CrossborderDutyError(Exception):
    """Base exception for cross-border bonded recall and customs clearance failures."""


class TariffWindowOverlapError(CrossborderDutyError):
    """Raised when tariff or embargo rules have overlapping effective date windows."""


class OodCommodityRejectedError(CrossborderDutyError):
    """Raised when an input commodity query falls outside known HS taxonomy bounds."""


class CustomsQuotaExceededError(CrossborderDutyError):
    """Raised when a buyer order exceeds single-order or annual statutory quota."""


class MergedOrderLimitExceededError(CustomsQuotaExceededError):
    """Raised when a consolidated multi-item merged basket exceeds the 5,000 CNY single-order limit."""


class YearQuotaLedgerClosedError(CustomsQuotaExceededError):
    """Raised when a new quota debit targets a calendar-year ledger that has already been closed."""


class QuotaRefundError(CrossborderDutyError):
    """Raised when a quota refund is unknown, over the refundable amount, or violates refund state."""


class ContrabandConflictError(CrossborderDutyError):
    """Raised when conflicting embargo rules cannot be reconciled cleanly."""


class ClearanceCacheStaleError(CrossborderDutyError):
    """Raised when a cached clearance verdict belongs to a superseded tariff revision."""


class InvalidPortConfigError(CrossborderDutyError):
    """Raised when port configuration is malformed or references an unknown port."""


SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS tariff_revisions (
    revision_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    revision_id TEXT NOT NULL UNIQUE,
    revision_hash TEXT NOT NULL,
    published_by TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tariff_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    revision_id TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    port_code TEXT NOT NULL,
    hs_code TEXT NOT NULL,
    origin_country TEXT NOT NULL,
    sku_id TEXT,
    rule_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    vat_rate TEXT NOT NULL,
    consumption_tax_rate TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    effective_to TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (revision_id) REFERENCES tariff_revisions(revision_id)
);

CREATE INDEX IF NOT EXISTS idx_tariff_rules_rev_hs
    ON tariff_rules(revision_id, hs_code, port_code);

CREATE TABLE IF NOT EXISTS buyer_quota_ledger (
    buyer_id TEXT PRIMARY KEY,
    annual_year INTEGER NOT NULL,
    annual_limit_cny TEXT NOT NULL,
    annual_used_cny TEXT NOT NULL,
    single_order_limit_cny TEXT NOT NULL,
    quota_epoch INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quota_reservations (
    reservation_id TEXT PRIMARY KEY,
    buyer_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    order_value_cny TEXT NOT NULL,
    duty_total_cny TEXT NOT NULL,
    tariff_revision_hash TEXT NOT NULL,
    allocation_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (buyer_id) REFERENCES buyer_quota_ledger(buyer_id)
);

CREATE TABLE IF NOT EXISTS clearance_cache (
    cache_key TEXT PRIMARY KEY,
    port_code TEXT NOT NULL,
    sku_id TEXT NOT NULL,
    hs_code TEXT NOT NULL,
    tariff_revision_hash TEXT NOT NULL,
    buyer_quota_epoch INTEGER NOT NULL,
    verdict_json TEXT NOT NULL,
    cached_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_clearance_cache_rev
    ON clearance_cache(tariff_revision_hash);

CREATE TABLE IF NOT EXISTS border_decision_logs (
    decision_id TEXT PRIMARY KEY,
    buyer_id TEXT NOT NULL,
    port_code TEXT NOT NULL,
    query_text TEXT NOT NULL,
    tariff_revision_id TEXT NOT NULL,
    tariff_revision_hash TEXT NOT NULL,
    buyer_quota_epoch INTEGER NOT NULL,
    eligible_count INTEGER NOT NULL,
    blocked_count INTEGER NOT NULL,
    ood_rejected INTEGER NOT NULL,
    chain_digest TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decision_rejection_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id TEXT NOT NULL,
    sku_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    detail TEXT NOT NULL,
    tariff_revision_hash TEXT NOT NULL,
    FOREIGN KEY (decision_id) REFERENCES border_decision_logs(decision_id)
);

CREATE INDEX IF NOT EXISTS idx_rejection_receipts_decision
    ON decision_rejection_receipts(decision_id);

-- M8 cross-year quota ledger: one independent natural-year row per (buyer_id, annual_year).
-- Money is stored both as canonical TEXT CNY strings and authoritative INTEGER cents so that
-- concurrent deduction guards can be evaluated atomically inside SQLite.
CREATE TABLE IF NOT EXISTS buyer_year_quota_ledger (
    buyer_id TEXT NOT NULL,
    annual_year INTEGER NOT NULL,
    annual_limit_cny TEXT NOT NULL,
    annual_limit_cents INTEGER NOT NULL,
    used_cny TEXT NOT NULL DEFAULT '0.00',
    used_cents INTEGER NOT NULL DEFAULT 0,
    debited_cny TEXT NOT NULL DEFAULT '0.00',
    debited_cents INTEGER NOT NULL DEFAULT 0,
    refunded_cny TEXT NOT NULL DEFAULT '0.00',
    refunded_cents INTEGER NOT NULL DEFAULT 0,
    post_close_adjustment_cny TEXT NOT NULL DEFAULT '0.00',
    post_close_adjustment_cents INTEGER NOT NULL DEFAULT 0,
    closed INTEGER NOT NULL DEFAULT 0,
    closed_at TEXT,
    closed_used_cny TEXT,
    closed_used_cents INTEGER,
    quota_epoch INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (buyer_id, annual_year)
);

CREATE TABLE IF NOT EXISTS cross_year_orders (
    order_id TEXT PRIMARY KEY,
    order_no TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    buyer_id TEXT NOT NULL,
    order_placed_at TEXT NOT NULL,
    order_year INTEGER NOT NULL,
    attribution_policy_id TEXT NOT NULL,
    attribution_ruling_json TEXT NOT NULL,
    basket_value_cny TEXT NOT NULL,
    basket_value_cents INTEGER NOT NULL,
    single_order_limit_cny TEXT NOT NULL,
    duty_total_cny TEXT NOT NULL,
    duty_total_cents INTEGER NOT NULL,
    tariff_revision_hash TEXT NOT NULL DEFAULT '',
    sort_by TEXT NOT NULL DEFAULT 'sku_id',
    items_json TEXT NOT NULL,
    allocations_json TEXT NOT NULL,
    receipt_json TEXT NOT NULL,
    clearance_status TEXT NOT NULL DEFAULT 'PLACED',
    clearance_at TEXT,
    clearance_year INTEGER,
    clearance_event_id TEXT,
    refund_status TEXT NOT NULL DEFAULT 'NONE',
    refunded_cny TEXT NOT NULL DEFAULT '0.00',
    refunded_cents INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (buyer_id, order_year)
        REFERENCES buyer_year_quota_ledger(buyer_id, annual_year)
);

CREATE INDEX IF NOT EXISTS idx_cross_year_orders_buyer_year
    ON cross_year_orders(buyer_id, order_year);
CREATE INDEX IF NOT EXISTS idx_cross_year_orders_clearance
    ON cross_year_orders(clearance_status, clearance_year);

CREATE TABLE IF NOT EXISTS quota_clearance_events (
    event_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL UNIQUE,
    buyer_id TEXT NOT NULL,
    clearance_at TEXT NOT NULL,
    clearance_year INTEGER NOT NULL,
    declaration_no TEXT NOT NULL DEFAULT '',
    port_code TEXT NOT NULL DEFAULT '',
    is_cross_year INTEGER NOT NULL DEFAULT 0,
    ruling_json TEXT NOT NULL,
    receipt_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quota_refund_records (
    refund_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    order_id TEXT NOT NULL,
    buyer_id TEXT NOT NULL,
    attribution_year INTEGER NOT NULL,
    refund_amount_cny TEXT NOT NULL,
    refund_amount_cents INTEGER NOT NULL,
    reason_code TEXT NOT NULL,
    reason_detail TEXT NOT NULL DEFAULT '',
    refunded_at TEXT NOT NULL,
    post_close_adjustment INTEGER NOT NULL DEFAULT 0,
    receipt_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quota_refunds_order
    ON quota_refund_records(order_id);
CREATE INDEX IF NOT EXISTS idx_quota_refunds_buyer_year
    ON quota_refund_records(buyer_id, attribution_year);

CREATE TABLE IF NOT EXISTS quota_year_close_receipts (
    receipt_no TEXT PRIMARY KEY,
    buyer_id TEXT NOT NULL,
    annual_year INTEGER NOT NULL,
    receipt_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (buyer_id, annual_year)
);

CREATE TABLE IF NOT EXISTS cross_year_attribution_rulings (
    ruling_id TEXT PRIMARY KEY,
    policy_id TEXT NOT NULL,
    buyer_id TEXT NOT NULL DEFAULT '',
    order_id TEXT NOT NULL DEFAULT '',
    order_placed_at TEXT,
    clearance_at TEXT,
    refunded_at TEXT,
    order_year INTEGER,
    clearance_year INTEGER,
    refund_event_year INTEGER,
    debit_attribution_year INTEGER NOT NULL,
    refund_attribution_year INTEGER NOT NULL,
    is_cross_year_clearance INTEGER NOT NULL DEFAULT 0,
    is_cross_year_refund INTEGER NOT NULL DEFAULT 0,
    ruling_json TEXT NOT NULL,
    basis_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_attribution_rulings_order
    ON cross_year_attribution_rulings(order_id);

-- Atomic idempotency claims for M8 order / clearance / refund / year-close retries.
-- The UNIQUE key is the first write in each state-changing transaction, so a
-- concurrent retry loses the claim, rolls back its own mutations and replays the
-- persisted receipt instead of double-debiting / double-refunding.
CREATE TABLE IF NOT EXISTS quota_idempotency_claims (
    idempotency_key TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    buyer_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
"""


def canonical_sha256(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over JSON-serializable payloads."""
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def write_atomic_json(target_path: str | Path, payload: Any) -> Path:
    """Atomically write JSON to disk via sibling temporary file, fsync, and os.replace."""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return dest


def load_port_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load bonded port configuration JSON from explicit path, env var, or default config."""
    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(Path(config_path))
    env_path = os.environ.get("CBDR_CONFIG_PATH")
    if env_path:
        candidates.append(Path(env_path))
    project_root = Path(__file__).resolve().parents[3]
    candidates.append(project_root / "configs" / "bonded_ports.json")
    candidates.append(Path.cwd() / "configs" / "bonded_ports.json")

    for candidate in candidates:
        if candidate.is_file():
            data = json.loads(candidate.read_text(encoding="utf-8"))
            if "ports" not in data or "statutory_limits" not in data:
                raise InvalidPortConfigError(f"Missing required keys in {candidate}")
            return data
    raise InvalidPortConfigError("Unable to locate bonded_ports.json configuration")


class CustomsStore:
    """SQLite WAL storage gateway shared across stateful customs domain services."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._raw_path = str(db_path)
        self._is_memory = self._raw_path == ":memory:"
        if not self._is_memory:
            Path(self._raw_path).parent.mkdir(parents=True, exist_ok=True)
        self._shared_conn: sqlite3.Connection | None = None
        if self._is_memory:
            self._shared_conn = self._open_connection()
        self.initialize_schema()

    @property
    def db_path(self) -> str:
        """Return configured SQLite database path."""
        return self._raw_path

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._raw_path, timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        if not self._is_memory:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a SQLite connection wrapped in an atomic commit/rollback transaction."""
        if self._is_memory:
            assert self._shared_conn is not None
            conn = self._shared_conn
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return

        conn = self._open_connection()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize_schema(self) -> None:
        """Create all tables and indices idempotently."""
        with self.transaction() as conn:
            conn.executescript(SCHEMA_DDL)

    def journal_mode(self) -> str:
        """Inspect active SQLite journal mode for diagnostics and tests."""
        with self.transaction() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def close(self) -> None:
        """Close persistent in-memory connection when present."""
        if self._shared_conn is not None:
            self._shared_conn.close()
            self._shared_conn = None
