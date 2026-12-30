# 数据库 Schema 规划

[研究 DuckLake](../data/20261229-0715-research-ducklake.md)独立保存 market、factor、fundamental、参数引用、tail 与 audit.batches。该投影不变更 ORM、应用库表或索引。

本文记录 V1 数据中心的初始表契约及后续已落地表域。当前模型与各库初始化代码是实现证据：主库 `app/database/session.py`、研究库 `research_session.py`、账本 `positions_session.py`。仓库没有 Alembic 迁移目录；主库以显式兼容桥维护既有 schema，尚无完整版本化迁移与回退体系。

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

## 16. 当前已扩展表域

以下表域已经不再是“暂不创建”，而是当前代码的一部分：
- `factor.*`：因子定义、运行批次、因子值、横截面 profile。`factor.factor_definition` 新增非空 `category` 字段（11 个决策域分类，见 `aiDoc/research/decision-factor-framework.md`）与 `ix_factor_definition_category` 索引；派生因子（`xxx__transform`）继承基础因子分类，历史设计曾引用 Alembic `20260722_0024`，当前仓库无该迁移；新注册及派生定义由服务写入/继承分类，既有数据不能仅凭旧迁移编号认定已回填。
  - **2026-10-26 新增两列**：`factor_definition.pit_status`（`point_in_time` / `look_ahead` / `unknown`，默认 `unknown`）与 `factor_definition.status`（`active` / `retired`，默认 `active`）。两者是因子池分级器的硬闸门输入：`look_ahead` 与 `retired` 的定义硬冻结，`unknown` 不得进入核心池。`pit_status` 与 `status` 互不等价于 `is_active`——`is_active` 表示"是否参与批量画像"，`status` 表示"该定义是否还是活的证据"；IC 证据由专用脚本产出的定义因此 `is_active=False` 但 `status='active'`。
  - **`factor.factor_profile` 扩展指标列**：`long_short_forward_return_5d`、`long_short_forward_return_20d`（与既有 `long_short_forward_return_1d` 同义）与 `quantile_monotonicity_1d` / `top_quantile_turnover` 的落库保障。端点价差（top−bottom 分位）是极端分位收益方向的必要研究证据之一，不能单独证明可交易性，分级器以 1 日端点严格为正作为进入核心池的硬闸门。
  - **证据资格（2026-10-26）**：`factor.factor_profile.evidence_eligibility`（`strategy_eligible` / `research_only`，默认 `research_only`）和 `evidence_eligibility_reason` 附着于每日证据，而不是因子定义。汇总时只要任一日不是 `strategy_eligible` 即保持研究限定；核心池同时要求定义 PIT 合格和证据资格合格。这样未来同一定义用真实 PIT 快照重算时能获得资格，而今天补采的历史行不会被误判为可交易。
  - 这些列由启动兼容桥 `app/database/session.py::apply_schema_compatibility` 幂等补齐（`ALTER TABLE ... ADD COLUMN IF NOT EXISTS` + 既有行回填默认值），项目当前**没有** Alembic 迁移目录，schema 变更走该兼容桥。
