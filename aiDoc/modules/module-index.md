# 模块索引 Reference

[DuckLake 研究工具](../data/20261229-0715-research-ducklake.md)位于 backend/scripts/research，覆盖输入冻结、分批迁移、回退、纯股逐日复核与配对报告。

## 后端模块

| 模块 | 当前职责 |
| --- | --- |
| `api` | HTTP 语义、参数校验、响应模型 |
| `services.factor_recovery` / `repositories.factor.recovery` | 从原记录恢复有界单因子计算，预检输入与覆盖，新 run 留真实代码和价格摘要并复查；未知版本拒绝，旧失败保留 |
| `scripts.maintenance.repair_index_consistency` | 默认只读比较索引点查与全表键；精确指定已证实异常索引后持锁维护，唯一 guard、前后全列哈希及 checkpoint 重开验证，写审计，不复制业务库 |
| `services` | 导入、构建、因子、批量因子截面诊断（含证据资格汇总）、回测、组合、风控、模拟盘等业务流程 |
| `factors` | 因子分类常量与因子定义目录预注册（registry） |
| `repositories` | SQLAlchemy 查询、upsert、分页、持久化 |
| `models` | ORM 表结构 |
| `models.factor.factor_value` | DuckDB 按十进制文本写入定点因子值，ORM 直接读取 Decimal，避免浮点转换丢失有效位 |
| `data_sources` | HiThink、Eastmoney、Xueqiu、Tencent 行情/估值、TDX 官方行情（由 `tdx_package.py` 原生解析）、新浪复权因子与代码归一化、申万行业、基金与证据采集（公司行为/退市/换手率）适配；只做获取与初步解析，不直接写 `market` |
| `schemas` | 请求/响应 Pydantic 合同，含费用模型版本白名单等取值约束 |
| `config` | `settings.py`（pydantic-settings，读 `backend/.env`，含 `source_code_version()` 代码摘要）与 `data_contracts.py`（跨层数据合同版本常量，如复权因子可信来源） |
| `indicators` | 指标计算公共能力，供因子与策略复用 |
| `utils` | 跨层工具：`duckdb_write_lock.py`（域写锁）、`discard.py`（安全废弃）、`symbol.py` 等 |
| `services.job_lease` | 任务进程 OS 租约（每进程占 32 个固定槽之一）与孤儿 `running` 收敛：只有对应锁可取得时才写 `failed + completion_status=unknown`；旧版无租约记录由 `scripts.maintenance.reconcile_legacy_running_jobs` 显式收敛 |
| `scheduler` | 工作日同步、近期补齐、因子批量计算日级调度，以及 `daily_loop` 数据→因子闭环编排；所有调度入口写入 `system.job_log`。随 API 进程只启动 3 个 worker（`auto_data_sync`、`price_value_input_prep`、`price_value_screen`，见 `app/main.py` lifespan，因此服务必须单 worker 运行）；`create_daily_loop_scheduler` / `create_daily_sync_scheduler` / `create_factor_pipeline_scheduler` 是 cron 工厂但仓内无调用方，须显式用 `backend/scripts/scheduler/` 下对应脚本运行，当前只有 `create_recent_data_completion_scheduler` 有仓内入口 |
| `lake` | Parquet/DuckDB 离线数据湖 |
| `backtest` | 日频事件回测内核 |
| `services.backtest` / `services.backtest_query` / `services.backtest_snapshot` | 回测执行编排、结果查询与比较、确定性输入快照分别维护；`services.backtest.BacktestQueryService` 保留兼容导入，快照字段、版本及哈希序列化口径不变 |
| `strategies` | 策略研究模板 |
| `strategies.quality_value_attention` / `services.quality_value_data` / `repositories.strategy.quality_value_data` | 双低一高只读研究筛选：显式证据、硬门槛、归因/催化剂、六维评分；证据包CLI和数据库只读CLI，后者保留全股票池及数据缺口，无收益回测、仓位或交易信号 |
| `strategies.price_value` / `services.price_value_research` | 纯 Decimal FCFE 情景计算及只读研究编排；消费可信行情与显式用户假设，不认证历史财务、不生成交易信号 |
| `strategies.value_investing` / `services.value_investing_screen` | 内置价值投资选股内核 `value_investing_margin_v3_1` 沿用 @v3 参数。准入、质量、价值、安全边际四层漏斗使用 Decimal，缺证据阻断，已知不合格排除。三年营收和净利 CAGR 仅可替代已知偏低的 ROE，仍检查四个年报期连跌、负债率变化及价格。盈利锚与净资产锚取小，`buy_cost_ceiling = V_low × (1 - required_margin)`。报告含 `quality_profile`、`price_gate_only`、`growth_path_count`、[`growth_path_audit`](../research/20261217-1022-value-investing-growth-audit.md) 和 `value_trap_removed_count`。绝对估值由独立的只读 FCFE 情景研究承担。 |
| `services.value_investing_research_card` / `models.strategy.external_observation` | 外部连接器观测的**研究卡**与可审计快照表（研究库 `strategy.external_observation`）：补上本地无数据的「主营业务」与「市场份额/竞争优势」两维，与已实现事实分区呈现（一致预期放 `forward_looking` 块并附警示语）；**外部数据一律不参与任何闸门判定**——无时点、前瞻性预测接入闸门会让 PIT 约束形同虚设；没有观测的证券不出卡 |
| `strategies.registry` / `repositories.strategy.definition` / `models.strategy.definition` | 内置策略定义目录 `strategy.strategy_definition`（主库）：`name`+`version` 唯一键、`parameters_schema` 参数契约、`parameters` 锁定阈值取值、`locked_parameters` 锁定清单、`required_margin` 锁定安全边际（`NUMERIC(12,10)`）；按 `(name, version)` 幂等 upsert（`@v1`/`@v2` retired、`@v3` active），屏幕从目录读回锁定参数而非从调用方取值 |
| `backtest.price_value` / `services.price_value_backtest` | 单股加现金的版本化假设历史模拟；复用 FCFE 与费用计算，可信未复权行情及交易日历驱动收盘信号、次日开盘成交和持续退出；仅保存 `strategy.backtest_*` 研究事实与合同，不创建 paper/真实订单、不认证历史时点 |
| `portfolio` | 组合构建内核；`portfolio/defaults.py` 是风险预算默认值的唯一来源（可由 settings 覆盖） |
| `market` | `price_limit.py` 按板块从 `pre_close` 推导涨跌停价；`utils/symbol.py` 提供 symbol→交易所解析 |
| `repositories.research_read` | 温层 Parquet 只读仓库（ORM 仓库的孪生实现），供回测/研究读路径使用；含 `list_valuation_history` / `valuation_history_coverage` 读温层研究表 `research.valuation_history` |
| `repositories.research_valuation` | 估值历史 ORM 孪生读取仓库，读控制面 `market.valuation_snapshot`；排除 `_research_batch_id` 研究观察，列表与覆盖统计同口径，`pb_mrq` 报 `None`、`pit_verified` 默认 `false`；两条研究读取路径保留 `source_name` 并按日期、证券、来源确定性排序 |
| `market.special_treatment` | 从证券简称派生 ST / *ST / 退市整理状态（交易所改名即状态证据）；只对 `security_type='stock'` 生效，概念/行业指数名称含「ST」字样不误判 |
| `services.calendar_completion` / `repositories.market.calendar_observation` | 核验成功参考数据批次的完整原始开市日列表、页哈希与三所映射；仅在源首末日期内部补齐自然日日历，拒绝已有状态冲突，保留派生批次审计 |
| `services.price_value_input_prep` / `services.price_value_screen` | 晚间或显式当前补采的相对估值研究观察；区分价格日与实际财务可得时刻，校验血缘、鲜度、走势与现金流证据，保存版本化名单；研究观察排除通用估值及历史认证消费 |
| `services.price_value_shortlist` | 纯 Decimal 的版本化估值与连续盈利门槛、周期行业及异常 ROE 复核分流；确定性排序后生成最多10只且每行业最多2只的人工研究队列，保留全量达标池、容量递延与逐股原因 |
| `services.valuation_history_collection` | 东财估值历史采集服务：并发分页、Decimal 精度保持、双闸门（价格零容差 + 股票池覆盖下限 + 重复键）、SQL 内 JOIN 闸门、原子发布 |
| `utils.discard` | 先将废弃目录改名移出读取路径，再尝试回收当前及既有 `.trash/` 目录；清理失败会留痕，不能把 `.trash/` 当长期保留层 |
| `risk` | 下单前风控内核 |
| `trade` | 本地模拟推演执行与持仓记录（BrokerAdapter 仅隔离本地模拟回报） |
| `services.position_book` / `services.position_metrics` / `services.position_analysis` / `services.portfolio_drift` | 真实持仓账本（独立 SQLite）记账与重放推导、共享 Decimal 持仓指标（盈亏/集中度/行业暴露）、paper 账户持仓与净值绩效只读分析、组合草案与真实/模拟持仓的偏离检测（只读建议，不生成订单） |
| `database.research_session` / `backtest.rebalance` / `utils.duckdb_write_lock` | 独立 research.duckdb 引擎与会话（strategy 产物域，`research_db=None` 兼容贯穿）、回测调仓日选择（daily/weekly/monthly/N 交易日）、DuckDB 跨进程写锁（主库 `duckdb_write.lock` / 研究库 `research_write.lock`） |
| `database.session` / `scripts.maintenance.recover_duckdb_wal` | 控制面 schema 兼容桥：为旧组合计划/目标表幂等补齐 nullable `style_risk` / `score`；序列默认值仅在缺失或指向错误序列时才补发 DDL，初始化末尾立即 CHECKPOINT，避免 WAL 留下不可回放的默认表达式条目（DuckDB #18259）；`recover_duckdb_wal` 用 ATTACH 绕过该回放缺陷并无损折回 WAL |
| `database.control_archive` / `scripts.maintenance.parquet_control_plane` / `scripts.maintenance.control_archive_checks` | 因子值和证券状态的[归档与回迁](../relations/trusted-daily-data-center.md#控制面大表归档)，含视图读写路由、逐行比较和清单校验 |
| `database.legacy_layers`、`sealed_lake` | [早期版本去重](../relations/trusted-daily-data-center.md#第四期早期版本去重)。`scripts.maintenance.legacy_layers` 构建及核对投影，`lake_generation` 隔离离线构建和发布锁 |
| `database.originals`、`original_parts` | [原件与参数](../relations/trusted-daily-data-center.md#第四期原件与参数)的正文判重和原始片段复用。`scripts.maintenance.originals` 编排构建和逐份核验，`control_generation` 负责主库替换和失败恢复 |
| `database.release_members`、`scripts.maintenance.release_members` | [历史版本复用](../relations/trusted-daily-data-center.md#第五期历史版本复用)、供体校验和离线切换 |
| `database.parquet_registry`、`scripts.maintenance.parquet_registry` | [历史文件目录](../relations/system-map.md#历史文件目录)原位登记、别名校验、隔离和只读审计 |
| `database.incremental_files`、`incremental_members`、`scripts.maintenance.warm_publication`、`incremental_catalog` | [温层增量发布](../relations/system-map.md#温层增量发布)、正文引用、DuckLake 事务、回读和中断恢复 |
| `database.market_history`、`raw_history`、`history_writes` | [控制窗口历史](../relations/trusted-daily-data-center.md#第四期控制面历史与原始记录)的封存视图、事务增量与原始记录引用。`scripts.maintenance.market_history`、`history_control`、`raw_history_files` 负责文件登记、候选生成及完整性核验 |
| `database.shared_lake`、`version_members`、`vendor_projection`、`evidence_parts` | [共享历史与原始证据](../relations/trusted-daily-data-center.md#第三期共享历史与原始证据)。`scripts.maintenance.vault_build`、`vault_control`、`verify_vault`、`publish_vault` 负责离线构建、逐列核验和切换，`partition_reuse` 在发布前复用相同分区 |
| `database.lake_binding` / `scripts.maintenance.share_ducklake` | [共享快照 131 的物理文件](../relations/trusted-daily-data-center.md#共享快照-131-的物理文件)，包含固定成员、发布层映射、候选验证与旧分区退役 |
| `database.json_bodies` / `scripts.maintenance.deduplicate_json` | 原始快照和因子运行[共享正文](schema-plan.md#原始快照与因子运行的共享正文)，包括 ORM 写入路由、原文字节判重、候选库校验与反向迁移 |
| `scripts.maintenance.compact_control_plane` | 原生库空闲块回收。与 `slim_metadata_db` 一样拒绝重建带用户视图的库，以免丢失归档入口 |

当前公共边界：`api` 已暴露行情、数据质量、因子、回测、策略研究、运维查询，以及组合草案、只读风险前数据核对、paper 账本一致性审计、paper 账户不可变净值快照、绑定服务端事实源的正式风险评估、短时人工确认和幂等 paper 执行批次。账本审计只读取既有订单、成交、执行批次、现金和持仓事实并报告差异，不自动修复。执行入口只消费确认记录，重新验证全部哈希并固定使用本地 PaperBrokerAdapter；当前无实盘入口，券商适配与统一订单状态机属于后续 P6。

## Schema 域

- `control_archive`：显式归档后保存主库专用文件清单和因子屏蔽 ID，物理布局见 [Schema 规划](schema-plan.md#控制面大表的两种物理布局)。
- `raw`：导入批次、原始行情、原始财务、原始公司行为、vendor snapshot。
- `market`：证券、交易日历、可信日线、复权因子、公司行为、另类数据、估值快照。证券名称做包含匹配，旧 DuckDB 名称索引由启动兼容升级移除；研究估值观察值通过批次标记与通用估值因子隔离。
- `fundamental`：财务报表和指标。
- `factor`：因子定义、运行、值、profile；profile 的证据资格独立于定义 PIT 状态，默认仅研究用途，核心池还要求明确的 `strategy_eligible` 资格。
- `strategy`：内置策略定义目录 `strategy_definition`（主库，配置型定义，非运行产物）+ 回测运行、成交、净值、持仓、绩效，以及训练产物关联（后 6 张表在独立研究库）；另含外部连接器观测快照 `external_observation`（研究库，**永不被闸门读取**）。被回测引用的训练产物由外键阻止删除，不静默置空血缘。
- `research`：目前只存在于温层 Parquet，**不在控制面**。`research.valuation_history` 是东财估值历史序列，全部行 `pit_verified=false`，`pb_mrq` 按报告期末切换、最多前视 120 天因而不可作为可交易证据。判定标准与现有表清单见 `aiDoc/modules/schema-plan.md` §17。
- `portfolio`：组合计划和目标；旧主库的可选风格风险 JSON 与目标分数定点列由兼容桥补齐，旧值保留空值。
- `risk`：旧版风控检查，以及绑定 plan/account/equity/readiness/ADV/policy 哈希的正式风险评估和逐订单规则结果。
- `trade`：本地模拟推演账户、订单、成交、持仓，append-only 的账户净值快照与逐持仓估值组件，短时人工确认记录，以及 approval 唯一绑定的原子执行批次。
- `positions`（独立 SQLite `backend/data/positions.db`）：手工记账的真实持仓账本（`position_book`/`position_trade`）；持仓与盈亏由流水重放推导，估值价格取 DuckDB `market` 可信层。
- `lake`：内容与不可变血缘共同寻址的数据集 release、父版本、checksum、质量状态和每个 dataset 的 active 指针。
- `system`（业务模块名，物理 schema 为 `metadata`）：任务日志（`job_log`）、质量问题、数据源配置；`daily_sync`、`factor_pipeline`、`factor_batch_profiler` 和 `daily_loop` 每次运行均留下 running → success/failed/partial 记录，新 running 必须绑定进程租约，孤儿 running 只按 OS 锁证据收敛。

## 同步规则

智能体第一阶段（2026-11-19）：`database/agent_base.py` / `agent_session.py` 与 `models/agent.py` 定义独立 SQLite `agent.db`，`repositories/agent.py` 负责有界会话与记忆的读写和 CAS，`services/agent_state.py` 负责短事务，`services/agent.py` 保存/恢复对话和确认检查点。`deepseek.py` 仅模型传输，`agent_tools.py` 适配既有 service。前端 `/agent` 可恢复会话和显式管理记忆。写执行默认关闭；完整范围以[整体计划](../plans/20261119-1049-agent-overall-plan-and-sqlite.md)为准。

研究分支由 `AgentService.fork` 从已保存公开消息构建，`agent_context.py` 为查询和规划按完整用户轮次选取最近上下文。前端 `AgentPage.vue` 提供分支操作、来源跳转和窗口提示，`agentWorkspace.ts` 管理当前浏览器会话内的分支草稿。

智能体第四阶段：services/agent_read_recovery.py承接执行器的只读CAS重试钩子；services/agent_plan_recovery.py提供原确认受控核验；services/agent_recovery.py与repositories/agent_recovery.py负责有限错误分类、精确任务/产物查询和首次研究落库身份绑定。前端AgentRecoveryEvidence.vue展示失败与已有产物，核验不重放。见[阶段四决定](../plans/20261119-1448-agent-recovery-and-evidence.md)。

第二阶段：`schemas/agent_planning.py` 定义意图/步骤/有限绑定/批准合同，`services/agent_planning.py` 只生成与校验计划，`AgentService.plan/decide_plan` 负责版本/哈希/CAS。`AgentPlanPanel.vue` 与 `agentWorkspace.ts` 接入补问、审阅、批准/拒绝和恢复；批准不创建任务。计划存原会话 JSON，无新增表，见[阶段2决定](../plans/20261119-1405-agent-reviewable-plans.md)。

第三阶段：`schemas/agent_execution.py`定义执行检查点；`services/agent_execution.py`与`agent_execution_contract.py`负责DAG推进、规范身份、摘要、逐项确认和原任务观察，`agent_permissions.py`重检持久授权。`AgentTools`及运维共享执行入口均校验智能体任务，旧独立预览不能确认。`executions`仍存原会话JSON，无新表。阶段4恢复钩子已预留，见[阶段3决定](../plans/20261119-1457-agent-permissions-and-execution.md)。

第五阶段：`services/agent_result_evidence.py`按结果形状抽取有界标量事实与限制（`result_evidence`）并生成执行观察上下文（`execution_context`）；`agent_tools.task_for_action`在身份核验后读原服务结果写入`observation`，`agent_execution_contract.result_summary`并入`evidence`，非success回测判blocked。前端`agentEvidence.ts`与`AgentResultEvidence.vue`展示事实/缺失/推断与原页面详情入口，`goal_verified`恒为false。无新库新表，见[阶段5决定](../plans/20261120-0748-agent-result-evidence-and-full-flow.md)。

- 新增/改动 schema 域：更新 `aiDoc/modules/schema-plan.md`。
- 新增 API：更新 `README.md` 核心 API 面。
- 新增模块或改变职责：更新本文件和对应模块的 `AGENTS.md`（根 `AGENTS.md` 只保留跨模块规则，不再维护仓库概览清单）。
