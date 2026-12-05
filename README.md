> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# crossborder_duty_recall

跨境保税电商多路召回校准、口岸额度禁售过滤与税则清关拦截服务（纯 Python 3.11 标准库后端，零第三方依赖）。

## 架构概览

项目采用 7 个物理独立子包构成的无环管道（详见 [docs/DEPTH.md](docs/DEPTH.md) 与 [docs/SPEC.md](docs/SPEC.md)）：

1. `hs_intent_mapper`：跨境 HS 税则品类意图映射、温度概率校准与 OOD 未知商品拒识。
2. `bonded_recall_calibrator`：检索词法、向量语义与保税热销多路召回的尺度校准及加权 RRF 融合。
3. `port_quota_enforcer`：基于 SQLite WAL 的买家单笔（5,000 元）/年度（26,000 元）清关额度账本与 Decimal 最大余数税费分摊。
4. `tariff_contraband_gate`：基于 SQLite WAL 的版本化税则正面清单/禁售清单引擎，支持生效期重叠校验与确定性冲突仲裁。
5. `customs_clearance_check`：保税口岸设施/冷链/库存核验与绑定 `tariff_revision_hash` 的自动失效清关缓存。
6. `duty_adjusted_merger`：含税到手价效用重排、累计额度可负担前缀标注及空可购/零相关安全 IR 指标评测。
7. `border_decision_log`：基于 SQLite WAL 的防篡改链式决策审计日志、拦截回执与税则修订前后差异对比。
8. `cross_year_quota`（M8）：跨年额度归属裁定（下单年锁定＋清关事件登记＋关账后调整，附理由与依据）、按自然年独立核算的年度账本、多件合单 5,000 元严守闸、跨年清关事件、退单返额幂等重试与带 SHA-256 摘要的额度回执；SQLite 条件更新＋幂等声明保证并发不超支、退额不重复。详见 [docs/CROSS_YEAR_ATTRIBUTION.md](docs/CROSS_YEAR_ATTRIBUTION.md)。

## 快速运行（无需安装第三方包）

### 1. 运行全量单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 场景

```bash
# 正常多路召回 + 税则修订发布 + 缓存自动逐出 + 最大余数税费分摊演示
PYTHONPATH=src python3 -m crossborder_duty_recall.cli demo

# 退化与对抗边界验证（生效窗重叠、OOD 拒识、多规则冲突仲裁、空可购安全指标）
PYTHONPATH=src python3 -m crossborder_duty_recall.cli degraded

# 跨年清关与退单返额全链路（裁定口径、5000 合单边界、元旦清关、跨年退款幂等、关账调整、并发探针）
PYTHONPATH=src python3 -m crossborder_duty_recall.cli crossyear
PYTHONPATH=src python3 -m crossborder_duty_recall.cli --db /tmp/cbdr.sqlite3 crossyear \
  --file sample_data/cross_year_quota_scenario.json

# 持久化 SQLite WAL 命令示例
PYTHONPATH=src python3 -m crossborder_duty_recall.cli --db /tmp/cbdr.sqlite3 quota --buyer-id BUYER-01 --seed-used 1200.00
PYTHONPATH=src python3 -m crossborder_duty_recall.cli --db /tmp/cbdr.sqlite3 recall --file sample_data/bonded_catalog_feed.json
PYTHONPATH=src python3 -m crossborder_duty_recall.cli --db /tmp/cbdr.sqlite3 decisions --limit 10
```

### 3. 启动 HTTP API 服务

```bash
PYTHONPATH=src python3 -m crossborder_duty_recall.api --host 0.0.0.0 --port 8000
```

或使用 Docker Compose（默认映射 `${PORT:-18208}:8000`）：

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18208/healthz
curl -s http://127.0.0.1:18208/routes
```

跨年额度入口（均返回额度回执 JSON）：

```bash
# 系统裁定跨年归属口径并给依据
curl -s -X POST http://127.0.0.1:8000/api/quota/attribution \
  -H 'Content-Type: application/json' \
  -d '{"order_placed_at":"2026-12-31T23:30:00+08:00","clearance_at":"2027-01-01T00:20:00+08:00"}'
# 多件合单（合计严守 5000）→ 年度账本扣减 + 额度回执
curl -s -X POST http://127.0.0.1:8000/api/quota/merged-order \
  -H 'Content-Type: application/json' \
  -d '{"buyer_id":"BUYER-01","idempotency_key":"ORD-20261231-01","order_placed_at":"2026-12-31T23:30:00+08:00","items":[{"sku_id":"SKU-A","declared_price_cny":"3000.00"},{"sku_id":"SKU-B","declared_price_cny":"2000.00"}]}'
# 元旦清关事件（额度仍归下单年）/ 跨年退额（同键重试幂等）/ 年度关账
curl -s -X POST http://127.0.0.1:8000/api/quota/clearance -H 'Content-Type: application/json' \
  -d '{"order_id":"ORD-20261231-01","clearance_at":"2027-01-01T00:20:00+08:00"}'
curl -s -X POST http://127.0.0.1:8000/api/quota/refund -H 'Content-Type: application/json' \
  -d '{"buyer_id":"BUYER-01","order_id":"ORD-20261231-01","idempotency_key":"RFD-20270105-01","refund_amount_cny":"5000.00","refunded_at":"2027-01-05T14:00:00+08:00"}'
curl -s -X POST http://127.0.0.1:8000/api/quota/year-close -H 'Content-Type: application/json' \
  -d '{"buyer_id":"BUYER-01","annual_year":2026}'
```

## 目录结构

```text
.
├── configs/bonded_ports.json          # 保税口岸能力与法定额度参数
├── docs/DEPTH.md                      # 模块架构与 7 项深度陷阱登记
├── docs/SPEC.md                       # 数据库表结构、API 契约与计税规范
├── docs/CROSS_YEAR_ATTRIBUTION.md     # M8 跨年归属裁定、依据、并发与回执规格
├── sample_data/                       # 正常召回、税则更新/额度耗尽、退化对抗、跨年场景样例
├── src/crossborder_duty_recall/       # 7 个独立业务子包 + M8 跨年额度子包 + core + cli + api
├── tests/                             # 每模块独立 unittest 用例 + 端到端集成测试 + M8 跨年用例
├── conftest.py                        # pytest 的 src 布局引导（免 PYTHONPATH）
├── Dockerfile
├── compose.yaml
├── pyproject.toml
└── requirements.txt
```
