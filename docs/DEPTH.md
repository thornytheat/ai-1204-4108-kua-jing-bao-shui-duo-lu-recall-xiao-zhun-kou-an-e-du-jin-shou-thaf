# 深度工程与模块登记（crossborder_duty_recall）

- 项目名称：`crossborder_duty_recall`（跨境保税电商多路召回校准、口岸额度禁售过滤与税则清关拦截服务）
- 领域：AI/ML - 搜索与推荐
- 运行形态：纯后端（CLI + Python 3.11 标准库 `ThreadingHTTPServer` HTTP API，零第三方依赖）
- 核心业务对象：海淘多路商品候选与口岸清关禁限清单
- 核心交付结果：满足口岸额度与禁售清单约束的跨境可购召回列表及可验证决策审计回执

## 功能模块

| 模块编号 | 子系统职责 | 跨模块依赖边界 | 核心源码位置 | 独立测试位置 |
| --- | --- | --- | --- | --- |
| M1 | 跨境 HS 税则品类意图映射、温度校准与 OOD 未知商品拒识 | 无同级模块依赖 | `src/crossborder_duty_recall/hs_intent_mapper/contracts.py` `src/crossborder_duty_recall/hs_intent_mapper/tariff_intent_classifier.py` `src/crossborder_duty_recall/hs_intent_mapper/service.py` | `tests/test_hs_intent_mapper.py` |
| M2 | 检索/语义/保税热销多路召回分数尺度校准与加权 RRF 秩融合 | 无同级模块依赖 | `src/crossborder_duty_recall/bonded_recall_calibrator/contracts.py` `src/crossborder_duty_recall/bonded_recall_calibrator/rrf_score_calibrator.py` `src/crossborder_duty_recall/bonded_recall_calibrator/service.py` | `tests/test_bonded_recall_calibrator.py` |
| M3 | SQLite WAL 买家年度/单笔清关额度账本与 Decimal 最大余数税费分摊 | 仅依赖 `core` | `src/crossborder_duty_recall/port_quota_enforcer/contracts.py` `src/crossborder_duty_recall/port_quota_enforcer/decimal_quota_allocator.py` `src/crossborder_duty_recall/port_quota_enforcer/service.py` | `tests/test_port_quota_enforcer.py` |
| M4 | SQLite WAL 版本化税则正面清单/禁售规则发布、生效期重叠校验与多规则冲突仲裁 | 仅依赖 `core` | `src/crossborder_duty_recall/tariff_contraband_gate/contracts.py` `src/crossborder_duty_recall/tariff_contraband_gate/embargo_rule_engine.py` `src/crossborder_duty_recall/tariff_contraband_gate/service.py` | `tests/test_tariff_contraband_gate.py` |
| M5 | 保税口岸清关资格核验与税则修订哈希绑定缓存自动失效 | 经公开门面依赖 M3、M4 | `src/crossborder_duty_recall/customs_clearance_check/contracts.py` `src/crossborder_duty_recall/customs_clearance_check/clearance_cache_verifier.py` `src/crossborder_duty_recall/customs_clearance_check/service.py` | `tests/test_customs_clearance_check.py` |
| M6 | 含税到手价效用重排与空可购/零相关安全 IR 指标评测 | 经公开门面依赖 M1、M2、M3、M5 | `src/crossborder_duty_recall/duty_adjusted_merger/contracts.py` `src/crossborder_duty_recall/duty_adjusted_merger/landed_cost_reranker.py` `src/crossborder_duty_recall/duty_adjusted_merger/service.py` | `tests/test_duty_adjusted_merger.py` |
| M7 | SQLite WAL 跨模块防篡改链式决策日志、拦截回执与修订影响对比 | 经公开契约依赖 M1、M3、M5、M6 | `src/crossborder_duty_recall/border_decision_log/contracts.py` `src/crossborder_duty_recall/border_decision_log/audit_receipt_ledger.py` `src/crossborder_duty_recall/border_decision_log/service.py` | `tests/test_border_decision_log.py` |
| M8 | 跨年额度归属裁定（下单年锁定＋清关事件＋关账后调整）、自然年独立账本、多件合单 5,000 元闸、清关事件、幂等退额返额与带摘要额度回执、并发不超支 | 仅依赖 `core` 与 M3 无状态 Decimal 计税/分摊器；M3 经委托门面反向暴露 | `src/crossborder_duty_recall/cross_year_quota/contracts.py` `src/crossborder_duty_recall/cross_year_quota/attribution.py` `src/crossborder_duty_recall/cross_year_quota/basket.py` `src/crossborder_duty_recall/cross_year_quota/service.py` `src/crossborder_duty_recall/cross_year_quota/scenario.py` | `tests/test_cross_year_quota.py` |

## 深度陷阱登记（TRAP）

