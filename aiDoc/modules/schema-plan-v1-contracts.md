# Schema 规划 · V1 初始表契约与优化设计

返回[数据库 Schema 规划](schema-plan.md)。本分篇承载设计原则、Schema 划分、V1 初始表契约与优化设计。

## 1. 设计原则

2026-11-19 新增独立 SQLite `data/agent.db`（`AGENT_DB_PATH`），初始化入口 `app/database/agent_session.py::initialize_agent_database`，独立 `AgentBase`，不注册到 DuckDB metadata。两表：`agent_session(id, revision, state JSON, updated_at)` 与 `agent_memory(id, kind, content, source_session_id, revision, updated_at)`。修订号更新采用条件 UPDATE RETURNING；使用 WAL/FULL、短事务与5秒 busy timeout。会话最多64个、快照256KiB，显式记忆最多32条、每条400字符。第二阶段在原 state JSON 增加有界 `plans` 列表（最多4版/8步），保存输入来源、依赖/绑定、内容哈希、代码版本、有效期与批准状态；旧快照缺字段时读空列表，不做schema迁移。批准仅保存状态；第三阶段在同一JSON新增executions字典，每计划唯一实例、最多4份/各8步，含CAS调用检查点、一次性提案、原任务ID及标量摘要，不新增表。统一权限与执行见[阶段3决定](../plans/20261119-1457-agent-permissions-and-execution.md)，恢复/跨库核验仍留后续。见[整体需求](../plans/20261119-1049-agent-overall-plan-and-sqlite.md)和[阶段2决定](../plans/20261119-1405-agent-reviewable-plans.md)。

第四阶段不新增表或ORM列：session.state.executions.steps保存有界read_checkpoint及summary.recovery；metadata.job_log.metadata._agent_action、strategy.backtest_run.parameters._agent_action、portfolio.portfolio_plan.input_snapshot._agent_action绑定agent_action_v1确认ID/工具/参数哈希/原代码版本。研究身份在首次flush前写入，同一研究事务持久化；旧产物不补造确认血缘。详见[恢复证据合同](../plans/20261119-1448-agent-recovery-and-evidence.md)。

分支元数据保存在 `agent_session.state.forked_from`，含 `session_id` 与从零开始的 `message_index`，旧快照缺字段时按普通会话读取。分支 `messages` 保存所选提问之前的公开文本及分支自身往来。`history` 是有界的模型上下文窗口，按用户轮次截取工具调用及其结果。两者复用原 SQLite 表和快照容量约束。

2026-11-19 索引一致性维护不新增 schema、字段或键语义：定向恢复既有 `uq_job_log_id` 与 `ix_compact_market_security_symbol`，用临时唯一 guard 保护分事务重建，全列 SHA256/行数、索引定义和重开后的全部键点查保持一致，新增唯一必要任务审计。诊断入口 `scripts/maintenance/repair_index_consistency.py` 默认只读，不在启动初始化中自动重建索引。证据见[运维恢复决策](../plans/20261119-1014-operations-recovery-and-index-consistency.md)。

运维修复（2026-10-28）：`scripts/maintenance/restore_financial_unique_indexes.py` 仅恢复ORM已声明的 `fundamental.financial_statement.uq_financial_statement_key` 与 `fundamental.financial_indicator.uq_financial_indicator_key`，以修复旧库缺唯一索引导致的财务upsert失败；不新增表/字段或改变唯一键语义。应用释放数据库后，脚本持共享写锁、检查重复和空键、事务创建并后验核对，保存独立JSON审计；有重复/空键即拒绝，不自动删行或去重。全库其他缺失约束只审计不扩展修复。

1. **分层存储**：原始数据、可信数据、系统审计分 schema 存放。
2. **先留痕再消费**：外部数据先进 `raw`，不能直接写入 `market`。
3. **字段标准化**：`market` 层字段必须符合 `aiDoc/data/daily-bar-contract.md`。
4. **质量可追踪**：导入、校验、冲突、修复都必须有记录。
5. **首批克制**：V1 只做日线数据中心；后续 schema 已按路线图继续扩展，但仍保持消费方向清晰。

## 2. Schema 划分

首批核心 schema：

```text
raw       原始导入层
market    可信市场数据层
metadata  任务、质量、审计层（业务模块名 system）
```

主库创建的 schema 名称定义在 `app/database/session.py::SCHEMAS`，不在 `base.py`。当前清单如下；创建 `strategy` 命名空间不表示主库持有研究产物表：

```python
SCHEMAS = (
    "raw",
    "market",
    "fundamental",
    "factor",
    "strategy",
    "portfolio",
    "risk",
    "trade",
    "lake",
    "metadata",
)
```

`system` 为历史文档中的业务域名，相关 ORM 表物理上位于 `metadata`；下文物理表清单使用 `metadata.*`。研究库由 `research_session.py` 创建 `strategy` schema，模型挂 `ResearchBase`；SQLite 账本独立初始化，不属于主库 schema。

## 3. 首批表清单

建议 V1 第一批表：

```text
raw.import_batch
raw.daily_bar

market.security
market.trading_calendar
market.daily_bar
market.daily_bar_source_compare
market.manual_correction

metadata.job_log
metadata.data_quality_issue
metadata.data_source
```

