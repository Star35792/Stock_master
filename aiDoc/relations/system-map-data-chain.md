# 系统关系 · 主数据链路与事实源边界

返回[系统关系 Reference](system-map.md)。本分篇承载主数据链路与各事实源边界。

## 主数据链路

```text
外部来源
  -> raw
  -> market
  -> factor
  -> research/backtest
  -> portfolio/risk
  -> trade
  -> operations / frontend
```

[P6 规划](../plans/20261217-1454-quant-dimension-expansion-plan.md)将 trade 扩展为统一订单状态机，先验证本地撮合、幂等、回报对账与持久熔断，再评审可选券商适配。当前仅有模拟执行。未来实盘须独立存储分区与 API 授权，默认关闭，显式启用后逐笔人工确认。行情采集、研究产物、人工账本和智能体确认都不能代替交易授权。

## 事实源边界

- [沪深 300 全收益](../data/20261228-0310-csi300-total-return-contract.md)在既有市场快照表单独存收盘点位及逐日出处，历史账户完成后只读校验。
- [中证红利全收益](../data/20261229-2135-dividend-index-receipt.md) 从单份原始回执离线重建隔离市场投影，只对账已完成的研究账户，不在可信主库注册常规数据集。

- 2026-11-19 用户决定新增第四个库：SQLite `backend/data/agent.db`，仅保存智能体会话、计划检查点和用户显式记忆，独立 `AgentBase`。只保留有界工具摘要和来源 ID；业务任务状态和研究结果仍以原库为准。SQLite 与业务 DuckDB 无跨库原子事务；未知创建结果必须核查原任务，当前第一阶段保持阻断而不重放。整体范围和后续阶段见[整体计划](../plans/20261119-1049-agent-overall-plan-and-sqlite.md)。

- 智能体第四阶段的CAS尝试检查点与核验摘要仍只存agent.db；任务/研究/组合保持各自原事实源。确认ID精确核查不依赖最近任务列表，研究产物首次写入即绑定原确认及参数哈希；跨库半提交只展示原产物并阻断，不重放业务写入。权限执行仍默认关闭，详见[恢复证据决定](../plans/20261119-1448-agent-recovery-and-evidence.md)。
- 研究分支从 `agent.db` 的单次已提交公开会话快照取所选提问之前的文本，保存为新会话和来源引用。来源会话持有原计划、确认、工具记录和证据；分支内的用户输入是分支计划与技能资源的字面依据。模型使用按用户轮次裁剪的上下文，聊天界面读取保存的公开消息。
- 第二阶段计划与批准存入既有会话 JSON，不新增表。`agent_planning.py` 校验白名单/参数/输入来源/DAG/有限绑定；`AgentService.plan/decide_plan` 负责版本冻结、失效和CAS。生成和批准不调用业务服务，批准不授予写权限。参见[阶段2决定](../plans/20261119-1405-agent-reviewable-plans.md)。
- 第三阶段`agent_execution.py`在原会话JSON保存有界执行检查点，`agent_permissions.py`在执行适配器和后台重检持久授权；每次I/O前CAS claim，解锁调用后重读合并。写提案绑定计划/步骤/参数/预检/代码/期限，批准与逐项写确认分开，默认写关闭。原任务与研究结果仍由原库承载；未知结果不重放，见[阶段3决定](../plans/20261119-1457-agent-permissions-and-execution.md)。

