"""SQLite WAL service for cross-year quota attribution, merged orders and refunds.

Concurrency / consistency model
------------------------------
* Each natural year has an independent ``buyer_year_quota_ledger`` row keyed by
  ``(buyer_id, annual_year)`` with its own 26,000 CNY limit and epoch.
* Money is authoritative in INTEGER cents; every debit/refund is a single atomic
  conditional UPDATE (``used_cents + ? <= annual_limit_cents`` /
  ``used_cents - ? >= 0``) so concurrent writers can never overspend.
* Every state-changing call first takes an atomic ``quota_idempotency_claims`` row
  keyed by the caller-supplied idempotency key; a concurrent or repeated retry
  loses the claim, rolls back its mutations and replays the original digest-bound
  receipt.  Refund retries are therefore exactly-once in effect.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Sequence

from crossborder_duty_recall.core import (
    CustomsQuotaExceededError,
    CustomsStore,
    MergedOrderLimitExceededError,
    QuotaRefundError,
    YearQuotaLedgerClosedError,
    canonical_sha256,
    write_atomic_json,
)
from crossborder_duty_recall.cross_year_quota.attribution import (
    adjudicate_cross_year_attribution,
    isoformat_beijing,
    now_china,
)
from crossborder_duty_recall.cross_year_quota.basket import prepare_merged_basket
from crossborder_duty_recall.cross_year_quota.contracts import (
    CLEARANCE_STATUS_CLEARED,
    CLEARANCE_STATUS_PLACED,
    DEFAULT_ATTRIBUTION_POLICY,
    RECEIPT_TYPE_CLEARANCE,
    RECEIPT_TYPE_DEBIT,
    RECEIPT_TYPE_REFUND,
    RECEIPT_TYPE_YEAR_CLOSE,
    REFUND_STATUS_FULL,
    REFUND_STATUS_NONE,
    REFUND_STATUS_PARTIAL,
    CrossYearAttributionRuling,
    ClearanceEventReceipt,
    MergedOrderQuotaReceipt,
    QuotaRefundReceipt,
    YearCloseReceipt,
    YearQuotaSnapshot,
)
from crossborder_duty_recall.port_quota_enforcer.contracts import DutyLineItem
from crossborder_duty_recall.port_quota_enforcer.decimal_quota_allocator import quantize_cny

CENT = Decimal("0.01")
ZERO = Decimal("0.00")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_cents(amount: Decimal | str | int) -> int:
    return int((quantize_cny(Decimal(str(amount))) * 100).to_integral_value())


def _from_cents(cents: int) -> Decimal:
    return (Decimal(int(cents)) / Decimal(100)).quantize(CENT)


def compute_receipt_digest(receipt_dict: dict[str, Any]) -> str:
    """Digest a serialized receipt over every field except ``receipt_digest``."""
    core = {k: v for k, v in receipt_dict.items() if k != "receipt_digest"}
    return canonical_sha256(core)


def verify_receipt_dict(receipt_dict: dict[str, Any]) -> bool:
    """Verify a persisted receipt JSON's tamper-evident digest."""
    stored = str(receipt_dict.get("receipt_digest", ""))
    if not stored:
        return False
    return compute_receipt_digest(receipt_dict) == stored


def _snapshot_from_row(row: sqlite3.Row) -> YearQuotaSnapshot:
    closed_used = row["closed_used_cny"]
    return YearQuotaSnapshot(
        buyer_id=str(row["buyer_id"]),
        annual_year=int(row["annual_year"]),
        annual_limit_cny=Decimal(str(row["annual_limit_cny"])),
        used_cny=Decimal(str(row["used_cny"])),
        debited_cny=Decimal(str(row["debited_cny"])),
        refunded_cny=Decimal(str(row["refunded_cny"])),
        post_close_adjustment_cny=Decimal(str(row["post_close_adjustment_cny"])),
        closed=bool(int(row["closed"])),
        closed_at=(str(row["closed_at"]) if row["closed_at"] is not None else None),
        closed_used_cny=(Decimal(str(closed_used)) if closed_used is not None else None),
        quota_epoch=int(row["quota_epoch"]),
        updated_at=str(row["updated_at"]),
    )