- `strategy.*`：回测运行、成交、净值、持仓和绩效。**2026-10-24 起这 6 张表物理上位于独立 `data/research.duckdb`**（模型挂 `ResearchBase`，服务层 `research_db=None` 兼容参数贯穿，迁移脚本 `migrate_strategy_to_research.py`；见 `aiDoc/relations/20261024-1427-research-database-split.md`），**2026-11-11 起同一物理库新增第 7 张表 `strategy.external_observation`**（外部连接器观测快照，同样挂 `ResearchBase`，模型 `app/models/strategy/external_observation.py`，设计见 `aiDoc/relations/20261111-1415-a-stock-data-integration-assessment.md`），schema 限定名 `strategy.*` 不变，SQL/ORM 查询写法不变。新库训练产物关联 `backtest_run.training_artifact_id -> training_artifact.id` 使用默认外键删除限制，禁止删除被回测引用的产物，允许空引用；DuckDB 不支持 `ON DELETE SET NULL`，不能依赖它静默断开血缘。启动兼容桥为旧库幂等添加 nullable 的 `training_artifact_id` 和索引，保留已有回测记录；旧表追加列不追补外键，启用训练产物绑定前仍需正式约束迁移。当前独立滚动入口已支持不可变训练产物绑定与逐测试窗执行，并可启用训练窗自动选参；合同仍标记 `training_artifact_verified=false`，不能将产物绑定等同输入证据或策略资格认证。
  - 价格价值假设回测复用上述表，无新增 schema 或迁移。`backtest_run.parameters` 保存 `price_value_assumption_v1` 合同、显式假设、市场快照、引擎版本、输入哈希及完整 `price_value_report`（含决策日志）；`validation_mode=none`、`pit_verified=false`。标准成交/净值/持仓保持原定点精度，JSON 报告保留 Decimal 字符串精度；写入仅是研究存储，不创建 `trade.*` 事实。
  - **`strategy.strategy_definition`（2026-11-09 新增，主库）**：内置策略定义目录，模型挂 `Base`，与上述研究库的 7 张表分属两个物理库。字段：`name` + `version`（唯一键）、`display_name`、`description`、`category`、`parameters_schema`（JSON，参数契约）、`parameters`（JSON，锁定阈值的**取值**）、`locked_parameters`（JSON，锁定参数名清单）、`required_margin`（`NUMERIC(12,10)`，锁定的安全边际）、`inputs`（JSON，数据来源列路径）、`is_active`、`status`（`active` / `retired`）。约束：`required_margin` 为空或落在 `(0, 1)`。
    - `parameters` 列（2026-11-10 新增，nullable JSON）：承载除 `required_margin` 外的全部锁定阈值取值。`required_margin` 刻意**不放**在这份 JSON 里——同一个数字存两份可能互相矛盾的副本，参数就失去锁定意义。Decimal 一律用字符串（`"0.08"`），计数用整数。列可空是因为它是通过兼容桥加到既有库上的（DuckDB 的 `ALTER TABLE ADD COLUMN` 没法补 `NOT NULL`），读取时把缺失视为「没有额外阈值」。新库由 `create_all` 建成，与兼容桥路径一致。
    - 落主库而不是研究库是决定性的：策略定义必须在**每次调用**时被读取，而研究库在研究脚本写入期间会对任何读请求返回 409；放进研究库会让内置策略在研究作业运行时整体不可用。
    - 不复用 `factor.factor_definition`：那张表是**因子目录**，其行会被批量画像与因子池分级器消费，塞入策略会产生假因子。也不复用 `strategy.training_artifact`：它的主键是 `window_id`（一行一窗口），承载不了可跨窗口反复调用的策略定义。
    - 由 `app/strategies/registry.py::register_all_strategy_definitions` 按 `(name, version)` 幂等 upsert；`app/repositories/strategy/definition.py` 提供 `ensure()` / `get_by_name_version()` / `get_active()` / `list()`。
    - 新表由 `Base.metadata.create_all` 幂等创建，不新增 Alembic 迁移；当前 schema 变更仍走 `app/database/session.py::apply_schema_compatibility` 兼容桥。
    - **版本演进（2026-11-10）**：`@v1`（仅价格闸门）与 `@v2`（价格 + 质地闸门）均置 `status='retired'` 保留供审计，`@v3` 为 `status='active'`。`@v3` 的 `parameters` 携带 4 个新增锁定阈值：`min_revenue_cagr_3y=0.12`、`min_net_profit_cagr_3y=0.15`、`decline_streak_years=2`、`max_debt_ratio_rise_3y=0.10`。`required_margin` 在三个版本中恒为 `0.30`。
  - **`strategy.external_observation`（2026-11-10 新增，研究库）**：外部连接器观测的**可审计快照表**，模型挂 `ResearchBase`（物理上在 `backend/data/research.duckdb`，与上方回测产物 6 表同库，研究库合计 7 表）。字段：`symbol`、`source`、`observation_type`、`as_of_date`、`captured_at`、`payload`（JSON）、`payload_version`；唯一键 `(symbol, source, observation_type, as_of_date)`，按 `(symbol, source, observation_type, as_of_date)` 幂等 upsert。
    - **这张表永不被任何闸门读取**。外部数据（券商一致预期、机构评级、研报观点）没有「首次可得时间」，本身就是前瞻性预测；把它接入闸门会让 PIT 约束形同虚设。表的存在意义是**留存证据供审计**，闸门证据仍只来自控制面与温层的事实数据。
    - 读取与渲染在 `app/services/value_investing_research_card.py`：装配成研究卡，与已实现事实分区呈现，一致预期统一放在 `forward_looking` 块并固定附带「机构一致预期是前瞻性预测，不是已实现事实，不参与本策略的任何闸门判定」警示语。**没有观测的证券不出卡**，避免把「看过但没找到」与「没看过」混为一谈。
    - 写入脚本 `backend/scripts/research/capture_value_investing_observations.py`（`--observations` 读连接器原始 JSON，`--include-trap-examples` 只收「陷阱闸门是唯一否决理由」的标的）。
