# 跨年额度归属裁定与 M8 合单退额规格（Cross-Year Quota Attribution）

> 模块：`crossborder_duty_recall.cross_year_quota`（M8，仅依赖 `core` 与 M3 的无状态 Decimal 计税/分摊器）
> 入口：`CrossYearQuotaService`、HTTP `/api/quota/*`、CLI `crossyear`、样例 `sample_data/cross_year_quota_scenario.json`
> 回归锚点：`tests/test_cross_year_quota.py`（25 个用例，含 20 线程并发不超支与 12 线程同键退额竞态）

## 1. 业务争议与系统裁定

跨境口岸额度管理在年末年初存在两条互相冲突的归属口径：

| 口径 | 做法 | 收益 | 代价 |
| --- | --- | --- | --- |
| A. 绑定**下单年份** | 扣减与退还都计入订单下单所在自然年 | 2027 年处理的 2026 年退单只冲减 2026 账本，**不会误抬 2027 新年额度** | 已关账的旧年在退单到达时仍发生变动 |
| B. 按**清关时刻**归属 | 额度计入清关发生的自然年 | 账期可在年末干净清零 | 2026-12-31 下单、2027-01-01 清关的年末大单被挤进 2027 年 26,000 元额度，次年额度已满即拒单，**引发客诉**；跨年退单还要在两年账本间调拨 |

**系统裁定（默认口径 `ORDER_YEAR_LOCK_WITH_POST_CLOSE_ADJUSTMENT`）：下单年额度锁定 ＋ 清关事件登记 ＋ 关账后调整。**

1. **扣减归属下单自然年（北京时间 UTC+8 界定）**。合单提交时在同一原子事务内完成 5,000 元单笔校验、年度剩余额度条件扣减与回执落盘；消费者下单瞬间锁定的就是下单年份额度，年末大单不会因元旦清关被挤入次年。
2. **清关只登记为事件**。`record_clearance` 写入 `quota_clearance_events` 并产出带最终裁定的清关回执（`clearance_year` 按清关时刻归集，供清关台账/报表使用），但**不迁移任何额度**（回执显式 `quota_unchanged=true`、`quota_attribution_year=order_year`）。
3. **退额一律原路返还原扣减年度**。退款单携带 `attribution_year = 原订单 order_year`；跨年退单（退款事件发生在次年）只冲减旧年账本，新年额度分文不动。
4. **关账冻结基线、旧年变动留痕**。`close_year` 冻结 `closed_used_cents` 关账数；关账后拒绝以该年为下单年的新扣减（`YearQuotaLedgerClosedError`），但允许退单入账，金额累计到 `post_close_adjustment_cents`，快照同时给出 `closed_used_cny`（关账基线）与 `used_cny`（调整后有效占用），关账数不被静默改写。
5. **备选口径保留可配置**：`adjudicate_cross_year_attribution(..., policy_id="CLEARANCE_YEAR_AT_CUSTOMS")` 可输出按清关时刻归属的裁定与风险说明，供监管口径切换或对账演练；默认链路不启用。

裁定由纯函数 `adjudicate_cross_year_attribution` 确定性产出（相同输入 → 相同 `ruling_id`/`ruling_digest`），每条裁定携带结构化 `rationale`（含对被否决口径的理由码 `REJECT-ALTERNATIVE-CLEARANCE-YEAR`）与 5 条 `basis` 依据。

## 2. 依据（Basis）

| 依据码 | 内容 | 出处 |
| --- | --- | --- |
| `BASIS-STAT-QUOTA` | 跨境电商零售进口单次限值 5,000 元、个人年度限值 26,000 元，按自然年独立核算、互不结转抬升；自然年按北京时间界定 | 财关税〔2018〕49号《关于完善跨境电子商务零售进口税收政策的通知》 |
| `BASIS-ORDER-LOCK` | 额度占用在下单合单与额度校验通过的同一原子事务锁定归属年度；清关是后续通关履约事件 | 本系统 M8 裁定口径 |
| `BASIS-REFUND-ORIGIN-YEAR` | 退额冲销原扣减年度账本 ＋ 唯一幂等键，跨年退单不抬新年额度，重试不重复返额 | `quota_refund_records.idempotency_key UNIQUE`、`quota_idempotency_claims` |
| `BASIS-YEAR-CLOSE-ADJUSTMENT` | 关账冻结 `closed_used`；关账后退单只记 `post_close_adjustment` 与不可变回执 | `buyer_year_quota_ledger` 关账字段 |
| `BASIS-CONCURRENCY` | SQLite WAL ＋ 单条条件 UPDATE 原子守卫 ＋ 幂等声明唯一键，并发合单/退额不超支、不重复 | `core.customs_store.CustomsStore` |

调用 `POST /api/quota/attribution`（或服务方法 `adjudicate_attribution`）可随时获取完整裁定 JSON；样例报告中 `attribution_basis_count=5`。

## 3. 数据模型（新增表，均 `CREATE TABLE IF NOT EXISTS` 幂等迁移）

