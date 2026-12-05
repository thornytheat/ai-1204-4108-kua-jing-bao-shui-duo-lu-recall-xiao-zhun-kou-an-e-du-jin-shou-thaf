# 契约与系统规格说明书（SPEC）

## 1. 系统拓扑与状态传播

本服务面向跨境保税零售（1210/9610 模式），按有向无环图（DAG）组织 7 个物理独立子包，所有有状态组件共享同一 SQLite WAL 存储（`CustomsStore`）：

1. **税则修订发布（M4 `tariff_contraband_gate`）**：写入 `tariff_revisions` 与 `tariff_rules`，计算确定性 SHA-256 `revision_hash` 并原子切换 `is_active = 1`。
2. **清关缓存联动失效（M5 `customs_clearance_check`）**：核验前读取 M4 当前 `revision_hash` 与 M3 买家 `quota_epoch`，自动清除所有非当前哈希的 `clearance_cache` 记录，避免陈旧放行。
3. **额度账本演进（M3 `port_quota_enforcer`）**：`buyer_quota_ledger` 维护 5,000 元单笔限额与 26,000 元年度限额；每次额度预占/扣减写入 `quota_reservations` 并递增 `quota_epoch`。
3b. **跨年额度裁定（M8 `cross_year_quota`，详见 [CROSS_YEAR_ATTRIBUTION.md](CROSS_YEAR_ATTRIBUTION.md)）**：`buyer_year_quota_ledger` 按 `(buyer_id, annual_year)` 为每个自然年独立建账；默认裁定 `ORDER_YEAR_LOCK_WITH_POST_CLOSE_ADJUSTMENT` 将合单扣减与退额绑定下单年（北京时间），清关仅写 `quota_clearance_events`；退款写 `quota_refund_records`（幂等键唯一）并冲减原归属年；`quota_year_close_receipts` 关账冻结基线，关账后退单计入 `post_close_adjustment`；所有回执带 SHA-256 摘要。
4. **含税重排与评测（M6 `duty_adjusted_merger`）**：读取 M1 HS 意图、M2 RRF 校准分、M5 清关与税费结论以及 M3 剩余年度额度，输出按到手税负修正效用排序的可购清单与拦截清单。
5. **决策审计落盘（M7 `border_decision_log`）**：将生效 `tariff_revision_hash`、`buyer_quota_epoch`、缓存逐出计数及每条拦截原因写入 `border_decision_logs`、`decision_rejection_receipts` 及可选原子 JSON 清单，并维护防篡改链式摘要。

## 2. SQLite WAL 数据表结构