class CrossYearQuotaService:
    """Year-partitioned quota ledger with cross-year ruling, merged orders and refunds."""

    def __init__(
        self,
        store: CustomsStore,
        single_order_limit_cny: Decimal = Decimal("5000.00"),
        annual_limit_cny: Decimal = Decimal("26000.00"),
        bonded_discount_rate: Decimal = Decimal("0.70"),
        attribution_policy_id: str = DEFAULT_ATTRIBUTION_POLICY,
        receipt_dir: str | Path | None = None,
    ) -> None:
        self._store = store
        self._single_limit = quantize_cny(single_order_limit_cny)
        self._annual_limit = quantize_cny(annual_limit_cny)
        self._bonded_discount = bonded_discount_rate
        self._policy_id = attribution_policy_id
        self._receipt_dir = Path(receipt_dir) if receipt_dir is not None else None
        if self._receipt_dir is not None:
            self._receipt_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ helpers

    def _export_receipt(self, receipt: Any) -> str | None:
        """Atomically deliver a receipt as a JSON file under ``receipt_dir``."""
        if self._receipt_dir is None:
            return None
        path = self._receipt_dir / f"{receipt.receipt_no}.json"
        write_atomic_json(path, receipt.to_dict())
        return str(path)

    def _refresh_ledger_text(self, conn: sqlite3.Connection, buyer_id: str, year: int) -> YearQuotaSnapshot:
        """Re-render canonical TEXT CNY columns from authoritative INTEGER cents."""
        row = conn.execute(
            "SELECT * FROM buyer_year_quota_ledger WHERE buyer_id = ? AND annual_year = ?",
            (buyer_id, year),
        ).fetchone()
        if row is None:  # pragma: no cover - callers always create the row first
            raise QuotaRefundError(f"Year quota ledger missing for {buyer_id}/{year}")
        conn.execute(
            """
            UPDATE buyer_year_quota_ledger
            SET annual_limit_cny = ?, used_cny = ?, debited_cny = ?,
                refunded_cny = ?, post_close_adjustment_cny = ?,
                closed_used_cny = CASE WHEN closed = 1 THEN ? ELSE closed_used_cny END
            WHERE buyer_id = ? AND annual_year = ?
            """,
            (
                str(_from_cents(row["annual_limit_cents"])),
                str(_from_cents(row["used_cents"])),
                str(_from_cents(row["debited_cents"])),
                str(_from_cents(row["refunded_cents"])),
                str(_from_cents(row["post_close_adjustment_cents"])),
                str(_from_cents(row["closed_used_cents"]))
                if row["closed_used_cents"] is not None
                else None,
                buyer_id,
                year,
            ),
        )
        refreshed = conn.execute(
            "SELECT * FROM buyer_year_quota_ledger WHERE buyer_id = ? AND annual_year = ?",
            (buyer_id, year),
        ).fetchone()
        return _snapshot_from_row(refreshed)

    def get_year_snapshot(self, buyer_id: str, annual_year: int | None = None) -> YearQuotaSnapshot:
        """Fetch (creating if absent) the independent quota snapshot for one natural year."""
        year = int(annual_year) if annual_year is not None else now_china().year
        now = _utc_now_iso()
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM buyer_year_quota_ledger WHERE buyer_id = ? AND annual_year = ?",
                (buyer_id, year),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO buyer_year_quota_ledger (
                        buyer_id, annual_year, annual_limit_cny, annual_limit_cents,
                        used_cny, used_cents, debited_cny, debited_cents,
                        refunded_cny, refunded_cents, post_close_adjustment_cny,
                        post_close_adjustment_cents, closed, quota_epoch, updated_at
                    ) VALUES (?, ?, ?, ?, '0.00', 0, '0.00', 0, '0.00', 0, '0.00', 0, 0, 1, ?)
                    """,
                    (buyer_id, year, str(self._annual_limit), _to_cents(self._annual_limit), now),
                )
                row = conn.execute(
                    "SELECT * FROM buyer_year_quota_ledger WHERE buyer_id = ? AND annual_year = ?",
                    (buyer_id, year),
                ).fetchone()
            return _snapshot_from_row(row)

    #: Friendly alias matching the M3 naming style.
    get_year_quota_snapshot = get_year_snapshot

    def list_year_snapshots(self, buyer_id: str) -> tuple[YearQuotaSnapshot, ...]:
        with self._store.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM buyer_year_quota_ledger WHERE buyer_id = ? ORDER BY annual_year ASC",
                (buyer_id,),
            ).fetchall()
            return tuple(_snapshot_from_row(row) for row in rows)

    def adjudicate_attribution(
        self,
        order_placed_at: Any = None,
        clearance_at: Any = None,
        refunded_at: Any = None,
        policy_id: str | None = None,
        buyer_id: str = "",
        order_id: str = "",
        *,
        persist: bool = True,
    ) -> CrossYearAttributionRuling:
        """Return the system's cross-year attribution ruling, optionally persisted."""
        ruling = adjudicate_cross_year_attribution(
            order_placed_at=order_placed_at,
            clearance_at=clearance_at,
            refunded_at=refunded_at,
            policy_id=policy_id or self._policy_id,
            buyer_id=buyer_id,
            order_id=order_id,
        )
        if persist:
            now = _utc_now_iso()
            with self._store.transaction() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO cross_year_attribution_rulings (
                        ruling_id, policy_id, buyer_id, order_id, order_placed_at,
                        clearance_at, refunded_at, order_year, clearance_year,
                        refund_event_year, debit_attribution_year,
                        refund_attribution_year, is_cross_year_clearance,
                        is_cross_year_refund, ruling_json, basis_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ruling.ruling_id,
                        ruling.policy_id,
                        buyer_id,
                        order_id,
                        ruling.order_placed_at,
                        ruling.clearance_at,
                        ruling.refunded_at,
                        ruling.order_year,
                        ruling.clearance_year,
                        ruling.refund_event_year,
                        ruling.debit_attribution_year,
                        ruling.refund_attribution_year,
                        1 if ruling.is_cross_year_clearance else 0,
                        1 if ruling.is_cross_year_refund else 0,
                        json.dumps(ruling.to_dict(), ensure_ascii=False, sort_keys=True),
                        json.dumps([b.to_dict() for b in ruling.basis], ensure_ascii=False, sort_keys=True),
                        now,
                    ),
                )
        return ruling

    def _claim(self, conn: sqlite3.Connection, key: str, scope: str, buyer_id: str) -> None:
        conn.execute(
            "INSERT INTO quota_idempotency_claims (idempotency_key, scope, buyer_id, created_at) "
            "VALUES (?, ?, ?, ?)",
            (key, scope, buyer_id, _utc_now_iso()),
        )

    def _run_idempotent(
        self,
        key: str,
        scope: str,
        buyer_id: str,
        replay_loader: Callable[[str], Any | None],
        writer: Callable[[sqlite3.Connection], Any],
    ) -> Any:
        """Claim the idempotency key, run the atomic writer, or replay on race."""
        key = str(key).strip()
        if not key:
            raise ValueError("idempotency_key is required")
        existing = replay_loader(key)
        if existing is not None:
            return existing
        try:
            with self._store.transaction() as conn:
                self._claim(conn, key, scope, buyer_id)
                result = writer(conn)
            return result
        except sqlite3.IntegrityError:
            replay = replay_loader(key)
            if replay is not None:
                return replay
            raise

    # ------------------------------------------------------------- merged order

    def _find_order_receipt(self, key: str) -> MergedOrderQuotaReceipt | None:
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM cross_year_orders WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        return MergedOrderQuotaReceipt.from_dict(json.loads(str(row["receipt_json"]))).as_replay()

    def submit_merged_order(
        self,
        buyer_id: str,
        items: Sequence[DutyLineItem],
        idempotency_key: str,
        *,
        order_placed_at: Any = None,
        tariff_revision_hash: str = "",
        order_no: str | None = None,
        sort_by: str = "sku_id",
        policy_id: str | None = None,
    ) -> MergedOrderQuotaReceipt:
        """Validate a multi-item merged basket, rule on attribution and debit the year ledger.

        The 5,000 CNY single-order limit is enforced on the consolidated basket value
        (inclusive boundary).  The debit is atomically bounded by the adjudicated
        year's remaining annual quota and is idempotent on ``idempotency_key``.
        """
        basket = prepare_merged_basket(
            items,
            single_order_limit_cny=self._single_limit,
            bonded_discount_rate=self._bonded_discount,
            sort_by=sort_by,
        )
        if not basket.within_single_order_limit:
            raise MergedOrderLimitExceededError(
                f"Merged basket value {basket.basket_value_cny} CNY across "
                f"{len(basket.line_reports)} items exceeds single-order limit "
                f"{basket.single_order_limit_cny} CNY"
            )

        placed_iso = (
            isoformat_beijing(order_placed_at)
            if order_placed_at is not None and order_placed_at != ""
            else now_china().isoformat(timespec="seconds")
        )
        ruling = adjudicate_cross_year_attribution(
            placed_iso,
            policy_id=policy_id or self._policy_id,
            buyer_id=buyer_id,
        )
        debit_year = ruling.debit_attribution_year
        amount_cents = _to_cents(basket.basket_value_cny)
        duty_cents = _to_cents(basket.duty_total_cny)

        receipt_no = "QRCP-" + canonical_sha256(
            {"kind": "debit-receipt", "buyer_id": buyer_id, "key": str(idempotency_key)}
        )[:12].upper()
        order_id = "CYORD-" + canonical_sha256(
            {"kind": "order-id", "buyer_id": buyer_id, "key": str(idempotency_key)}
        )[:12].upper()
        effective_order_no = str(order_no or order_id)
        export_path = str(self._receipt_dir / f"{receipt_no}.json") if self._receipt_dir else None

        def writer(conn: sqlite3.Connection) -> MergedOrderQuotaReceipt:
            now = _utc_now_iso()
            conn.execute(
                """
                INSERT OR IGNORE INTO buyer_year_quota_ledger (
                    buyer_id, annual_year, annual_limit_cny, annual_limit_cents,
                    used_cny, used_cents, debited_cny, debited_cents,
                    refunded_cny, refunded_cents, post_close_adjustment_cny,
                    post_close_adjustment_cents, closed, quota_epoch, updated_at
                ) VALUES (?, ?, ?, ?, '0.00', 0, '0.00', 0, '0.00', 0, '0.00', 0, 0, 1, ?)
                """,
                (buyer_id, debit_year, str(self._annual_limit), _to_cents(self._annual_limit), now),
            )
            cursor = conn.execute(
                """
                UPDATE buyer_year_quota_ledger
                SET used_cents = used_cents + ?,
                    debited_cents = debited_cents + ?,
                    quota_epoch = quota_epoch + 1,
                    updated_at = ?
                WHERE buyer_id = ? AND annual_year = ? AND closed = 0
                  AND used_cents + ? <= annual_limit_cents
                """,
                (amount_cents, amount_cents, now, buyer_id, debit_year, amount_cents),
            )
            if int(cursor.rowcount or 0) != 1:
                guard_row = conn.execute(
                    "SELECT closed, used_cents, annual_limit_cents FROM buyer_year_quota_ledger "
                    "WHERE buyer_id = ? AND annual_year = ?",
                    (buyer_id, debit_year),
                ).fetchone()
                if guard_row is not None and int(guard_row["closed"]) == 1:
                    raise YearQuotaLedgerClosedError(
                        f"Buyer {buyer_id} {debit_year} quota ledger is closed; new order "
                        f"debits against {debit_year} are rejected (late refunds use adjustments)"
                    )
                used = _from_cents(int(guard_row["used_cents"])) if guard_row else ZERO
                limit = _from_cents(int(guard_row["annual_limit_cents"])) if guard_row else self._annual_limit
                remaining = quantize_cny(limit - used)
                raise CustomsQuotaExceededError(
                    f"Merged order value {basket.basket_value_cny} CNY exceeds {debit_year} "
                    f"annual remaining quota {remaining} CNY (limit {limit})"
                )

            snapshot = self._refresh_ledger_text(conn, buyer_id, debit_year)

            receipt = MergedOrderQuotaReceipt(
                receipt_no=receipt_no,
                receipt_type=RECEIPT_TYPE_DEBIT,
                order_id=order_id,
                order_no=effective_order_no,
                buyer_id=buyer_id,
                idempotency_key=str(idempotency_key),
                issued_at=now,
                order_placed_at=ruling.order_placed_at or placed_iso,
                order_year=debit_year,
                attribution_policy_id=ruling.policy_id,
                ruling=ruling,
                basket=basket,
                year_snapshot_after=snapshot,
                annual_remaining_after_cny=snapshot.annual_remaining_cny,
                tariff_revision_hash=str(tariff_revision_hash or ""),
                idempotent_replay=False,
                receipt_digest="PENDING",
                export_path=export_path,
            )
            digest = compute_receipt_digest(receipt.to_dict())
            receipt = replace(receipt, receipt_digest=digest)

            items_json = json.dumps(
                [
                    {
                        "sku_id": item.sku_id,
                        "hs_code": item.hs_code,
                        "declared_price_cny": str(item.declared_price_cny),
                        "shipping_cny": str(item.shipping_cny),
                        "quantity": item.quantity,
                        "vat_rate": str(item.vat_rate),
                        "consumption_tax_rate": str(item.consumption_tax_rate),
                    }
                    for item in basket.items
                ],
                ensure_ascii=False,
                sort_keys=True,
            )
            conn.execute(
                """
                INSERT INTO cross_year_orders (
                    order_id, order_no, idempotency_key, buyer_id, order_placed_at,
                    order_year, attribution_policy_id, attribution_ruling_json,
                    basket_value_cny, basket_value_cents, single_order_limit_cny,
                    duty_total_cny, duty_total_cents, tariff_revision_hash, sort_by,
                    items_json, allocations_json, receipt_json,
                    clearance_status, refund_status, refunded_cny, refunded_cents,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '0.00', 0, ?, ?)
                """,
                (
                    order_id,
                    effective_order_no,
                    str(idempotency_key),
                    buyer_id,
                    receipt.order_placed_at,
                    debit_year,
                    ruling.policy_id,
                    json.dumps(ruling.to_dict(), ensure_ascii=False, sort_keys=True),
                    str(basket.basket_value_cny),
                    amount_cents,
                    str(basket.single_order_limit_cny),
                    str(basket.duty_total_cny),
                    duty_cents,
                    str(tariff_revision_hash or ""),
                    basket.sort_by,
                    items_json,
                    json.dumps([a.to_dict() for a in basket.allocations], ensure_ascii=False),
                    json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True),
                    CLEARANCE_STATUS_PLACED,
                    REFUND_STATUS_NONE,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO cross_year_attribution_rulings (
                    ruling_id, policy_id, buyer_id, order_id, order_placed_at,
                    clearance_at, refunded_at, order_year, clearance_year,
                    refund_event_year, debit_attribution_year,
                    refund_attribution_year, is_cross_year_clearance,
                    is_cross_year_refund, ruling_json, basis_json, created_at
                ) VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, NULL, NULL, ?, ?, 0, 0, ?, ?, ?)
                """,
                (
                    ruling.ruling_id,
                    ruling.policy_id,
                    buyer_id,
                    order_id,
                    ruling.order_placed_at,
                    ruling.order_year,
                    ruling.debit_attribution_year,
                    ruling.refund_attribution_year,
                    json.dumps(ruling.to_dict(), ensure_ascii=False, sort_keys=True),
                    json.dumps([b.to_dict() for b in ruling.basis], ensure_ascii=False, sort_keys=True),
                    now,
                ),
            )
            return receipt

        receipt = self._run_idempotent(
            f"MERGED_ORDER:{str(idempotency_key)}",
            "MERGED_ORDER",
            buyer_id,
            lambda claim: self._find_order_receipt(claim.removeprefix("MERGED_ORDER:")),
            writer,
        )
        if not receipt.idempotent_replay and receipt.export_path:
            path = self._export_receipt(receipt)
            if path and path != receipt.export_path:  # pragma: no cover - defensive
                receipt = replace(receipt, export_path=path)
        return receipt

    # -------------------------------------------------------------- clearance

    def _find_order_row(self, conn: sqlite3.Connection, order_ref: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM cross_year_orders WHERE order_id = ? OR order_no = ? OR idempotency_key = ?",
            (order_ref, order_ref, order_ref),
        ).fetchone()

    def _find_clearance_receipt(self, claim_key: str) -> ClearanceEventReceipt | None:
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM quota_clearance_events WHERE order_id = ?",
                (claim_key.removeprefix("CLEARANCE:"),),
            ).fetchone()
        if row is None:
            return None
        return ClearanceEventReceipt.from_dict(json.loads(str(row["receipt_json"]))).as_replay()

    def record_clearance(
        self,
        order_id: str,
        *,
        clearance_at: Any = None,
        declaration_no: str = "",
        port_code: str = "",
    ) -> ClearanceEventReceipt:
        """Register customs clearance for an order and finalize its cross-year ruling.

        Clearance never moves the quota debit: the receipt explicitly carries
        ``quota_unchanged=True`` and the adjudicated ``quota_attribution_year``.
        Retrying with the same ``order_id`` replays the original clearance receipt.
        """
        order_ref = str(order_id).strip()
        if not order_ref:
            raise ValueError("order_id is required")
        clearance_iso = (
            isoformat_beijing(clearance_at)
            if clearance_at is not None and clearance_at != ""
            else now_china().isoformat(timespec="seconds")
        )

        with self._store.transaction() as conn:
            order_row = self._find_order_row(conn, order_ref)
            if order_row is None:
                raise QuotaRefundError(f"Unknown cross-year order: {order_ref}")
            existing_event = conn.execute(
                "SELECT receipt_json FROM quota_clearance_events WHERE order_id = ?",
                (str(order_row["order_id"]),),
            ).fetchone()
            if existing_event is not None:
                return ClearanceEventReceipt.from_dict(
                    json.loads(str(existing_event["receipt_json"]))
                ).as_replay()
            order = order_row
            order_id_real = str(order["order_id"])
            buyer_id = str(order["buyer_id"])
            placed_at = str(order["order_placed_at"])
            policy_id = str(order["attribution_policy_id"])
            claim_key = f"CLEARANCE:{order_id_real}"
            event_id = "CLR-" + canonical_sha256(
                {"kind": "clearance", "order_id": order_id_real, "at": clearance_iso}
            )[:12].upper()
            receipt_no = "QRCLR-" + event_id[4:]

            def writer(wconn: sqlite3.Connection) -> ClearanceEventReceipt:
                now = _utc_now_iso()
                ruling = adjudicate_cross_year_attribution(
                    placed_at,
                    clearance_at=clearance_iso,
                    policy_id=policy_id,
                    buyer_id=buyer_id,
                    order_id=order_id_real,
                )
                clearance_year = ruling.clearance_year or int(clearance_iso[0:4])
                is_cross = bool(ruling.is_cross_year_clearance)
                receipt = ClearanceEventReceipt(
                    receipt_no=receipt_no,
                    receipt_type=RECEIPT_TYPE_CLEARANCE,
                    event_id=event_id,
                    order_id=order_id_real,
                    order_no=str(order["order_no"]),
                    buyer_id=buyer_id,
                    clearance_at=ruling.clearance_at or clearance_iso,
                    clearance_year=clearance_year,
                    declaration_no=str(declaration_no or ""),
                    port_code=str(port_code or ""),
                    order_year=int(order["order_year"]),
                    is_cross_year=is_cross,
                    quota_attribution_year=ruling.debit_attribution_year,
                    quota_unchanged=True,
                    ruling=ruling,
                    idempotent_replay=False,
                    issued_at=now,
                    receipt_digest="PENDING",
                )
                digest = compute_receipt_digest(receipt.to_dict())
                receipt = replace(receipt, receipt_digest=digest)

                wconn.execute(
                    """
                    INSERT INTO quota_clearance_events (
                        event_id, order_id, buyer_id, clearance_at, clearance_year,
                        declaration_no, port_code, is_cross_year, ruling_json,
                        receipt_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        order_id_real,
                        buyer_id,
                        receipt.clearance_at,
                        clearance_year,
                        str(declaration_no or ""),
                        str(port_code or ""),
                        1 if is_cross else 0,
                        json.dumps(ruling.to_dict(), ensure_ascii=False, sort_keys=True),
                        json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True),
                        now,
                    ),
                )
                wconn.execute(
                    """
                    UPDATE cross_year_orders
                    SET clearance_status = ?, clearance_at = ?, clearance_year = ?,
                        clearance_event_id = ?, updated_at = ?
                    WHERE order_id = ?
                    """,
                    (
                        CLEARANCE_STATUS_CLEARED,
                        receipt.clearance_at,
                        clearance_year,
                        event_id,
                        now,
                        order_id_real,
                    ),
                )
                wconn.execute(
                    """
                    INSERT OR IGNORE INTO cross_year_attribution_rulings (
                        ruling_id, policy_id, buyer_id, order_id, order_placed_at,
                        clearance_at, refunded_at, order_year, clearance_year,
                        refund_event_year, debit_attribution_year,
                        refund_attribution_year, is_cross_year_clearance,
                        is_cross_year_refund, ruling_json, basis_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        ruling.ruling_id,
                        ruling.policy_id,
                        buyer_id,
                        order_id_real,
                        ruling.order_placed_at,
                        ruling.clearance_at,
                        ruling.order_year,
                        ruling.clearance_year,
                        ruling.debit_attribution_year,
                        ruling.refund_attribution_year,
                        1 if ruling.is_cross_year_clearance else 0,
                        json.dumps(ruling.to_dict(), ensure_ascii=False, sort_keys=True),
                        json.dumps([b.to_dict() for b in ruling.basis], ensure_ascii=False, sort_keys=True),
                        now,
                    ),
                )
                return receipt

            receipt = self._run_idempotent(
                claim_key,
                "CLEARANCE",
                buyer_id,
                lambda key: self._find_clearance_receipt(key),
                writer,
            )
            if not receipt.idempotent_replay:
                self._export_receipt(receipt)
            return receipt

    # ------------------------------------------------------------------ refunds

    def _find_refund_receipt(self, key: str) -> QuotaRefundReceipt | None:
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM quota_refund_records WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        return QuotaRefundReceipt.from_dict(json.loads(str(row["receipt_json"]))).as_replay()

    def refund_quota(
        self,
        buyer_id: str,
        order_id: str,
        idempotency_key: str,
        refund_amount_cny: Decimal | str | None = None,
        *,
        reason_code: str = "BUYER_RETURN_CROSS_YEAR",
        reason_detail: str = "",
        refunded_at: Any = None,
    ) -> QuotaRefundReceipt:
        """Return quota for a refund against the order's original attribution year.

        ``refund_amount_cny`` defaults to the full remaining refundable basket value.
        The refund is idempotent on ``idempotency_key`` (retries replay the original
        receipt) and is guarded atomically against both over-refund and negative
        ledger used.  Refunds landing after the year ledger closed are recorded as
        post-close adjustments while the frozen close figure is preserved.
        """
        order_ref = str(order_id).strip()
        if not order_ref:
            raise ValueError("order_id is required")
        key = str(idempotency_key).strip()
        if not key:
            raise ValueError("idempotency_key is required")
        refund_iso = (
            isoformat_beijing(refunded_at)
            if refunded_at is not None and refunded_at != ""
            else now_china().isoformat(timespec="seconds")
        )

        with self._store.transaction() as conn:
            order_row = self._find_order_row(conn, order_ref)
            if order_row is None or str(order_row["buyer_id"]) != str(buyer_id):
                raise QuotaRefundError(
                    f"Unknown order {order_ref} for buyer {buyer_id}"
                )
            existing_refund = conn.execute(
                "SELECT receipt_json FROM quota_refund_records WHERE idempotency_key = ?",
                (key,),
            ).fetchone()
            if existing_refund is not None:
                return QuotaRefundReceipt.from_dict(
                    json.loads(str(existing_refund["receipt_json"]))
                ).as_replay()

            order_id_real = str(order_row["order_id"])
            attribution_year = int(order_row["order_year"])
            basket_cents = int(order_row["basket_value_cents"])
            already_refunded_cents = int(order_row["refunded_cents"])
            refundable_cents = basket_cents - already_refunded_cents
            if refundable_cents <= 0:
                raise QuotaRefundError(
                    f"Order {order_id_real} has no refundable quota remaining"
                )
            if refund_amount_cny is None:
                amount_cents = refundable_cents
            else:
                amount_cents = _to_cents(refund_amount_cny)
                if amount_cents <= 0:
                    raise QuotaRefundError("refund_amount_cny must be strictly positive")
                if amount_cents > refundable_cents:
                    raise QuotaRefundError(
                        f"Refund {_from_cents(amount_cents)} CNY exceeds remaining refundable "
                        f"{_from_cents(refundable_cents)} CNY on order {order_id_real}"
                    )

            refund_id = "RFD-" + canonical_sha256(
                {"kind": "refund", "buyer_id": buyer_id, "key": key}
            )[:12].upper()
            receipt_no = "QRRFD-" + refund_id[4:]

            def writer(wconn: sqlite3.Connection) -> QuotaRefundReceipt:
                now = _utc_now_iso()
                # Atomic per-order refund guard: never refund more than the basket.
                order_cursor = wconn.execute(
                    """
                    UPDATE cross_year_orders
                    SET refunded_cents = refunded_cents + ?,
                        refund_status = CASE
                            WHEN refunded_cents + ? >= basket_value_cents THEN ?
                            ELSE ?
                        END,
                        updated_at = ?
                    WHERE order_id = ? AND buyer_id = ?
                      AND refunded_cents + ? <= basket_value_cents
                    """,
                    (
                        amount_cents,
                        amount_cents,
                        REFUND_STATUS_FULL,
                        REFUND_STATUS_PARTIAL,
                        now,
                        order_id_real,
                        buyer_id,
                        amount_cents,
                    ),
                )
                if int(order_cursor.rowcount or 0) != 1:
                    raise QuotaRefundError(
                        f"Concurrent refund exceeded refundable amount on order {order_id_real}"
                    )

                # Atomic year-ledger reversal against the ORIGINAL debit year only.
                ledger_cursor = wconn.execute(
                    """
                    UPDATE buyer_year_quota_ledger
                    SET used_cents = used_cents - ?,
                        refunded_cents = refunded_cents + ?,
                        post_close_adjustment_cents =
                            post_close_adjustment_cents + CASE WHEN closed = 1 THEN ? ELSE 0 END,
                        quota_epoch = quota_epoch + 1,
                        updated_at = ?
                    WHERE buyer_id = ? AND annual_year = ? AND used_cents - ? >= 0
                    """,
                    (amount_cents, amount_cents, amount_cents, now, buyer_id, attribution_year, amount_cents),
                )
                if int(ledger_cursor.rowcount or 0) != 1:
                    raise CustomsQuotaExceededError(
                        f"Refund of {_from_cents(amount_cents)} would make {attribution_year} "
                        "ledger used negative; ledger accounting is inconsistent"
                    )

                snapshot = self._refresh_ledger_text(wconn, buyer_id, attribution_year)
                updated_order = wconn.execute(
                    "SELECT refunded_cents, refund_status FROM cross_year_orders WHERE order_id = ?",
                    (order_id_real,),
                ).fetchone()
                order_refunded_after = _from_cents(int(updated_order["refunded_cents"]))
                order_refund_status = str(updated_order["refund_status"])
                post_close = bool(snapshot.closed)

                ruling = adjudicate_cross_year_attribution(
                    str(order_row["order_placed_at"]),
                    refunded_at=refund_iso,
                    policy_id=str(order_row["attribution_policy_id"]),
                    buyer_id=buyer_id,
                    order_id=order_id_real,
                )

                receipt = QuotaRefundReceipt(
                    receipt_no=receipt_no,
                    receipt_type=RECEIPT_TYPE_REFUND,
                    refund_id=refund_id,
                    idempotency_key=key,
                    order_id=order_id_real,
                    order_no=str(order_row["order_no"]),
                    buyer_id=buyer_id,
                    attribution_year=attribution_year,
                    refund_amount_cny=_from_cents(amount_cents),
                    reason_code=str(reason_code or "QUOTA_REFUND"),
                    reason_detail=str(reason_detail or ""),
                    refunded_at=ruling.refunded_at or refund_iso,
                    post_close_adjustment=post_close,
                    year_snapshot_after=snapshot,
                    annual_remaining_after_cny=snapshot.annual_remaining_cny,
                    order_refunded_cny_after=order_refunded_after,
                    order_refund_status=order_refund_status,
                    ruling=ruling,
                    idempotent_replay=False,
                    receipt_digest="PENDING",
                )
                digest = compute_receipt_digest(receipt.to_dict())
                receipt = replace(receipt, receipt_digest=digest)

                wconn.execute(
                    """
                    INSERT INTO quota_refund_records (
                        refund_id, idempotency_key, order_id, buyer_id, attribution_year,
                        refund_amount_cny, refund_amount_cents, reason_code, reason_detail,
                        refunded_at, post_close_adjustment, receipt_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        refund_id,
                        key,
                        order_id_real,
                        buyer_id,
                        attribution_year,
                        str(receipt.refund_amount_cny),
                        amount_cents,
                        receipt.reason_code,
                        receipt.reason_detail,
                        receipt.refunded_at,
                        1 if post_close else 0,
                        json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True),
                        now,
                    ),
                )
                wconn.execute(
                    """
                    INSERT OR IGNORE INTO cross_year_attribution_rulings (
                        ruling_id, policy_id, buyer_id, order_id, order_placed_at,
                        clearance_at, refunded_at, order_year, clearance_year,
                        refund_event_year, debit_attribution_year,
                        refund_attribution_year, is_cross_year_clearance,
                        is_cross_year_refund, ruling_json, basis_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ruling.ruling_id,
                        ruling.policy_id,
                        buyer_id,
                        order_id_real,
                        ruling.order_placed_at,
                        ruling.clearance_at,
                        ruling.refunded_at,
                        ruling.order_year,
                        ruling.clearance_year,
                        ruling.refund_event_year,
                        ruling.debit_attribution_year,
                        ruling.refund_attribution_year,
                        1 if ruling.is_cross_year_clearance else 0,
                        1 if ruling.is_cross_year_refund else 0,
                        json.dumps(ruling.to_dict(), ensure_ascii=False, sort_keys=True),
                        json.dumps([b.to_dict() for b in ruling.basis], ensure_ascii=False, sort_keys=True),
                        now,
                    ),
                )
                return receipt

            claim_key = f"REFUND:{key}"
            receipt = self._run_idempotent(
                claim_key,
                "REFUND",
                buyer_id,
                lambda claim: self._find_refund_receipt(claim.removeprefix("REFUND:")),
                writer,
            )
            if not receipt.idempotent_replay:
                self._export_receipt(receipt)
            return receipt

    # ---------------------------------------------------------------- year close

    def close_year(
        self,
        buyer_id: str,
        annual_year: int | None = None,
        *,
        closed_at: Any = None,
    ) -> YearCloseReceipt:
        """Freeze one buyer's natural-year ledger.

        New debits against the closed year are rejected; refunds remain allowed as
        post-close adjustments.  Closing an already-closed year replays the original
        close receipt marked ``already_closed=True``.
        """
        year = int(annual_year) if annual_year is not None else now_china().year
        close_time = (
            isoformat_beijing(closed_at)
            if closed_at is not None and closed_at != ""
            else now_china().isoformat(timespec="seconds")
        )
        claim_key = f"YEAR_CLOSE:{buyer_id}:{year}"

        def load_close(claim: str) -> YearCloseReceipt | None:
            with self._store.transaction() as conn:
                row = conn.execute(
                    "SELECT receipt_json FROM quota_year_close_receipts "
                    "WHERE buyer_id = ? AND annual_year = ?",
                    (buyer_id, year),
                ).fetchone()
            if row is None:
                return None
            return YearCloseReceipt.from_dict(json.loads(str(row["receipt_json"]))).as_replay()

        existing = load_close(claim_key)
        if existing is not None:
            return existing

        def writer(conn: sqlite3.Connection) -> YearCloseReceipt:
            now = _utc_now_iso()
            conn.execute(
                """
                INSERT OR IGNORE INTO buyer_year_quota_ledger (
                    buyer_id, annual_year, annual_limit_cny, annual_limit_cents,
                    used_cny, used_cents, debited_cny, debited_cents,
                    refunded_cny, refunded_cents, post_close_adjustment_cny,
                    post_close_adjustment_cents, closed, quota_epoch, updated_at
                ) VALUES (?, ?, ?, ?, '0.00', 0, '0.00', 0, '0.00', 0, '0.00', 0, 0, 1, ?)
                """,
                (buyer_id, year, str(self._annual_limit), _to_cents(self._annual_limit), now),
            )
            row = conn.execute(
                "SELECT used_cny, used_cents, annual_limit_cny, annual_limit_cents, quota_epoch, closed "
                "FROM buyer_year_quota_ledger WHERE buyer_id = ? AND annual_year = ?",
                (buyer_id, year),
            ).fetchone()
            if int(row["closed"]) == 1:
                stored = conn.execute(
                    "SELECT receipt_json FROM quota_year_close_receipts WHERE buyer_id = ? AND annual_year = ?",
                    (buyer_id, year),
                ).fetchone()
                if stored is not None:
                    return YearCloseReceipt.from_dict(
                        json.loads(str(stored["receipt_json"]))
                    ).as_replay()
            closed_used = Decimal(str(row["used_cny"]))
            closed_remaining = quantize_cny(Decimal(str(row["annual_limit_cny"])) - closed_used)
            receipt_no = "QRYC-" + canonical_sha256(
                {"kind": "year-close", "buyer_id": buyer_id, "year": year}
            )[:12].upper()
            receipt = YearCloseReceipt(
                receipt_no=receipt_no,
                receipt_type=RECEIPT_TYPE_YEAR_CLOSE,
                buyer_id=buyer_id,
                annual_year=year,
                closed=True,
                already_closed=False,
                closed_at=close_time,
                closed_used_cny=closed_used,
                closed_remaining_cny=closed_remaining,
                quota_epoch=int(row["quota_epoch"]),
                receipt_digest="PENDING",
            )
            digest = compute_receipt_digest(receipt.to_dict())
            receipt = replace(receipt, receipt_digest=digest)

            cursor = conn.execute(
                """
                UPDATE buyer_year_quota_ledger
                SET closed = 1, closed_at = ?, closed_used_cny = ?, closed_used_cents = ?,
                    quota_epoch = quota_epoch + 1, updated_at = ?
                WHERE buyer_id = ? AND annual_year = ? AND closed = 0
                """,
                (
                    close_time,
                    str(closed_used),
                    _to_cents(closed_used),
                    now,
                    buyer_id,
                    year,
                ),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO quota_year_close_receipts (
                    receipt_no, buyer_id, annual_year, receipt_json, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    receipt.receipt_no,
                    buyer_id,
                    year,
                    json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True),
                    now,
                ),
            )
            if int(cursor.rowcount or 0) != 1:
                # A concurrent close already committed the freeze; replay its receipt.
                stored = conn.execute(
                    "SELECT receipt_json FROM quota_year_close_receipts "
                    "WHERE buyer_id = ? AND annual_year = ?",
                    (buyer_id, year),
                ).fetchone()
                if stored is not None:
                    return YearCloseReceipt.from_dict(
                        json.loads(str(stored["receipt_json"]))
                    )
            return receipt

        receipt = self._run_idempotent(claim_key, "YEAR_CLOSE", buyer_id, load_close, writer)
        if not receipt.already_closed and receipt.receipt_no:
            self._export_receipt(receipt)
        return receipt

    # ------------------------------------------------------------------ queries

    def list_orders(
        self,
        buyer_id: str | None = None,
        annual_year: int | None = None,
    ) -> tuple[dict[str, Any], ...]:
        """Return persisted merged-order rows (receipts embedded) for inspection."""
        sql = "SELECT receipt_json FROM cross_year_orders WHERE 1=1"
        params: list[Any] = []
        if buyer_id is not None:
            sql += " AND buyer_id = ?"
            params.append(buyer_id)
        if annual_year is not None:
            sql += " AND order_year = ?"
            params.append(int(annual_year))
        sql += " ORDER BY created_at ASC, rowid ASC"
        with self._store.transaction() as conn:
            rows = conn.execute(sql, params).fetchall()
        return tuple(
            MergedOrderQuotaReceipt.from_dict(json.loads(str(row["receipt_json"]))).to_dict()
            for row in rows
        )

    def list_refunds(
        self,
        buyer_id: str | None = None,
        order_id: str | None = None,
    ) -> tuple[QuotaRefundReceipt, ...]:
        sql = "SELECT receipt_json FROM quota_refund_records WHERE 1=1"
        params: list[Any] = []
        if buyer_id is not None:
            sql += " AND buyer_id = ?"
            params.append(buyer_id)
        if order_id is not None:
            sql += " AND order_id = ?"
            params.append(order_id)
        sql += " ORDER BY created_at ASC, rowid ASC"
        with self._store.transaction() as conn:
            rows = conn.execute(sql, params).fetchall()
        return tuple(
            QuotaRefundReceipt.from_dict(json.loads(str(row["receipt_json"]))) for row in rows
        )

    def list_clearance_events(self, buyer_id: str | None = None) -> tuple[ClearanceEventReceipt, ...]:
        sql = "SELECT receipt_json FROM quota_clearance_events WHERE 1=1"
        params: list[Any] = []
        if buyer_id is not None:
            sql += " AND buyer_id = ?"
            params.append(buyer_id)
        sql += " ORDER BY created_at ASC, rowid ASC"
        with self._store.transaction() as conn:
            rows = conn.execute(sql, params).fetchall()
        return tuple(
            ClearanceEventReceipt.from_dict(json.loads(str(row["receipt_json"]))) for row in rows
        )

    def verify_all_receipt_digests(self) -> dict[str, int]:
        """Verify digest integrity of every persisted M8 receipt; return counts."""
        checked = 0
        valid = 0
        with self._store.transaction() as conn:
            tables = (
                "cross_year_orders",
                "quota_clearance_events",
                "quota_refund_records",
                "quota_year_close_receipts",
            )
            columns = {
                "cross_year_orders": "receipt_json",
                "quota_clearance_events": "receipt_json",
                "quota_refund_records": "receipt_json",
                "quota_year_close_receipts": "receipt_json",
            }
            for table in tables:
                for row in conn.execute(f"SELECT {columns[table]} AS payload FROM {table}").fetchall():
                    checked += 1
                    if verify_receipt_dict(json.loads(str(row["payload"]))):
                        valid += 1
        return {"checked": checked, "valid": valid, "invalid": checked - valid}