| 表 | 主键/唯一键 | 职责 |
| --- | --- | --- |
| `buyer_year_quota_ledger` | `PRIMARY KEY (buyer_id, annual_year)` | 每个买家每个自然年一行：`annual_limit_cents`、`used_cents`、`debited_cents`、`refunded_cents`、`post_close_adjustment_cents`（权威整数分）＋ 对应 `*_cny TEXT` 规范串、`closed/closed_at/closed_used_*`、`quota_epoch` |
| `cross_year_orders` | `order_id` PK、`idempotency_key` UNIQUE | 合单订单：下单时刻、`order_year`（裁定归属年）、策略、裁定 JSON、合单金额（分）、5,000 限额、税费、行项目/分摊/回执 JSON、清关与退款状态 |
| `quota_clearance_events` | `event_id` PK、`order_id` UNIQUE | 清关事件：清关时刻/年度、报关单号、口岸、`is_cross_year`、最终裁定与回执 |
| `quota_refund_records` | `refund_id` PK、`idempotency_key` UNIQUE | 退额记录：原归属年、退款金额（分）、原因码、是否关账后调整、回执 JSON |
| `quota_year_close_receipts` | `receipt_no` PK、`UNIQUE(buyer_id, annual_year)` | 年度关账回执 |
| `cross_year_attribution_rulings` | `ruling_id` PK | 每次裁定的不可变留痕（含 `basis_json`） |
| `quota_idempotency_claims` | `idempotency_key` PK | 状态变更事务的第一道原子声明；并发同键重试失败者回滚自身变更并重放原回执 |

旧 M3 表 `buyer_quota_ledger` / `quota_reservations` 保持不变，M3 的 `PortQuotaEnforcerService` 通过懒加载 `cross_year` 属性与 `submit_merged_order / refund_quota / record_cross_year_clearance / close_buyer_year / get_year_quota_snapshot / adjudicate_cross_year_attribution` 委托方法复用同一 SQLite 库。

## 4. 关键不变量与并发证明

- **单笔 5,000 元**：合单金额 = 全部行 `(declared_price * quantity + shipping)` 的 Decimal 求和（`ROUND_HALF_UP` 到分），边界包含等号：`5000.00` 放行，`5000.01` 抛 `MergedOrderLimitExceededError` 且不产生任何账本变动。
- **年度独立不超支**：扣减语句为
  `UPDATE buyer_year_quota_ledger SET used_cents = used_cents + ? ... WHERE buyer_id=? AND annual_year=? AND closed=0 AND used_cents + ? <= annual_limit_cents`，
  `rowcount != 1` 时按关账/超额给出明确领域异常并回滚。
- **退额不超退、不重复**：订单级守卫 `refunded_cents + ? <= basket_value_cents` 与年度账本守卫 `used_cents - ? >= 0` 同事务；退款幂等键经 `quota_idempotency_claims` 原子认领，并发同键只有一笔生效，其余线程重放同一 `refund_id` 回执。
- **回执防篡改**：每张回执含 `receipt_digest = SHA-256(canonical_json(receipt_dict 去掉 receipt_digest))`；`verify_all_receipt_digests()` 全量校验。配置 `receipt_dir`（引擎接入时为 `CBDR_MANIFEST_DIR/quota_receipts`）后，回执以兄弟临时文件 + `os.replace` 原子落盘为 `<receipt_no>.json`。
- **实测**：20 线程各下 100 元、年度上限 1,000 元 → 恰好 10 笔成功、10 笔 `CustomsQuotaExceededError`，终值 `used=1000.00`；随后 12 线程同键退 100 元 → 12 份回执同 `refund_id`，11 份 `idempotent_replay=true`，账本仅减少 100（`1000 → 900`）。

## 5. HTTP 契约（新增）

| 方法 | 路径 | 关键输入 | 输出 / 错误 |
| --- | --- | --- | --- |
| `POST` | `/api/quota/attribution` | `order_placed_at`, `clearance_at?`, `refunded_at?`, `policy_id?` | `attribution_ruling`（含 `ruling_conclusion`、`rationale`、`basis`、`ruling_digest`） |
| `POST` | `/api/quota/merged-order` | `buyer_id`, `idempotency_key`, `items[]`, `order_placed_at?`, `sort_by?`, `tariff_revision_hash?` | `quota_receipt`（含裁定、合单报告、年度快照后余量、摘要）；400 缺参 / 422 超限或额度不足 |
| `POST` | `/api/quota/clearance` | `order_id`（支持 order_id/order_no/幂等键）, `clearance_at?`, `declaration_no?`, `port_code?` | `clearance_receipt`（跨年标志、归属年不变） |
| `POST` | `/api/quota/refund` | `buyer_id`, `order_id`, `idempotency_key`, `refund_amount_cny?`（缺省全额可退）, `reason_code?`, `refunded_at?` | `refund_receipt`（原归属年、关账后调整标志、快照）；重试 `idempotent_replay=true` |
| `POST` | `/api/quota/year-close` | `buyer_id`, `annual_year?`（缺省北京当前年）, `closed_at?` | `year_close_receipt`；重复关账返回 `already_closed=true` 原回执 |
| `GET` | `/api/quota/year?buyer_id=&year=` | — | `year_snapshot` + 该年 `orders[]` |
| `GET` | `/api/quota/refunds?buyer_id=&order_id=` | — | `count` + `refunds[]` |

## 6. 演示

```bash
PYTHONPATH=src python3 -m crossborder_duty_recall.cli crossyear
# 或指定样例：
PYTHONPATH=src python3 -m crossborder_duty_recall.cli --db /tmp/cy.sqlite3 crossyear \
  --file sample_data/cross_year_quota_scenario.json
```

输出覆盖完整时间线：2026-12-30 合单 4,800、2026-12-31 23:30 三小件恰好 5,000、2027-01-01 00:20 跨年清关（额度留 2026）、2027-01-05 跨年全额退 A 单并重试幂等、2027 年独立 800 元订单、关账 2026（冻结 5,000）、关账后对 B 单退 2,000（调整后 2026 有效占用 3,000、关账基线仍 5,000）、对已关账年的新扣减被拒，以及并发探针结果。
