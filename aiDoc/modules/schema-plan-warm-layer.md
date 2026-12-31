# Schema 规划 · 温层 Parquet 研究层表

返回[数据库 Schema 规划](schema-plan.md)。本分篇承载温层研究表判定标准、现有表与可信层关系。

## 17. 温层 Parquet 研究层表

除 `raw / market / factor / fundamental` 等控制面表域外，**研究层**还有一类只存在于 Parquet 温层的表。它们不是控制面表的子集，而是独立的研究数据集。

### 17.1 判定标准（四要素齐备才算温层研究表）

一张表同时满足以下四条，才归入温层 Parquet 研究层表：

1. **只存在于 Parquet**：物理文件在 `backend/data/warm/exported/<release_tag>/<schema>/<table>/`，控制面 DuckDB（`data/stock_master.duckdb`）里**没有**对应的基表。
2. **无 ORM 模型**：没有 `app/models/**` 下的 SQLAlchemy 模型类，也不参与 `Base.metadata.create_all`。
3. **无 Alembic 迁移**：没有对应的 revision，也没有 `apply_schema_compatibility` 的幂等 ALTER。
4. **不出现在控制面 `information_schema`**：`SELECT * FROM information_schema.tables WHERE table_catalog='ctrl'` 查不到它。

**读取入口**统一为 `WarmLayerStore.connect()` 返回的 DuckDB 连接，配 `app/repositories/research_read.py` 的 `WarmResearchReadRepository`。

### 17.2 现有温层研究表

| schema.table | 内容 | 关键列 | 读取入口 |
|---|---|---|---|
| `research.valuation_history` | 东财估值历史序列（PE/PB/PS、总市值、总股本、流通股本、流通市值、涨跌幅） | `symbol`、`trade_date`、`close`、`pe_ttm`、`pb_mrq`、`ps_ttm`、`total_market_cap`、`total_shares`、`free_shares_a`、`float_market_cap`、`change_rate`、`pit_verified`、`source_name`、`observed_at` | `WarmResearchReadRepository.list_valuation_history` / `valuation_history_coverage` |

`research.valuation_history` 之所以放在 `research` 命名空间而不是 `market`，是因为它的行是**今天采集的历史数据**，不是当时可知的证据：全部行的 `pit_verified=false`。它不得被 `market.valuation_snapshot` 的通用读取器拾取，也不得写入控制面。

### 17.3 与可信层的关系

- 温层研究表**不是**可信层表的替代品。它们服务于「研究口径」而非「交易口径」，消费方向仍然是 `raw -> market -> factor -> research/backtest`。
- 温层研究表在 ORM 侧有**孪生读取路径**（见 `aiDoc/modules/backend-layer-rules.md`）：`research.valuation_history` 的 ORM 孪生是 `app/repositories/research_valuation.py` 的 `ResearchValuationReadRepository`，读控制面的 `market.valuation_snapshot`。两条路径的列名、排序和过滤语义一致，但覆盖范围不同：控制面只有实际采集过的交易日，温层才有完整回填。
- 字段级时点有效性差异必须显式暴露：温层的 `pb_mrq` 会前视最多 120 天，ORM 孪生因此把 `pb_mrq` 报为 `None`。温层保持原始 PIT 标记（现有历史补采均为 `false`）；ORM 没有字段级首次可得证据，默认 `pit_verified=false`，并排除 `_research_batch_id` 研究观察，覆盖统计也使用同一过滤。两条读取路径保留 `source_name` 并按日期、证券、来源排序，不静默合并多源同日记录。此次无表结构变更。

组合草案 `parameters` JSON 还保存可选 `style_factor_map` 与 `benchmark_symbol`，详情回读这些请求约束；旧记录缺键时保持空值。

仍暂不创建或不作为当前主线：

- 分钟线、Tick、逐笔成交表。
- 交易状态机及真实券商回报流水待 P6 单独评审表结构、幂等键、分区与回退方案。
- 严格版本化的 `market.daily_bar_version`。

新增表域必须继续遵守 `raw -> market -> factor -> research/backtest -> portfolio/risk -> trade` 的消费方向，不能让策略、回测或持仓推演链路直接绕过可信层。