- `raw.daily_bar / market.daily_bar`：估值研究依赖 `limit_up / limit_down / is_suspended / special_treatment_status`，从选定 raw 记录复制至可信日线。沿用当前 DuckDB 初始化兼容桥幂等补列，旧行限价和特殊处理状态保留 NULL，停牌字段沿用 false 默认值；默认值不证明历史可交易，研究仍要求明确普通状态和有效限价。既有值不覆盖，实际用户数据库未由本次开发直接升级。
- `market.security_status_event`：记录每只股票在每个交易日的状态（正常、停牌、ST、*ST、退市整理、未上市、已退市等），作为区分“真实停牌”与“数据缺失”的事实源。`market.daily_bar` 只保存可交易日行情，停牌日无 bar；下游应通过本表判断证券可交易性。
- `portfolio.*`：组合计划和目标持仓。`portfolio.portfolio_plan` 以 nullable 的 `idempotency_key`、`request_hash` 和 `input_snapshot` 兼容历史记录；新公共草案 API 要求幂等键，保存规范化手工输入快照，并通过唯一索引防止重试生成重复草案。`portfolio_plan.parameters` 记录组合约束口径，当前包含 `enforcement_mode`（`proportional_scale` / `score_ranked_trim`，默认等比缩放）和 `extra_symbol_caps`（单标的额外上限字典），用于回放与审计。`portfolio_plan.style_risk JSON` 将 Decimal 数值编码为十进制字符串，保存绝对风格暴露、历史风险指标、因子日期/版本/运行 ID/截面覆盖数和收益样本范围；旧记录 NULL 表示未记录，不作补算。草案 API 将现金约束到 DECIMAL(24,4)、输入价约束到 DECIMAL(18,6)，避免计算值与落库精度分离。`portfolio_target` 行记录 `requested_weight` / `constrained_weight` / `final_weight`、`score`（可选，记录择优截断排序依据）及调整原因。既有主库可能缺 `portfolio_plan.style_risk JSON` 与 `portfolio_target.score DECIMAL(18,10)`；启动兼容桥逐列、分事务幂等补齐，两列均 nullable，旧记录保持 NULL。2026-11-17 已对本机主库执行该定向升级并核对结构及只读草案列表；不对历史草案补算风格风险或分数。
- `trade.*`：**仅承载本地模拟推演账户与持仓记录，不含任何真实券商表或真实账户写操作流水**；`paper_account_equity_snapshot` 按账户/估值日 append-only 保存现金、市值、总权益、观测高水位、回撤、历史连续状态和三类哈希，`paper_account_equity_component` 复制逐持仓数量、成本、未复权价格及行情质量血缘。旧历史不回填，首条固定为 `bootstrap`。`paper_execution_approval` 一对一绑定通过的正式风险评估，保存代码版本、评估、账户、净值、readiness、ADV、政策和规范化订单批次哈希；状态限定为 `pending -> consumed | expired | revoked`，创建和撤销分别使用唯一幂等键。`paper_execution_batch` 以 approval 和执行幂等键双唯一约束保存代码版本、前后账户状态、执行政策、输入/结果快照和稳定失败码，并以 check constraint 约束 completed/rejected 的计数、现金、hash 和时间不变量；新 `paper_order` 通过 nullable 的 batch、risk order 和 execution index 兼容旧记录，`paper_fill` 限定每个同步 full-fill 订单一条成交。`trade.trading_circuit` 是单行全局熔断（`scope='global'` 唯一），持久化 `armed | halted` 状态、`manual | daily_loss_limit` 原因、日亏损阈值 `daily_loss_ratio_limit`（`(0,1]`）及熔断/解除的时间、操作人和各自幂等键；由审批与执行服务在接单和成交前读取，熔断时拒绝。`trade.trading_order` 是通用 OMS 订单，`venue`（`paper | qmt | ptrade | easytrader`）强制分区模拟与实盘，`client_order_id` 唯一幂等、`filled_quantity` 维护部分成交，状态走 `created -> submitted -> partial_filled -> filled | cancelled | rejected` 六态；`trade.order_state_transition` 逐跳留痕，唯一约束 `(trading_order_id, to_status, idempotency_key)` 保证迁移幂等。真实 venue 订单仅在 live 门禁开启且逐单确认后才会产生，默认关闭、与研究产物分区。
- `risk.*`：`risk_check` 保留旧行 nullable 兼容，并为新正式评估绑定 account、equity snapshot、plan/readiness/ADV/policy/evaluation 哈希及幂等键；`risk_check_order` 复制参考价、投影权重、服务端 ADV 20/15 输入和逐规则结果。风险记录不等于交易订单。
- `fundamental.*`：财务报表与指标。
- `market.alternative_data_snapshot`、`market.index_constituent_snapshot` 和 `market.valuation_snapshot`：另类数据、指数成分和估值快照。
- `lake.release`：新 `release_id` 由数据集、checksum、schema 版本、日期范围、行数、父 release、代码版本和元数据共同取 SHA-256，绑定内容与不可变血缘；相同事实重跑复用原行。升级前按 `dataset + checksum` 生成的 16 位 ID 保留，且在所有不可变字段相同时继续复用；字段不同才生成新 ID，不改写旧行。表同时记录质量状态、文件 manifest 和 active 指针。`factor.factor_run.release_id` 绑定因子输入 release，`market.adjustment_factor.release_id` 绑定复权血缘。现有 DuckDB 由启动/日循环入口执行幂等兼容升级，为这两个既有表补充 nullable `release_id`；新表仍由 SQLAlchemy metadata 创建。
- `positions`（独立 SQLite，`data/positions.db`）：手工记账的真实持仓账本（决策见 `aiDoc/relations/20261023-1925-position-ledger-sqlite.md`），与智能体 SQLite 状态库分别保存不同事实。`position_book` 记账本名与现金（`cash_quants` 整数最小单位 0.0001 元，满足定点要求），`position_trade` 记买卖流水（side/quantity/price_quants/fee_quants/trade_date/幂等键）。持仓数量、平均成本与已实现盈亏由流水按 `(trade_date, id)` 重放推导，不落库；估值价格取 DuckDB `market` 可信层，缺价时按成本估值并标记 `price_stale`。卖出校验净持仓非负，删除流水后重放校验不产生负持仓。
  - 来源托管（2026-11-30，决策见 `aiDoc/relations/20261130-2145-ths-ledger-position-sync.md`）：`position_book` 增 `source_name`（默认 `manual`）、`external_key`（唯一索引）、`last_synced_at`；`position_trade` 增 `source_name`、`security_name`（ETF/逆回购缺主数据时的名称兜底），`side` 取值扩为 `buy`/`sell`/`transfer_in` 且 `price_quants >= 0`（份额折算与转托管流入只增数量、不加成本）。新增 `position_source_snapshot` 存外部账本报告的持仓事实（数量、来源均价、来源市值、`row_hash`），唯一键 `(book_id, source_account_id, snapshot_date, symbol)`，**只用于交叉校验，不参与本地估值**。SQLite 的加列与 CHECK 变更由 `positions_session.apply_positions_schema_compatibility()` 幂等升级（缺列补列，CHECK 不含 `transfer_in` 时按 ORM 定义重建交易表并校验行数）。