| 表名 | 主键 / 索引 | 核心字段 | 负责模块 |
| --- | --- | --- | --- |
| `tariff_revisions` | `revision_seq` (PK), `revision_id` (UNIQUE) | `revision_hash`, `published_by`, `is_active`, `created_at` | M4 |
| `tariff_rules` | `id` (PK), `idx_tariff_rules_rev_hs` | `revision_id`, `rule_id`, `port_code`, `hs_code`, `origin_country`, `sku_id`, `rule_type`, `severity`, `vat_rate`, `consumption_tax_rate`, `effective_from`, `effective_to` | M4 |
| `buyer_quota_ledger` | `buyer_id` (PK) | `annual_year`, `annual_limit_cny`, `annual_used_cny`, `single_order_limit_cny`, `quota_epoch`, `updated_at` | M3 |
| `quota_reservations` | `reservation_id` (PK), `idempotency_key` (UNIQUE) | `buyer_id`, `order_value_cny`, `duty_total_cny`, `tariff_revision_hash`, `allocation_json` | M3 |
| `clearance_cache` | `cache_key` (PK), `idx_clearance_cache_rev` | `port_code`, `sku_id`, `hs_code`, `tariff_revision_hash`, `buyer_quota_epoch`, `verdict_json` | M5 |
| `border_decision_logs` | `decision_id` (PK) | `buyer_id`, `port_code`, `tariff_revision_id`, `tariff_revision_hash`, `buyer_quota_epoch`, `eligible_count`, `blocked_count`, `ood_rejected`, `chain_digest`, `payload_json` | M7 |
| `decision_rejection_receipts` | `id` (PK), `idx_rejection_receipts_decision` | `decision_id`, `sku_id`, `stage`, `reason_code`, `detail`, `tariff_revision_hash` | M7 |
| `buyer_year_quota_ledger` | `(buyer_id, annual_year)` (PK) | `annual_limit_cny/cents`, `used_cny/cents`, `debited_cny/cents`, `refunded_cny/cents`, `post_close_adjustment_cny/cents`, `closed`, `closed_at`, `closed_used_cny/cents`, `quota_epoch`, `updated_at` | M8 |
| `cross_year_orders` | `order_id` (PK), `idempotency_key` (UNIQUE), `idx_cross_year_orders_buyer_year` | `order_no`, `buyer_id`, `order_placed_at`, `order_year`, `attribution_policy_id`, `attribution_ruling_json`, `basket_value_cny/cents`, `single_order_limit_cny`, `duty_total_cny/cents`, `items_json`, `allocations_json`, `receipt_json`, `clearance_status/at/year`, `refund_status`, `refunded_cny/cents` | M8 |
| `quota_clearance_events` | `event_id` (PK), `order_id` (UNIQUE) | `buyer_id`, `clearance_at`, `clearance_year`, `declaration_no`, `port_code`, `is_cross_year`, `ruling_json`, `receipt_json` | M8 |
| `quota_refund_records` | `refund_id` (PK), `idempotency_key` (UNIQUE), `idx_quota_refunds_buyer_year` | `order_id`, `buyer_id`, `attribution_year`, `refund_amount_cny/cents`, `reason_code`, `reason_detail`, `refunded_at`, `post_close_adjustment`, `receipt_json` | M8 |
| `quota_year_close_receipts` | `receipt_no` (PK), `UNIQUE(buyer_id, annual_year)` | `buyer_id`, `annual_year`, `receipt_json`, `created_at` | M8 |
| `cross_year_attribution_rulings` | `ruling_id` (PK), `idx_attribution_rulings_order` | `policy_id`, `buyer_id`, `order_id`, `order_placed_at`, `clearance_at`, `refunded_at`, `order_year`, `clearance_year`, `debit/refund_attribution_year`, `is_cross_year_clearance/refund`, `ruling_json`, `basis_json` | M8 |
| `quota_idempotency_claims` | `idempotency_key` (PK) | `scope` (`MERGED_ORDER`/`CLEARANCE`/`REFUND`/`YEAR_CLOSE`), `buyer_id`, `created_at` | M8 |

## 3. HTTP API 契约

服务由 Python 3.11 标准库 `http.server.ThreadingHTTPServer` 承载，默认容器端口 `8000`（Compose 映射 `${PORT:-18208}:8000`）：

| 方法 | 路径 | 输入 | 输出 | 错误码 |
| --- | --- | --- | --- | --- |
| `GET` | `/healthz` | 无 | `status`, `journal_mode`, 当前 `active_tariff_revision_id/hash` | 200 |
| `GET` | `/routes` | 无 | 全部注册路由目录 | 200 |
| `POST` | `/api/recall` | `buyer_id`, `query_text`, `target_port`, `evaluation_date`, `channel_feeds`, 可选 `ground_truth_relevant_skus` | `decision_id`, `chain_digest`, `intent`, `calibration`, `clearance_stats`, `result`, `rejection_receipts` | 200 / 400 / 422 |
| `POST` | `/api/tariff/publish` | `revision_id`, `published_by`, `notes`, `rules[]` | `publish_receipt`, `cache_invalidation` | 200 / 422（含生效窗重叠 `TariffWindowOverlapError`） |
| `POST` | `/api/quota/check` | `buyer_id`, 可选 `seed_annual_used_cny`, `items[]`, `shared_duty_total_cny` | `quota_snapshot`, `item_evaluations`, `duty_allocations` | 200 / 400 / 422 |
| `POST` | `/api/quota/attribution` | `order_placed_at`, 可选 `clearance_at`, `refunded_at`, `policy_id` | `attribution_ruling`（口径、年度归属、理由码、依据、摘要） | 200 / 422 |
| `POST` | `/api/quota/merged-order` | `buyer_id`, `idempotency_key`, `items[]`, 可选 `order_placed_at`, `sort_by`, `tariff_revision_hash` | `quota_receipt`（裁定＋合单＋年度快照＋摘要） | 200 / 400 / 422（`MergedOrderLimitExceededError`/`CustomsQuotaExceededError`/`YearQuotaLedgerClosedError`） |
| `POST` | `/api/quota/clearance` | `order_id`（order_id/order_no/幂等键均可）, 可选 `clearance_at`, `declaration_no`, `port_code` | `clearance_receipt`（`is_cross_year`, `quota_attribution_year`, `quota_unchanged`） | 200 / 400 / 422 |
| `POST` | `/api/quota/refund` | `buyer_id`, `order_id`, `idempotency_key`, 可选 `refund_amount_cny`（缺省全额可退）, `reason_code`, `refunded_at` | `refund_receipt`（原归属年、`post_close_adjustment`、重试 `idempotent_replay`） | 200 / 400 / 422（`QuotaRefundError`） |
| `POST` | `/api/quota/year-close` | `buyer_id`, 可选 `annual_year`, `closed_at` | `year_close_receipt`（重复关账 `already_closed=true`） | 200 / 400 / 422 |
| `GET` | `/api/quota/year` | 查询参数 `buyer_id`（必填）, `year` | `year_snapshot`（含关账基线/调整额）, `orders[]` | 200 / 400 |
| `GET` | `/api/quota/refunds` | 查询参数 `buyer_id`, `order_id` | `count`, `refunds[]` | 200 |
| `GET` | `/api/decisions` | 查询参数 `buyer_id`, `port_code`, `tariff_revision_hash`, `limit` | `count`, `integrity`, `decisions[]` | 200 |

