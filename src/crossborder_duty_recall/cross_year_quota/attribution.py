"""Deterministic cross-year attribution adjudication and its explicit basis.

The business tension this module rules on:

* Binding quota debit *and* refund to the order year (``ORDER_YEAR_LOCK_...``)
  prevents a refund raised in year N+1 from inflating the buyer's fresh year-N+1
  quota, but leaves the already-closed order year receiving late refund entries.
* Attributing by customs-clearance instant (``CLEARANCE_YEAR_AT_CUSTOMS``) makes
  period close a clean zeroing boundary, but a large basket ordered on 2026-12-31
  and cleared on 2027-01-01 is counted against 2027 quota and can be rejected by
  the annual cap -- a year-end customer complaint.

The system's adjudicated caliber is the hybrid ``ORDER_YEAR_LOCK_WITH_POST_CLOSE_ADJUSTMENT``:
the quota occupation is locked to the order's natural year (Beijing time) at order
submission; clearance is an event carrying its own clearance year and is reported
against the clearance period but never moves the quota; refunds always reverse the
original debit year and are idempotent; closed year ledgers freeze their close
figure while late refunds are recorded as audited post-close adjustments instead
of silently rewriting the closed baseline.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any

from crossborder_duty_recall.core import canonical_sha256
from crossborder_duty_recall.cross_year_quota.contracts import (
    DEFAULT_ATTRIBUTION_POLICY,
    POLICY_CLEARANCE_YEAR_SETTLE,
    POLICY_NAMES_ZH,
    POLICY_ORDER_YEAR_LOCK_ADJUSTMENT,
    AttributionBasis,
    AttributionReason,
    CrossYearAttributionRuling,
)

#: China Standard Time has been a fixed UTC+8 offset with no DST since 1992.
CHINA_STANDARD_TIME = timezone(timedelta(hours=8), name="Asia/Shanghai")

_POLICY_CHOICES = (
    POLICY_ORDER_YEAR_LOCK_ADJUSTMENT,
    POLICY_CLEARANCE_YEAR_SETTLE,
)


def now_china() -> datetime:
    """Return the current wall-clock time in Beijing natural-year timezone."""
    return datetime.now(timezone.utc).astimezone(CHINA_STANDARD_TIME)


def parse_business_datetime(value: Any, *, assume_tz: timezone | None = CHINA_STANDARD_TIME) -> datetime:
    """Parse a business timestamp into an aware ``datetime`` normalized to Beijing time.

    Accepts ``datetime``/``date`` instances and ISO-8601 strings (``Z`` suffix and
    explicit offsets supported).  Naive timestamps are interpreted as Beijing local
    time because the statutory natural-year boundary for cross-border quota is the
    China calendar year (2026-01-01 00:00:00 +08:00 .. 2026-12-31 23:59:59 +08:00).
    """
    if value is None or value == "":
        raise ValueError("business timestamp is required")
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day, tzinfo=assume_tz)
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"Unparseable business timestamp: {value!r}") from exc
    else:
        raise TypeError(f"Unsupported timestamp type: {type(value).__name__}")

    if dt.tzinfo is None:
        if assume_tz is None:
            return dt
        dt = dt.replace(tzinfo=assume_tz)
    return dt.astimezone(CHINA_STANDARD_TIME)


def business_year(value: Any) -> int:
    """Return the Beijing natural year of a business timestamp."""
    return parse_business_datetime(value).year


def isoformat_beijing(value: Any) -> str:
    """Normalize a timestamp to an ISO-8601 string carrying the +08:00 offset."""
    return parse_business_datetime(value).isoformat(timespec="seconds")


def statutory_basis_catalog() -> tuple[AttributionBasis, ...]:
    """Return the fixed basis catalog the adjudication is grounded on."""
    return (
        AttributionBasis(
            code="BASIS-STAT-QUOTA",
            title="法定额度与自然年独立核算",
            detail=(
                "跨境电子商务零售进口商品按个人自用进境物品监管，单次交易限值 5,000 元、"
                "个人年度交易限值 26,000 元；年度额度按自然年（北京时间 1 月 1 日至 12 月 31 日）"
                "独立核算，各年度额度互不结转、互不抬升。"
            ),
            reference="财关税〔2018〕49号《关于完善跨境电子商务零售进口税收政策的通知》",
        ),
        AttributionBasis(
            code="BASIS-ORDER-LOCK",
            title="额度占用在下单校验时点锁定归属",
            detail=(
                "额度扣减发生在下单合单与额度校验通过的同一原子事务内，消费者在下单时看到并"
                "使用的是下单自然年额度；清关是后续通关履约事件，其时刻只决定清关台账的归集"
                "年度，不回溯移动已锁定的额度占用。"
            ),
            reference="本系统 M8 跨年归属裁定口径（ORDER_YEAR_LOCK_WITH_POST_CLOSE_ADJUSTMENT）",
        ),
        AttributionBasis(
            code="BASIS-REFUND-ORIGIN-YEAR",
            title="退额按原扣减年度原路返还且重试幂等",
            detail=(
                "退单返额必须冲销原 reservation/order 所在年度的账本，配合唯一幂等键，"
                "保证 2027 年处理的 2026 年退单只减少 2026 年已用额度，绝不增加 2027 年可用额度，"
                "且网络重试不会重复返额。"
            ),
            reference="M8 quota_refund_records.idempotency_key UNIQUE + 原子条件扣减",
        ),
        AttributionBasis(
            code="BASIS-YEAR-CLOSE-ADJUSTMENT",
            title="关账冻结基线，旧年变动以调整留痕",
            detail=(
                "年度关账后 closed_used_cny 冻结为关账基线，新的下单扣减被拒绝；关账后到达的"
                "退单仍允许入账，但只写入 post_close_adjustment 调整额与不可变退款回执，"
                "关账数与调整后数同时可查，避免已关账旧年被静默改写。"
            ),
            reference="buyer_year_quota_ledger.closed / closed_used_cents / post_close_adjustment_cents",
        ),
        AttributionBasis(
            code="BASIS-CONCURRENCY",
            title="并发安全与不超支不变量",
            detail=(
                "SQLite WAL 下以单条条件 UPDATE（used_cents + ? <= annual_limit_cents 且 "
                "closed=0）完成原子扣减，配合订单/退款幂等唯一键，多线程并发合单与退额重试"
                "均不可能突破年度 26,000 元或单笔 5,000 元限额。"
            ),
            reference="core.customs_store.CustomsStore (WAL, busy_timeout) + M8 条件更新",
        ),
    )


def adjudicate_cross_year_attribution(
    order_placed_at: Any = None,
    clearance_at: Any = None,
    refunded_at: Any = None,
    policy_id: str = DEFAULT_ATTRIBUTION_POLICY,
    *,
    buyer_id: str = "",
    order_id: str = "",
) -> CrossYearAttributionRuling:
    """Adjudicate the cross-year attribution caliber for one order lifecycle.

    The function is pure and deterministic: identical inputs and ``policy_id`` produce
    an identical ruling (including ``ruling_id``/``ruling_digest``).  It never mutates
    state; the service layer persists the returned ruling and applies its caliber.
    """
    if policy_id not in _POLICY_CHOICES:
        raise ValueError(
            f"Unknown cross-year attribution policy {policy_id!r}; expected one of {_POLICY_CHOICES}"
        )

    order_dt = parse_business_datetime(order_placed_at) if order_placed_at else now_china()
    clearance_dt = parse_business_datetime(clearance_at) if clearance_at else None
    refund_dt = parse_business_datetime(refunded_at) if refunded_at else None

    order_year = order_dt.year
    clearance_year = clearance_dt.year if clearance_dt else None
    refund_event_year = refund_dt.year if refund_dt else None

    is_cross_clearance = clearance_year is not None and clearance_year != order_year
    is_cross_refund = refund_event_year is not None and refund_event_year != order_year

    reasons: list[AttributionReason] = []

    if policy_id == POLICY_ORDER_YEAR_LOCK_ADJUSTMENT:
        debit_year = order_year
        refund_year = order_year
        clearance_event_year = clearance_year

        reasons.append(
            AttributionReason(
                code="RULE-DEBIT-TO-ORDER-YEAR",
                statement=(
                    f"额度扣减归属下单自然年 {order_year}（下单时刻 {order_dt.isoformat()}，"
                    "北京时间）；合单 5,000 元单笔校验与 26,000 元年度校验在下单事务内完成并锁定。"
                ),
            )
        )
        if is_cross_clearance:
            reasons.append(
                AttributionReason(
                    code="RULE-CROSS-YEAR-CLEARANCE-EVENT-ONLY",
                    statement=(
                        f"清关时刻 {clearance_dt.isoformat()} 落入 {clearance_year} 年，构成跨年清关事件；"
                        f"清关台账按 {clearance_year} 年归集，但额度占用仍留在 {order_year} 年，"
                        "不把年末大单挤进次年额度，避免客诉。"
                    ),
                )
            )
        else:
            reasons.append(
                AttributionReason(
                    code="RULE-CLEARANCE-EVENT-REGISTERED",
                    statement="清关与下单处于同一自然年，清关仅推进履约状态并登记 clearance_year。",
                )
            )
        reasons.append(
            AttributionReason(
                code="RULE-REFUND-TO-ORIGIN-YEAR",
                statement=(
                    f"退额一律返还原扣减年度 {refund_year}；"
                    + (
                        f"本次退单发生在 {refund_event_year} 年，属跨年退单，"
                        "返额不会抬升退单处理当年的额度。"
                        if is_cross_refund
                        else "退单与下单同年度，直接冲减当年已用额度。"
                    )
                    + " 退款以幂等键去重，重试只返回原回执。"
                ),
            )
        )
        reasons.append(
            AttributionReason(
                code="RULE-CLOSED-YEAR-ADJUSTMENT",
                statement=(
                    "年度关账后冻结 closed_used 关账基线；关账后的退单作为"
                    " POST_CLOSE_REFUND_ADJUSTMENT 调整额留痕，旧年变动可审计但不静默改写关账数。"
                ),
            )
        )
        reasons.append(
            AttributionReason(
                code="REJECT-ALTERNATIVE-CLEARANCE-YEAR",
                statement=(
                    "否决备选口径‘按清关时刻归属当年’：它虽便于账期清零，却会把 "
                    f"{order_year}-12-31 下单、{clearance_year or (order_year + 1)}-01-01 清关的"
                    "年末大单计入次年 26,000 元额度，可能在次年额度已满时拒单并引发客诉；"
                    "且跨年退单需额外在两个年度间调拨，幂等与对账复杂度更高。"
                ),
            )
        )
        conclusion = (
            f"裁定采用 {POLICY_NAMES_ZH[policy_id]}：本单额度计入 {debit_year} 自然年；"
            + (
                f"清关发生于 {clearance_year} 年（仅登记事件）；"
                if is_cross_clearance
                else "清关与下单同年；"
            )
            + f"任何退额均冲减 {refund_year} 年原账本并幂等交付回执；关账后退款走调整台账。"
        )
    else:
        # Alternative caliber: attribution follows the clearance instant.  When the
        # clearance has not happened yet the debit is provisionally booked to the
        # order year and must be settled to the clearance year at clearance time.
        debit_year = clearance_year if clearance_year is not None else order_year
        refund_year = clearance_year if clearance_year is not None else order_year
        clearance_event_year = clearance_year

        reasons.append(
            AttributionReason(
                code="RULE-DEBIT-TO-CLEARANCE-YEAR",
                statement=(
                    f"按清关时刻归属：额度扣减归属清关自然年 {debit_year}"
                    + (
                        f"（清关时刻 {clearance_dt.isoformat()}）。"
                        if clearance_dt
                        else "（清关时刻未知，先预占下单年，清关时结转）。"
                    )
                ),
            )
        )
        if is_cross_clearance:
            reasons.append(
                AttributionReason(
                    code="RULE-YEAR-END-ORDER-SHIFT-RISK",
                    statement=(
                        f"跨年清关使 {order_year} 年末下单被计入 {clearance_year} 年额度，"
                        "若次年额度不足将拒单，存在年末大单客诉风险；本口径仅作为可配置备选保留。"
                    ),
                )
            )
        reasons.append(
            AttributionReason(
                code="RULE-REFUND-TO-CLEARANCE-YEAR",
                statement=f"退额冲减原清关扣减年度 {refund_year}，退款幂等。",
            )
        )
        conclusion = (
            f"裁定采用备选口径 {POLICY_NAMES_ZH[policy_id]}：额度按清关时刻归属 {debit_year} 年；"
            "该口径利于账期清零，但跨年清关的年末大单存在被挤入次年的客诉风险。"
        )

    basis = statutory_basis_catalog()

    # Stable identity-derived ruling id (independent of the content digest so the
    # digest can safely cover the full serialized ruling including ruling_id).
    ruling_id = "RUL-" + canonical_sha256(
        {
            "policy_id": policy_id,
            "order_placed_at": order_dt.isoformat(),
            "clearance_at": clearance_dt.isoformat() if clearance_dt else None,
            "refunded_at": refund_dt.isoformat() if refund_dt else None,
        }
    )[:12].upper()

    ruling = CrossYearAttributionRuling(
        ruling_id=ruling_id,
        policy_id=policy_id,
        policy_name_zh=POLICY_NAMES_ZH[policy_id],
        order_placed_at=order_dt.isoformat(),
        clearance_at=clearance_dt.isoformat() if clearance_dt else None,
        refunded_at=refund_dt.isoformat() if refund_dt else None,
        order_year=order_year,
        clearance_year=clearance_year,
        refund_event_year=refund_event_year,
        debit_attribution_year=debit_year,
        refund_attribution_year=refund_year,
        clearance_event_year=clearance_event_year,
        is_cross_year_clearance=is_cross_clearance,
        is_cross_year_refund=is_cross_refund,
        ruling_conclusion=conclusion,
        rationale=tuple(reasons),
        basis=basis,
        ruling_digest="PENDING",
    )
    # Digest covers the complete serialized ruling (minus the digest field itself),
    # so verify_ruling_digest round-trips through SQLite JSON persistence.
    core = ruling.to_dict()
    core.pop("ruling_digest")
    ruling_digest = canonical_sha256(core)
    return replace(ruling, ruling_digest=ruling_digest)


def verify_ruling_digest(ruling: CrossYearAttributionRuling) -> bool:
    """Recompute and verify a ruling's deterministic digest."""
    data = ruling.to_dict()
    stored = data.pop("ruling_digest")
    return canonical_sha256(data) == stored
