# 契约与系统规格说明书（SPEC）

## 1. 系统拓扑与状态传播

本服务面向跨境保税零售（1210/9610 模式），按有向无环图（DAG）组织 7 个物理独立子包，所有有状态组件共享同一 SQLite WAL 存储（`CustomsStore`）：

1. **税则修订发布（M4 `tariff_contraband_gate`）**：写入 `tariff_revisions` 与 `tariff_rules`，计算确定性 SHA-256 `revision_hash` 并原子切换 `is_active = 1`。
2. **清关缓存联动失效（M5 `customs_clearance_check`）**：核验前读取 M4 当前 `revision_hash` 与 M3 买家 `quota_epoch`，自动清除所有非当前哈希的 `clearance_cache` 记录，避免陈旧放行。
3. **额度账本演进（M3 `port_quota_enforcer`）**：`buyer_quota_ledger` 维护 5,000 元单笔限额与 26,000 元年度限额；每次额度预占/扣减写入 `quota_reservations` 并递增 `quota_epoch`。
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

## 3. HTTP API 契约

服务由 Python 3.11 标准库 `http.server.ThreadingHTTPServer` 承载，默认容器端口 `8000`（Compose 映射 `${PORT:-18208}:8000`）：

| 方法 | 路径 | 输入 | 输出 | 错误码 |
| --- | --- | --- | --- | --- |
| `GET` | `/healthz` | 无 | `status`, `journal_mode`, 当前 `active_tariff_revision_id/hash` | 200 |
| `GET` | `/routes` | 无 | 全部注册路由目录 | 200 |
| `POST` | `/api/recall` | `buyer_id`, `query_text`, `target_port`, `evaluation_date`, `channel_feeds`, 可选 `ground_truth_relevant_skus` | `decision_id`, `chain_digest`, `intent`, `calibration`, `clearance_stats`, `result`, `rejection_receipts` | 200 / 400 / 422 |
| `POST` | `/api/tariff/publish` | `revision_id`, `published_by`, `notes`, `rules[]` | `publish_receipt`, `cache_invalidation` | 200 / 422（含生效窗重叠 `TariffWindowOverlapError`） |
| `POST` | `/api/quota/check` | `buyer_id`, 可选 `seed_annual_used_cny`, `items[]`, `shared_duty_total_cny` | `quota_snapshot`, `item_evaluations`, `duty_allocations` | 200 / 400 / 422 |
| `GET` | `/api/decisions` | 查询参数 `buyer_id`, `port_code`, `tariff_revision_hash`, `limit` | `count`, `integrity`, `decisions[]` | 200 |

## 4. 计税与规则优先级规范

- **跨境保税综合税率（限额内关税 0%，增值税与消费税按法定 70% 计征）**：
  - `composite_tax_rate = ((vat_rate + consumption_tax_rate) / (1 - consumption_tax_rate)) * 0.70`
  - 全程采用 `decimal.Decimal` 与 `ROUND_HALF_UP` 保留两位小数；多 SKU 合并分摊使用最大余数法保证分币总和严格守恒。
- **规则冲突仲裁序**：
  - `HARD_EMBARGO (400)` > `QUARANTINE_HOLD (300)` > `POSITIVE_LIST_REQUIRED (200)` > `DUTY_OVERRIDE (100)`；同级按 `SKU(40) + 精确口岸(20) + 精确产区(10) + HS 前缀长度` 排序，最终按 `rule_id` 字典序稳定决胜。
- **配置项**：见 `configs/bonded_ports.json`（涵盖宁波北仑、杭州下沙、郑州新郑、深圳前海湾四个保税口岸及其冷链/保税仓/模式能力）。