- `market.security_industry_history`（模型 `app/models/market/security_industry_history.py`）：行业的时点事实源，字段 `symbol` / `industry` / `effective_from` / `effective_to`（NULL 为开放区间）/ `source_name`；`(symbol, effective_from)` 唯一，窗口查询走 `ix_security_industry_history_window`。`market.security.industry` 只承载**当前标签**，历史因子若直接读它就是把今天的分类倒填进过去；生产 `source_name='sw_industry_history'`（申万归属变动表，2026-11-11 起）。2026-10-24 那批 `source_name='current_label_backfill_20261024'` 的假区间（每标的一条、`effective_from` 即上市日、`effective_to` 全 NULL）只在申万覆盖到的标的上被删除重写，未覆盖标的保留原回填行并靠 `source_name` 区分，不会被当成时点事实。写入只走 `app/repositories/market/security_industry_history.py::record_interval`（关旧区间再插新区间），采集服务 `app/services/industry_history_collection.py`，决策见 `aiDoc/relations/20261111-1810-industry-point-in-time-history.md`。
- `fundamental.financial_statement_revision`（模型 `app/models/fundamental/financial.py:85`）：`financial_statement` 只保留同一报表键的最新内容，本表在内容变化（更正/重述/补公告日）前保存上一版本，`revision_no` 从 1 起按内容变化递增，唯一键 `(symbol, statement_type, period, fiscal_year, fiscal_period, revision_no)`。因子运行绑定 `statement_content_digest` 与修订绑定元数据，因此历史运行可审计到当时可见的报表内容。
- `raw.corporate_action` / `market.corporate_action`、`raw.financial_payload`、`raw.vendor_snapshot`：公司行为、财务 payload 与供应商原始快照的 raw 留痕层，全部只进 `raw`，由对应采集服务写批次，可信消费仍走 `market` / `fundamental`。证据补采（公司行为 / 换手率 / 退市名单）每轮都留 `raw.import_batch` 与 `raw.vendor_snapshot`。
- `factor.factor_value`：因子值长表，唯一键 `(symbol, trade_date, factor_name, factor_version)`，值列 `value` 为 `NUMERIC(24,10)` 非空，并带写入批次 `run_id`；与 `factor.factor_run`、`factor.factor_profile` 一起构成可复现因子事实，`factor.factor_run.release_id` 绑定温层输入 release。
  - 该列的 DuckDB ORM 映射保留原生 Decimal 精度，物理列类型不变，无需迁移。已有行按库内实际值读取，不回填历史写入时损失的精度。