- 主 DuckDB（`backend/data/stock_master.duckdb`）保存市场、因子、组合、风控、模拟推演与业务控制面事实；独立研究 DuckDB 保存策略产物，两个 SQLite 分别保存手工持仓账本和智能体状态，本地 Parquet 保存温层历史及 curated 数据集。四库与 `warm/` 物理上都在 `backend/data/`：`settings` 里的 `data/...` 默认值是相对当前工作目录解析的，因此任务必须从 `backend/` 启动；从仓库根运行会另建一套 `data/` 与另一把同名写锁文件，两把锁互不相识。回测与因子研究的**读**路径可以直接读温层 Parquet（`research_read_source=warm`），**写路径始终只走 ORM**；温层连接不 ATTACH 控制面文件（`attach_control=False`），公司行为与交易日历仍从 ORM 读。
- [控制面大表归档](trusted-daily-data-center.md#控制面大表归档)将主库的因子值与证券状态历史存入 `backend/data/control_parquet/`。原名视图合并历史和增量，主库保留事务写入、索引、清单、屏蔽 ID 与审计。文件随主库绑定，不能当成可删缓存。温层联读使用逻辑视图，固定 tag 的纯 Parquet 研究读取继续只用自己的 release 链。
- 本地单份保留指各项必要事实只有一份权威数据，不再默认生成整库备份。`curated/prices_qfq` 发布只在切换期间暂存旧目录，成功后删除；失败构建和旧暂存定期清理。`warm/exported` 的有效父链、增量层、active 与审计引用仍是事实组成部分，清理时必须按引用关系而非目录年龄判定。
- 历史补齐用的 `_rebuild_curated_qfq_supplement.py` 同样在行数校验后通过共用切换逻辑发布，成功后不保留 `prices_qfq.prev-*` 副本。
- `price_value_screens/` 只保留最新全量研究报告和对应的冻结 cohort；旧 `price_value_screen` 任务日志保留日期、状态、数量与 `snapshot_hash` 等摘要，并移除已清理文件的路径引用。报告与 cohort 的当前引用先落库，再清理旧文件。用户已接受旧全量报告无法精确回看的取舍。
- 温层 Parquet 除 curated 数据集外还承载**研究层表**：只存在于 Parquet、无 ORM 模型、无 Alembic 迁移、不出现在控制面 `information_schema`。当前有一张：`research.valuation_history`（东财估值历史序列，全部行 `pit_verified=false`，只用于研究口径）。判定标准见 `aiDoc/modules/schema-plan.md` §17，字段级 PIT 判定与偏差登记见 `aiDoc/data/20261026-valuation-history-backfill.md`。研究层表不得被 `market` 层的通用读取器拾取。
- 手工记账的真实持仓账本存独立 SQLite `backend/data/positions.db`（`positions` 域，2026-10-23 决策，见 [ADR](20261023-1925-position-ledger-sqlite.md)）；账本持仓的估值价格仍取 DuckDB `market` 可信层，持仓与盈亏由流水重放推导、不落库。
- strategy 回测产物（`backtest_run`、`backtest_trade`、`backtest_equity`、`backtest_position`、`backtest_performance`、`training_artifact`，以及外部连接器观测快照 `external_observation`，共 7 表）自 2026-10-24 起存独立 `backend/data/research.duckdb`：研究脚本持 `backend/data/research_write.lock` 写产物，API/维护进程写主库，两域不再竞争同一把文件级写锁（见 [ADR](20261024-1427-research-database-split.md)）；行情/因子/日历读路径不变。维护/研究脚本写任一库前走 `app/utils/duckdb_write_lock.py` 对应域锁。
- `raw` 保存来源、批次、原始 payload 和异常数据。
- [股本归档核对](../research/20261228-1745-archived-shares.md)由采集侧校验原件与温层日线，内存中只交付目标证券的研究观察和回执。附加输出与已发布基线分列，不写 `market`、温层或账户。[已发布字段核对](../research/20261228-1939-stock-publication-gaps.md)单独读取指定温层版本，不打开主库，不作交易日完整性判断。
- [五分钟归档检查](../research/20261228-1816-intraday-impact.md)仅以日汇总对账。分组均价、[十五日波动带](../research/20261228-2002-intraday-noise.md)和[价量相关性](../research/20261228-1845-intraday-correlation.md)都与原始分时数据隔离，等待获准的可信分钟行情。
- HiThink API 的 14 日回看及公司行为 dump 重跑只追加同源同键的新内容版本；相同内容只留一份 raw 行，批次仍记录本轮观测和跳过数量。`market.daily_bar` 对值与选中 raw ID 均未变化的行不重写，避免重复同步持续制造主库空闲块。历史重复行尚未按此规则回收。
- `market` 是可信消费层。
- `factor` 保存可复现的因子定义、运行和值。
- `strategy` 保存回测运行、成交、净值、持仓和绩效。
- `portfolio` 保存不可执行草案，`risk` 保存绑定服务端事实的评估，`trade` 保存短时确认和 approval 唯一绑定的 paper 执行批次。公共执行必须按 `plan -> equity/readiness -> risk evaluation -> approval -> execution batch` 单向消费，不能绕过确认直接调用旧纸盘内核。`trade` 在确认与执行两阶段都按 `market.daily_bar`（`adjust_type=none`）执行 `AShareTradabilityPolicy`；执行批次哈希显式包含 `execution_day_bar_hash`，把批次绑定到预演时的执行日行情快照
- `system` 是任务、质量与审计的业务模块名，相关 ORM 表实际位于 `metadata` schema（如 `metadata.job_log`）；文档中的 `system.*` 为历史逻辑域称呼，编写 SQL 时应使用物理表名。