其中最小可运行闭环至少需要：

```text
raw.import_batch
raw.daily_bar
market.security
market.daily_bar
metadata.data_quality_issue
metadata.job_log
```

## 第 4–13 节初始表契约

- [4. raw.import_batch](20261227-2359-schema-v1-table-contracts.md#4-rawimport_batch)
- [5. raw.daily_bar](20261227-2359-schema-v1-table-contracts.md#5-rawdaily_bar)
- [6. market.security](20261227-2359-schema-v1-table-contracts.md#6-marketsecurity)
- [7. market.trading_calendar](20261227-2359-schema-v1-table-contracts.md#7-markettrading_calendar)
- [8. market.daily_bar](20261227-2359-schema-v1-table-contracts.md#8-marketdaily_bar)
- [9. market.security_status_event](20261227-2359-schema-v1-table-contracts.md#9-marketsecurity_status_event)
- [10. market.daily_bar_source_compare](20261227-2359-schema-v1-table-contracts.md#10-marketdaily_bar_source_compare)
- [10. market.manual_correction](20261227-2359-schema-v1-table-contracts.md#10-marketmanual_correction)
- [11. metadata.data_quality_issue](20261227-2359-schema-v1-table-contracts.md#11-metadatadata_quality_issue)
- [12. metadata.job_log](20261227-2359-schema-v1-table-contracts.md#12-metadatajob_log)
- [13. metadata.data_source](20261227-2359-schema-v1-table-contracts.md#13-metadatadata_source)

## 14. V1 初始建表依赖顺序

以下保留 V1 初始依赖关系；当前各库初始化与兼容升级以 `app/database/` 代码为准，不是可直接执行的迁移脚本。

1. 创建 schema：`raw`、`market`、`metadata`。
2. 创建 `metadata.data_source`、`raw.import_batch`、`metadata.job_log`。
3. 创建 `raw.daily_bar`。
4. 创建 `market.security`、`market.trading_calendar`。
5. 创建 `market.daily_bar`。
6. 创建 `market.daily_bar_source_compare`。
7. 创建 `metadata.data_quality_issue`。
8. 创建 `market.manual_correction`。
9. 创建索引和约束。

## 15. V1 优化设计

真实采集开始后，数据库设计需要从“能建表”升级为“能长期跑”。V1 优化重点不是提前做复杂数仓，而是给当前链路补上约束、索引和演进边界。

### 15.1 约束分层

`raw` 层保留来源弹性，不对 OHLC、成交量、成交额做过强业务判断。原因是 raw 要承接外部脏数据和异常数据，后续由质量系统解释。

`market` 层必须强约束。进入可信消费层的数据应由数据库兜底保证：

- `adjust_type` 只能是 `none` / `qfq` / `hfq`。
- `quality_status` 只能是 `trusted` / `suspect` / `rejected` / `manual_fixed`。
- `quality_score` 必须在 `0-100`。
- OHLC 必须大于 0，且满足 `high >= open/close/low`、`low <= open/close/high`。
- `volume`、`amount` 如存在则不能为负。
- `source_count` 至少为 1。
- `market.daily_bar.symbol` 必须能在 `market.security.symbol` 中找到。

### 15.2 状态枚举

以下状态字段使用 check constraint 固化，避免后续服务随手写入不一致字符串：

```text
raw.import_batch.status: running / success / failed / partial
metadata.job_log.status: running / success / failed / partial
metadata.data_quality_issue.status: open / ignored / fixed / false_positive
metadata.data_quality_issue.severity: info / warning / error / critical
```

### 15.3 真实采集索引

同花顺、CSV、QMT 等来源开始持续导入后，`raw.daily_bar` 的高频访问不只是按 symbol 查询，还包括按来源、复权类型和日期窗口做批处理。因此增加：

```sql
index raw.daily_bar(symbol, adjust_type, trade_date)
index raw.daily_bar(source_name, symbol, adjust_type, trade_date)
```

### 15.4 回测查询索引

策略和回测最常见查询是“某证券 + 复权口径 + 日期区间 + 可信状态”。因此 `market.daily_bar` 保留通用索引：

```sql
index market.daily_bar(symbol, adjust_type, trade_date)
```

并增加面向默认消费路径的索引：

```sql
index market.daily_bar(quality_status, symbol, adjust_type, trade_date)
partial index market.daily_bar(symbol, adjust_type, trade_date)
where quality_status in ('trusted', 'manual_fixed')
```

### 15.5 审计和排障索引

质量问题和人工修复会成为后续数据运营界面的主要入口，因此增加：

```sql
index metadata.data_quality_issue(symbol, status, trade_date)
index metadata.data_quality_issue(status, severity, created_at)
index market.manual_correction(symbol, trade_date, adjust_type, field_name)
```

### 15.6 暂不做的优化

V1 暂不引入以下设计：

- 分区表：当前数据量尚未到需要按年份或月份分区的阶段。
- 版本化日线表：先用当前表 + raw 留痕 + manual correction 审计。
- raw 层严格去重唯一键：先允许完整留痕，等导入服务具备 upsert / conflict handling 后再决定是否启用。
- PostgreSQL enum 类型：先用 `varchar + check constraint`，便于早期演进。

