"""M8 cross-year quota attribution, merged-order entry, clearance events and idempotent refunds.

Public entry points:

* :class:`CrossYearQuotaService` — year-partitioned SQLite WAL quota ledger.
* :func:`adjudicate_cross_year_attribution` — pure deterministic ruling with basis.
* :func:`prepare_merged_basket` / :func:`sort_basket_items` — multi-item 5,000 CNY basket.
* Receipt contracts — :class:`MergedOrderQuotaReceipt`, :class:`QuotaRefundReceipt`,
  :class:`ClearanceEventReceipt`, :class:`YearCloseReceipt`, :class:`YearQuotaSnapshot`,
  :class:`CrossYearAttributionRuling`.
"""

from crossborder_duty_recall.cross_year_quota.attribution import (
    CHINA_STANDARD_TIME,
    adjudicate_cross_year_attribution,
    business_year,
    now_china,
    parse_business_datetime,
    statutory_basis_catalog,
    verify_ruling_digest,
)
from crossborder_duty_recall.cross_year_quota.basket import (
    SORT_SKU_ID,
    SORT_VALUE_DESC,
    prepare_merged_basket,
    sort_basket_items,
)
from crossborder_duty_recall.cross_year_quota.contracts import (
    DEFAULT_ATTRIBUTION_POLICY,
    POLICY_CLEARANCE_YEAR_SETTLE,
    POLICY_ORDER_YEAR_LOCK_ADJUSTMENT,
    RECEIPT_TYPE_CLEARANCE,
    RECEIPT_TYPE_DEBIT,
    RECEIPT_TYPE_REFUND,
    RECEIPT_TYPE_YEAR_CLOSE,
    AttributionBasis,
    AttributionReason,
    BasketLineReport,
    ClearanceEventReceipt,
    CrossYearAttributionRuling,
    MergedBasket,
    MergedOrderQuotaReceipt,
    QuotaRefundReceipt,
    YearCloseReceipt,
    YearQuotaSnapshot,
)
from crossborder_duty_recall.cross_year_quota.service import (
    CrossYearQuotaService,
    compute_receipt_digest,
    verify_receipt_dict,
)

__all__ = [
    # policy / ruling
    "CHINA_STANDARD_TIME",
    "DEFAULT_ATTRIBUTION_POLICY",
    "POLICY_CLEARANCE_YEAR_SETTLE",
    "POLICY_ORDER_YEAR_LOCK_ADJUSTMENT",
    "AttributionBasis",
    "AttributionReason",
    "CrossYearAttributionRuling",
    "adjudicate_cross_year_attribution",
    "business_year",
    "now_china",
    "parse_business_datetime",
    "statutory_basis_catalog",
    "verify_ruling_digest",
    # basket / merged order entry
    "SORT_SKU_ID",
    "SORT_VALUE_DESC",
    "BasketLineReport",
    "MergedBasket",
    "prepare_merged_basket",
    "sort_basket_items",
    # receipts / snapshots
    "RECEIPT_TYPE_CLEARANCE",
    "RECEIPT_TYPE_DEBIT",
    "RECEIPT_TYPE_REFUND",
    "RECEIPT_TYPE_YEAR_CLOSE",
    "ClearanceEventReceipt",
    "MergedOrderQuotaReceipt",
    "QuotaRefundReceipt",
    "YearCloseReceipt",
    "YearQuotaSnapshot",
    # service / integrity
    "CrossYearQuotaService",
    "compute_receipt_digest",
    "verify_receipt_dict",
]