- `trade.paper_position`：模拟推演账户的当前持仓行，与 `paper_account` / `paper_order` / `paper_fill` / 净值快照及组件同域，仍只是本地推演结果，不对应任何真实账户持仓；真实持仓账本在 `positions` 域。

### 原始快照与因子运行的共享正文

新控制库初始化时启用，旧库通过[离线迁移](../relations/trusted-daily-data-center.md#共享-json-正文迁移)显式切换。两种布局保留同名、同列、同类型的逻辑读取。迁移后物理关系如下。

| 对象 | 约束与用途 |
| --- | --- |
| `metadata.json_body` | `id BIGINT` 主键、`digest VARCHAR UNIQUE NOT NULL`。每份 JSON 原文的 UTF-8 SHA-256 只有一个登记。正 ID 由 `json_body_id_seq` 分配。普通正文只占 `body JSON` 或 `pdf BLOB` 之一。第三期结构化正文标记 `is_part=true`，这两列均空。负 ID 为历史索引，不另存正文 |
| `metadata.json_body_history` | 负 ID 主键。普通正文只占 `body JSON` 或 `pdf BLOB` 之一，结构化正文只保留 `is_part` 标记。日常增量不重写历史行组 |
| `raw.vendor_snapshot_refs`、`factor.factor_run_refs` | 沿用原表列序、索引、业务 ID 和默认序列。`raw_payload`、`metadata`、`parameters` 改存 BIGINT 正文 ID。旧版双列引用仍保留原生 JSON 参数。SQL NULL 不登记，JSON null 有独立正文 |
| `raw.vendor_snapshot`、`factor.factor_run` | 只读视图解析引用，缺失正文时读取该值报错。原 ORM 模型保留，显式 SQL 写视图不受支持 |

第三期五个 `metadata.evidence_*` 视图读取固定 DuckLake 文件及同名 `_hot` 增量表。`vendor_items` 与 `revisions` 以摘要复用内容，负部件 ID 来自封存表，正 ID 在热表内连续分配。`parts` 以正文 ID 保存原文头尾、类型与修订引用，`observations` 以正文 ID 和序号保存有序观测，`status` 保存日期、状态和可选证券代码。对外仍返回完整 JSON。仅能逐字节还原的格式拆分，其他格式保留原文。

正文登记和引用行通过同一 SQLAlchemy 事务写入。命中摘要后再比对原文，更新只切换本行的引用。业务行删除或改写不会立即删除历史正文。反向迁移可还原全部仍有引用的业务记录，不保留已无业务引用的正文。

### 早期版本成员

`shared_lake/v4b` 的六张只读表只服务固定的早期发布。`capture_headers` 保存批次边界和采集属性，`capture_members` 保存同版选中行 ID、批内序号及可空的批次 25 原 ID，`vendor_members` 保存供应商 ID、来源属性、时间与无法重算的哈希。`raw_residue` 保存例外行，`residue_copies` 为重复内容保存独立 ID、批次和时间。`factor_members` 按因子名称与版本记录原运行 ID、更新时间及创建时间。对外列序、定点精度、空值与重复数保持不变。

### 第四期原件登记

[4A 离线切换](../relations/trusted-daily-data-center.md#第四期原件与参数)后，`metadata.json_body` 和 `json_body_history` 改为同名兼容视图。快照与因子运行的引用表、序列和接口不变。

- `metadata.original_index` 保留原正负 ID 主键和唯一 SHA-256。已封存的正文标记为 `sealed`，第三期结构化引用及本地独有短正文为 `local`，新组装的正文为 `recipe`。SQL NULL 不登记，JSON null 有正文。
- `original_recipes` 记录正文 ID、类型、原始间隔与有序引用，`original_blocks` 按摘要唯一存储新片段。正序号引用相应类型的封存字典，负序号引用本地字典。每份组装记录的间隔数必须比引用数多一。
- 只读 `original_payload` 和 `original_dictionaries` 连接 `filing`、`response`、`parameters` 三组数据和字典。业务视图照常返回 JSON，写入经原 ORM 事务。显式还原会把现有引用与后续增量重新展开为业务列。

### 第四期控制窗口与增量

[4C 历史复用](../relations/trusted-daily-data-center.md#第四期控制面历史与原始记录)把 `market.daily_bar`、`adjustment_factor`、`valuation_snapshot`、`fundamental.financial_statement`、`financial_indicator`、`financial_statement_revision`、`raw.daily_bar` 和 `raw.financial_payload` 变为同名只读视图。ORM 映射不变，物理写表为各自的 `_hot`，保留原序列、列、业务唯一键和 ID 唯一性。

- `control_history` 中的固定视图绑定已核对的文件，原始层视图带 `raw_` 前缀。表 `masked` 以关系名和原行 ID 标识被更新或删除的历史行。表 `adjustment_labels` 按 ID 记录单独变化的发布 ID 与更新时间。
- `raw_receipts` 以关系名和采集 ID 为主键，保存原文所在行 ID、批次和日线采集时间。仅直接引用同表更早的可见实体，不允许多跳、实体重号或孤立引用。`raw_writers` 按原始表名保留一个事务计数器，写入与更正竞争同一行，阻止旧快照串改引用。
- ORM 和已适配批处理按原逻辑名查询。增量写入由 `history_writes` 路由，冲突更新原始记录须显式给定每行 ID。原生批量导入在分配序号时同时校验引用 ID。变更主键或业务键在提交前核对逻辑表，复权标签、更新遮挡、批量预处理和引用均随事务回滚。

### 第五期历史版本成员

`shared_lake/v5a` 在 `main.ic_bounds` 按证券与因子保存起止交易日，在 `ic_attributes` 保存原版名称、运行 ID 与两个时间戳，在 `ic_exception` 按证券、交易日和因子保存差异原值（DECIMAL(24,10)）。共 32,865 个范围、一组属性、一行例外。11 月两版发布的相同记录直接按封存清单复用，不新增事实表。主库和研究库的表结构、业务主键不变。

`shared_lake/v5files` 外部登记目录有 15 张物理表。八张 `blocks` 对应温层七类结构和无行号的因子变体。三张 `vendor` 分别是同花顺日线、复权和事件。四张 `quarantine` 分别是修复失败的原始日线、标准日线、复权及隔离行业因子。硬链接别名和版本映射见[历史文件目录](../relations/system-map.md#历史文件目录)。

`shared_lake/increments` 按逻辑表和物理列型指纹分组，DuckLake 表只指向已核对的新增文件。`index.json` 记录父代、发布汇总摘要、非空快照顺序及目录摘要。发布汇总中的 `lake_increment` 固定逐表 manifest 摘要与硬链接。完整继承时汇总保留 `inherited_rows`，不声明空表。

分区可带内部引用列。控制窗口的 `__frozen_body_id` 指向 4C 固定行，保留原始记录编号、批次、观察时间或复权发布标记等独立字段。研究估值的 `__valuation_owner` 直接指向含完整数值的祖先版本，当前行保留证券、交易日和观察时间。无引用行保存完整内容。引用仅在逐字段相同且回读一致时成立。逻辑视图隐藏内部列，沿用原列类型和顺序。见[温层增量发布](../relations/system-map.md#温层增量发布)。

### 控制面大表的两种物理布局

新库仍由 ORM 建表。显式运行[离线归档](../relations/trusted-daily-data-center.md#控制面大表归档)后，原名保留为同列、同类型的 DuckDB 持久视图。历史来自独占 Parquet 或经全列验证的 DuckLake 131 固定文件集合。增量仍归本表所有。读者继续按原名查询，写者由 `app.database.control_archive.write_table` 在当前 catalog 内选择物理表。

| 逻辑表 | 迁移后的写入表 | 历史记录的处理 |
| --- | --- | --- |
| `factor.factor_value` | `factor.factor_value_hot` | 同键重算先将历史行按原 ID 和时间戳转入热表，事务内屏蔽旧行，再按原四列唯一键 upsert。保留 `DECIMAL(24,10)`、版本和 `run_id`。失效操作同时处理历史与热表 |
| `market.security_status_event` | `market.security_status_event_hot` | 按 `symbol, trade_date, status, source_name` 在全集防重，保留来源、批次、JSON 原文、有效区间和时间戳。BaoStock 按原对账规则只补缺失观察 |

`control_archive.files` 以逻辑表名为主键，记录所有者主库绝对路径、文件绝对路径、SHA-256 和行数。`control_archive.masked_factor` 以已被替换或删除的归档行 ID 为主键。`control_archive.visible_factor` 用反连接排除这些 ID。独占归档重写当前有效行并清空热表与屏蔽表。共享布局的清单指向固定 READY，`control_archive.deltas` 只登记本库拥有的增量文件。折叠保留屏蔽 ID 及同 ID 的修订热行，不复制固定历史。回迁时还原原表名及索引，移除以上内部对象。序列沿用原高水位，检查缺失序列时按逻辑表最大 ID 修复。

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