| 陷阱编号 | 业务风险场景 | 防御实现要点 | 代码处理位置 | 回归测试锚点 |
| --- | --- | --- | --- | --- |
| TRAP-19 | 同一商品同时命中正面清单准入、产区禁售或口岸抽检暂扣规则导致判定漂移 | 按 `(severity_rank, specificity_rank, rule_id)` 严格确定性仲裁并记录全部被遮蔽规则轨迹 | `src/crossborder_duty_recall/tariff_contraband_gate/embargo_rule_engine.py:135` | `tests/test_tariff_contraband_gate.py::TestTariffContrabandGate::test_arbitrates_hard_embargo_over_positive_list_trap19` |
| TRAP-24 | 多商品合并清关或税费分摊使用浮点四舍五入引发分币漂移与对账不平 | 全程采用 `Decimal` 精确计税并实现 Hamilton 最大余数法按分守恒分配 | `src/crossborder_duty_recall/port_quota_enforcer/decimal_quota_allocator.py:73` | `tests/test_port_quota_enforcer.py::TestPortQuotaEnforcer::test_largest_remainder_exact_cent_conservation_trap24` |
| TRAP-25 | 同口岸同 HS 编码同作用范围的多条税则生效期区间交叉重叠引发歧义 | 发布前按作用域分组并校验闭区间不重叠，命中交叉立即拒绝发布且不污染当前生效版本 | `src/crossborder_duty_recall/tariff_contraband_gate/embargo_rule_engine.py:36` | `tests/test_tariff_contraband_gate.py::TestTariffContrabandGate::test_rejects_overlapping_effective_windows_trap25` |
| TRAP-43 | 全部候选被禁售或额度拦截导致可购集为空，或评测真值集为空时触发除零/NaN | 对 NDCG@K、Precision@K、Recall@K、MRR 与放行率实施分母守卫并返回显式状态码与有限零值 | `src/crossborder_duty_recall/duty_adjusted_merger/landed_cost_reranker.py:75` | `tests/test_duty_adjusted_merger.py::TestDutyAdjustedMerger::test_zero_eligible_recall_returns_safe_finite_metrics_trap43` |
| TRAP-44 | 未知跨界/违禁查询在分类器强行输出 Top-1 HS 税号导致错配清关 | 结合温度缩放概率下限、归一化香农熵上限、Top-2 边际与词法信号门限显式拒识 OOD 查询 | `src/crossborder_duty_recall/hs_intent_mapper/tariff_intent_classifier.py:182` | `tests/test_hs_intent_mapper.py::TestHsIntentMapper::test_rejects_ood_unknown_commodity_trap44` |
| TRAP-50 | 保税热销 30 天销量（万级）与向量余弦（0-1）直接相加导致高量纲通道淹没语义通道 | 每路先做非有限值清洗与 Z-Sigmoid+MinMax 尺度校准，再与加权 RRF 秩分融合 | `src/crossborder_duty_recall/bonded_recall_calibrator/rrf_score_calibrator.py:81` | `tests/test_bonded_recall_calibrator.py::TestBondedRecallCalibrator::test_prevents_high_magnitude_channel_drowning_semantic_trap50` |
| TRAP-54 | 新税则或临时检疫禁令发布后仍命中旧版本清关缓存导致已禁售商品被错误放行 | 缓存键强绑定 `tariff_revision_hash` 与 `buyer_quota_epoch`，版本切换自动逐出旧缓存并拒绝陈旧命中 | `src/crossborder_duty_recall/customs_clearance_check/clearance_cache_verifier.py:49` | `tests/test_customs_clearance_check.py::TestCustomsClearanceCheck::test_invalidates_stale_cache_on_tariff_revision_publish_trap54` |
| TRAP-57 | 年末下单、元旦清关或次年退单时归属口径漂移：按清关年扣减会把年末大单挤进次年引发客诉；退额记到处理当年会让去年退单误抬新年 26,000 额度；绑定下单年又使关账旧年持续变动 | 系统裁定 `ORDER_YEAR_LOCK_WITH_POST_CLOSE_ADJUSTMENT`：扣减/退还锁定下单自然年（北京时间），清关仅登记 `clearance_year` 事件；关账冻结 `closed_used`，关账后退单只入 `post_close_adjustment` 并出不可变回执；裁定纯函数产出理由码与 5 条依据及确定性摘要，备选清关年口径可配置 | `src/crossborder_duty_recall/cross_year_quota/attribution.py:120` `src/crossborder_duty_recall/cross_year_quota/service.py:300` | `tests/test_cross_year_quota.py::TestCrossYearAttributionRuling` `tests/test_cross_year_quota.py::TestCrossYearLifecycleAndIdempotentRefund::test_year_end_order_cleared_new_year_keeps_quota_in_order_year` `tests/test_cross_year_quota.py::TestYearCloseAndPostCloseAdjustment` |
| TRAP-58 | 多线程并发合单导致年度额度丢失更新超支，或退额网络重试/并发同键造成重复返额 | 金额以整数分权威存储，扣减/退还使用单条条件 UPDATE 原子守卫（`used_cents + ? <= annual_limit_cents`、`used_cents - ? >= 0`）；每个状态变更事务先插入 `quota_idempotency_claims` 唯一声明，竞态失败者回滚并回放原摘要回执；订单级与账本级双重退款守卫 | `src/crossborder_duty_recall/cross_year_quota/service.py:150` `src/crossborder_duty_recall/core/customs_store.py`（M8 DDL） | `tests/test_cross_year_quota.py::TestConcurrencyNoOverspend::test_concurrent_burst_and_same_key_refund_race`（20 线程恰 10 笔成功、12 线程同键退款仅 1 笔生效） |
| TRAP-59 | 多件合单按单件校验或浮点求和使 5,000 元单笔限额被分币/运费/数量绕过 | 合单金额按全部行 `declared_price*quantity+shipping` 经 Decimal 分位求和后统一与 5,000.00 闭区间比较，超限抛 `MergedOrderLimitExceededError` 且事务回滚无账本痕迹；税费分摊沿用最大余数法守恒 | `src/crossborder_duty_recall/cross_year_quota/basket.py:62` | `tests/test_cross_year_quota.py::TestMergedBasketFiveThousandGate::test_exact_5000_boundary_with_three_items_is_allowed` `...::test_5000_01_is_rejected_as_merged_order_limit` |