## 4. 计税与规则优先级规范

- **跨境保税综合税率（限额内关税 0%，增值税与消费税按法定 70% 计征）**：
  - `composite_tax_rate = ((vat_rate + consumption_tax_rate) / (1 - consumption_tax_rate)) * 0.70`
  - 全程采用 `decimal.Decimal` 与 `ROUND_HALF_UP` 保留两位小数；多 SKU 合并分摊使用最大余数法保证分币总和严格守恒。
- **规则冲突仲裁序**：
  - `HARD_EMBARGO (400)` > `QUARANTINE_HOLD (300)` > `POSITIVE_LIST_REQUIRED (200)` > `DUTY_OVERRIDE (100)`；同级按 `SKU(40) + 精确口岸(20) + 精确产区(10) + HS 前缀长度` 排序，最终按 `rule_id` 字典序稳定决胜。
- **配置项**：见 `configs/bonded_ports.json`（涵盖宁波北仑、杭州下沙、郑州新郑、深圳前海湾四个保税口岸及其冷链/保税仓/模式能力）。

## 5. 跨年归属口径与额度回执规范（M8）

- **自然年界定**：所有业务时间戳按北京时间 `Asia/Shanghai (UTC+8)` 解析取年；naive 时间视为北京时间，带偏移/`Z` 的时间先换算到 +08:00。
- **裁定口径**：默认 `ORDER_YEAR_LOCK_WITH_POST_CLOSE_ADJUSTMENT`——合单扣减与退款返还均绑定**下单自然年** `order_year`；清关时刻仅写入 `clearance_year` 事件，不迁移额度；系统同时输出被否决的 `CLEARANCE_YEAR_AT_CUSTOMS` 备选口径与理由。裁定为纯函数、确定性摘要，依据清单见 `docs/CROSS_YEAR_ATTRIBUTION.md`。
- **年度独立核算**：`buyer_year_quota_ledger` 以 `(buyer_id, annual_year)` 为主键，各年限额/已用/epoch 完全独立；并发扣减使用整数分条件更新原子守卫 `used_cents + ? <= annual_limit_cents AND closed = 0`，并发绝不超支。
- **合单 5,000 元**：限额针对合单内全部行的完税价值合计（含数量与运费，Decimal 分位），边界含等号；超限抛 `MergedOrderLimitExceededError` 且不落任何账本变更。行税费仍走最大余数法分摊，分币守恒。
- **退额幂等**：退款以 `idempotency_key` 经 `quota_idempotency_claims` 原子认领，`quota_refund_records.idempotency_key` 唯一；重复/并发重试返回同一 `refund_id` 与原回执（`idempotent_replay=true`），效果恰好一次。退款金额不得超过订单剩余可退额度，年度账本扣减不得为负。
- **关账**：`close_year` 冻结 `closed_used_cny/cents`；关账后该年拒绝新扣减（`YearQuotaLedgerClosedError`），关账后退款仍入账并累加 `post_close_adjustment_cents`，回执标记 `post_close_adjustment=true`。
- **额度回执**：`MergedOrderQuotaReceipt` / `ClearanceEventReceipt` / `QuotaRefundReceipt` / `YearCloseReceipt` 均为不可变 dataclass，含 `receipt_no` 与 `receipt_digest`（对去掉摘要字段的完整序列化做 SHA-256）；配置 `receipt_dir` 时原子导出 `<receipt_no>.json`；`CrossYearQuotaService.verify_all_receipt_digests()` 可全量验真。
- **CLI 演示**：`PYTHONPATH=src python3 -m crossborder_duty_recall.cli crossyear [--file sample_data/cross_year_quota_scenario.json]`，输出九步时间线、20+12 线程并发探针与回执摘要校验报告。
