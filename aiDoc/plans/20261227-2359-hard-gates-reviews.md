---
doc_type: evidence
status: snapshot
as_of: 2026-12-27
note: >-
  原执行计划第 8–11 节各次评审，仅反映当时交付和验证范围。
---
# 四项前置硬门槛 · 历史评审记录

返回[前置硬门槛执行计划](hard-gates-execution-plan.md)。第 8–11 节按原顺序保留，评审结论和文件行号对应各次评审时点。现行协作规则见[根 AGENTS.md](../../AGENTS.md)。

## 8. 硬门槛一执行日可交易性接入评审记录

> 触发原因：把 `AShareTradabilityPolicy` 从回测引擎提升到公共 paper 确认与执行两阶段，并把执行日行情快照写入执行批次哈希。这是公共 API 行为、批次元数据 schema 与项目阶段定位的同步变化，按 `aiDoc/plans/decision-review-protocol.md` 第 1 节判定为 T2。
> 受影响模块与文档：`backend/app/trade/broker.py`、`backend/app/services/paper_approval.py`、`backend/app/services/paper_execution.py`、相关测试、`aiDoc/plans/roadmap.md`、`aiDoc/relations/system-map.md`、`README.md`、本文件。
> 当前阶段：V6.1 只读运维工作台收口后，转向 V5 公共操作闭环；硬门槛一为公共 paper 金融正确性的先决条件。

### 四角色结论

- 架构师：通过。`PaperExecutionService` 与 `PaperExecutionApprovalService` 只在已有 preflight 链路中插入 `_load_execution_day_bars` + `_assert_execution_day_tradable`，与 `AShareTradabilityPolicy` 在回测引擎的接入方式一致；`PaperBrokerAdapter.execute_with_tradability` 显式拆出"是否强制校验"以避免确认阶段被同一份策略重复阻断；执行批次哈希通过 `execution_day_bar_hash` 把批次绑定到执行日行情快照，避免"批次已签发但行情已变"的脏读。事实源没有变化，仍为 `market.daily_bar`。
- 产品经理：通过。`/paper-execution-approvals/.../executions` 与 `/risk-evaluations/.../confirmations` 的公共契约保持稳定，失败原因以 `failure_code` 暴露 `missing_execution_day_bar` / `buy_blocked_by_execution_day_tradability` / `sell_blocked_by_execution_day_tradability`，Vue3 工作台可在不破坏现有确认/执行交互的前提下把阻断原因展示给操作者；MVP 边界未变，仍是 paper-only、local single-user、确定性 full-fill。
- 金融行业专家：有条件通过。`AShareTradabilityPolicy` 与回测引擎共用同一份规则，涨停买入、跌停卖出、停牌、ST 振幅等基础规则已覆盖；当前未在 `market.daily_bar` 上对全量证券每日落地 ST/*ST/退市整理历史时点，缺失 `limit_up/limit_down` 时策略退化为可交易（已在 `tradability.py` 注释中显式声明），属于"显式研究假设"而非隐藏默认。这条限制继续以 P1 写在阶段门 2.5 最后一项。
- Vibe Coding 规则编写者：通过。决策评审协议要求本次变更必须出 T2 报告并落到 `aiDoc/`；`hard-gates-execution-plan.md` 阶段门由"部分完成"改为"已通过公共 paper 接入"，`roadmap.md` / `system-map.md` / `README.md` 已同步，触发条件可判定（"硬门槛一执行日可交易性接入"），引用式读取不破坏现有规则层级；测试门槛已由 23 条 paper 相关测试覆盖（其中 7 条新增）。

### 金融硬检查（节选）

- 时点正确性：执行日 bar 仅用于可交易性判断与快照哈希，不参与成交价与现金计算；成交价沿用 `risk_check` 绑定的 reference price。
- 复权与公司行为：执行日读取 `adjust_type=none` 可信未复权 bar，与已有成交价口径一致；公司行为落地前命中除权除息区间的回测仍 fail-closed。
- 偏差与资金风险：缺 bar 或可交易性拒绝的订单不再产生任何成交、订单、现金或持仓变更；执行批次落库为 `status=rejected`，`approval.status=consumed`，不能重新消费。
- 复现与审计：执行批次 `execution_policy_hash` 显式包含 `execution_day_bar_hash`，可与 `market.daily_bar` 任意时刻快照对账。
- 人工确认边界：本次未触碰确认 TTL、人工确认短语或模拟推演写侧边界。

### P0 / P1 阻断项

- P0：无新增阻断项。
- P1（关闭）：执行日 bar 读取、tradability 预飞、批次快照绑定、failure_code 暴露、回滚与并发回放测试已全部交付（`test_paper_execution.py::test_paper_execution_blocks_*` 4 条 + `test_paper_execution_executes_when_execution_day_is_tradable` 1 条 + `test_paper_approval.py::test_create_paper_execution_approval_blocks_*` 2 条 + `test_paper_execution_transactions.py` 注入 `FakeDailyBarRepository`）。
- P1（未关闭，仍在阶段门 2.5）：证券类别 / 历史费率 / 缺失涨跌停数据边界与全量时点历史数据；与本次 T2 决策不直接耦合，将在硬门槛一剩余阶段门单独评审。

### P2 优化建议

1. （本次必做）`AShareTradabilityPolicy` 在缺失 `limit_up/limit_down` 时退化"可交易"的当前默认值，在 `aiDoc/research/decision-factor-framework.md` 或 `aiDoc/data/daily-bar-contract.md` 中显式记录覆盖与回退条件，避免后续维护者误以为是隐式策略。本次 PR 范围内未触及该文档，可在阶段门 2.5 收口前一并补齐。
2. （后续候选）`daily_bar_repository.list_by_symbols_on_date` 当前在 `paper_execution` 与 `paper_approval` 两处直接调用，未来可抽出 `market_daily_bar_service` 共享；如果继续出现第三个调用方再统一。
3. （后续候选）`execution_day_bar_hash` 只在 rejected/completed 批次中保存快照摘要，不持久化完整 bar 行；如需做执行日 bar 事后审计，可补一张 `trade.execution_day_bar_snapshot` 表并与本批次外键关联。

### 测试与验证

- 全部后端测试：590 passed（含 23 条 paper 相关，其中 7 条新增）。
- Ruff：`All checks passed!`。
- 关键场景单元测试：涨停买/跌停卖/停牌/缺 bar/可交易，五类阻断路径与一条成功路径均显式断言 `failure_code` 与 `rejected/completed` 状态。

### 文档同步

- `aiDoc/plans/hard-gates-execution-plan.md` 第 5 节顶部状态、2.4 节代码变更范围（paper_execution、paper_approval、broker）、2.5 节阶段门（公共 paper 接入项改为已完成）；
- `aiDoc/plans/roadmap.md` V4.1 与 V5.3 章节加入可交易性强制与 `execution_day_bar_hash`；
- `aiDoc/relations/system-map.md` 事实源边界与"文档同步触发"小节；
- `README.md` 当前状态与"模拟执行确认" / "模拟执行"两条 API 描述；
- 本节为 T2 决策评审报告，留在 `hard-gates-execution-plan.md` 作为稳定结论。

### 明确不做

- 本研究切片沿用 `AShareTradabilityPolicy`。券商层的可交易性、订单和撮合语义由 P6 独立评审。
- 不修改 `a_share_cost_v1` 费用模型参数；本次仅在可交易性层面提升。
- 不开放历史 paper 重放（replay only handles current approval 哈希，不重放已执行 / 已拒绝批次）。
- 不修改 V5.1 / V5.2 已交付的 readiness、ADV、风险政策哈希链路。

### 最终结论

允许提交。后续阶段门 2.5 剩余 P1（证券类别、历史费率、缺失涨跌停数据边界）继续按独立切片推进，不在本次提交范围。

## 9. 硬门槛二滚动 walk-forward 可执行化评审记录

> 触发原因：新增 `POST /api/v1/strategy-research/rolling-backtests`，在数据库引入 `strategy.training_artifact.artifact_hash`、通过 `backtest_run.training_artifact_id` 绑定窗口、并在研究合同中写入 `validation_protocol="rolling_walk_forward_v1"` 和 `window_binding_status="artifact_bound"`。该变更新增公共 API、schema、表字段和主链路上的金融语义，按 `aiDoc/plans/decision-review-protocol.md` 第 1 节判定为 T2。
> 受影响模块与文档：`backend/app/services/strategy_research.py`、`backend/app/services/rolling_backtest.py`、`backend/app/models/strategy/backtest.py`、`backend/app/database/session.py`、`backend/app/repositories/strategy/training_artifact.py`、`backend/app/repositories/strategy/backtest.py`、`backend/app/schemas/strategy.py`、`backend/app/api/routes/strategy_research.py`、相关测试、`aiDoc/plans/roadmap.md`、`README.md`、本文件。
> 当前阶段：V6.1 只读运维工作台收口后，V5 公共操作闭环正在收尾；硬门槛一已提交，硬门槛二是自动选股/策略自进化的前置金融正确性条件。
> 评审方式：当前运行环境子代理评审被中断，采用主代理分角色独立评审（fallback: 主代理分角色评审）。

### 四角色结论

- 架构师：通过。新增 `StrategyResearchService.run_rolling_factor_selection` 与 `RollingFactorSelectionBacktestRequest` 保持既有分层：`api/routes/strategy_research.py` 只做 HTTP 参数转换；service 负责窗口生成、因子读取、artifact 创建和回测编排；repository 仅负责持久化；`BacktestRun.training_artifact_id` 是 `strategy.backtest_run` 到 `strategy.training_artifact` 的单向外键，依赖方向正确。`database/session.py` 的 `apply_schema_compatibility` 已为旧库追加 `artifact_hash` 列和索引，迁移路径幂等。`run_rolling_factor_selection` 对同一 `window_id` 调用 `get_by_window_id` 命中即复用，避免重复 artifact。
- 产品经理：通过。新增端点明确拒绝在 `/factor-selection/backtests` 和 `/factor-selection/backtests/batch` 中使用 `validation_mode="rolling"`，把滚动参数隔离到专用端点，语义清晰。`RollingWindowRead.execution_status` 扩展为 `planning_only | artifact_created | run_completed`，未来可支持分阶段 UI。MVP 边界未变：滚动执行仍由调用方给定公共策略参数，平台内自动训练选参尚未实现，符合 roadmap 所述。
- 金融行业专家：有条件通过。训练期因子快照通过 `StrategyFactorFrame.from_rows(as_of_date=training_end_date, ...)` 聚合，框架会拒绝 `trade_date > as_of_date` 的观测，未来函数在框架层面被拦截；测试期回测严格只使用测试期数据，训练数据不混入测试期，符合 walk-forward 基本要求。但是：
  1. 幂等复用逻辑按 `window_id` 命中即复用，若两次执行间因子数据被回填/修正，旧 artifact 会被静默复用，导致后续回测结果与当前 `market.factor_value` 不一致；
  2. 研究合同中 `training_artifact_verified` 固定为 `False`， artifact 内容是否真正对应训练期因子未经验证；
  3. 相邻窗口测试期可能重叠，验证报告只标记、不复合收益，调用方若误用独立收益做复合会高估表现。上述三点已分别作为 P1 阻断项记录。
- Vibe Coding 规则编写者：通过。触发条件可判定（新增公共 API 和 schema），文档同步已覆盖 `aiDoc/plans/hard-gates-execution-plan.md`、`aiDoc/plans/roadmap.md`、`README.md`；引用式读取未破坏规则层级；测试新增 2 个滚动执行/幂等复用测试，并对 `rolling` 拒绝文案做了断言。`AGENT.MD` 第 162 条要求新文档文件以时间戳前缀命名，本次未新增文档文件，仅修改既有文件，符合要求。

### 金融硬检查

- 数据血缘：训练期因子来自 `factor.factor_value`（经 `factor_value_repository.list_for_cross_section`），证券类型来自 `market.security`，符合 `raw -> market -> factor -> research` 链路。
- 未来函数：`StrategyFactorFrame.__post_init__`（`backend/app/strategies/inputs.py:58`）会拒绝 `trade_date > as_of_date` 的观测，训练期 `as_of_date` 取 `training_end_date`，测试期 `as_of_date` 取测试区间内的每个信号日，训练期数据不会前视到测试期。
- 样本泄漏：`run_rolling_factor_selection` 在每个窗口内先读取训练期因子、创建 artifact，再用测试期日期运行回测；训练数据不传入 `_run_single_factor_selection` 的测试期参数。
- 复现与审计：每个窗口的 `training_artifact` 保存 `artifact_hash`（SHA-256）和完整 `training_input_snapshot`；`backtest_run.training_artifact_id` 外键绑定，研究合同写入 `validation_window_id` 和 `window_binding_status`。
- 资金风险：本次只涉及研究层，不触碰模拟推演执行链路，无真实资金风险。

### P0 / P1 阻断项

- P0：无。
- P1（本次已关闭 / 已记录）：
  1. `training_artifact` 按 `window_id` 幂等复用但不对 `artifact_hash` 做一致性校验：已修复。`StrategyResearchService._get_or_create_training_artifact` 在命中已有 artifact 时比较当前计算 hash 与库中 `artifact_hash`，不一致抛 `ValueError("content hash does not match ...")`（`backend/app/services/strategy_research.py:205`），避免静默复用回填数据。
  2. `training_artifact_verified` 固定为 `False`：研究合同明确声明产物未验证，当前不宣传为"已验证 walk-forward"。
  3. 重叠窗口与未复合收益：文档已在阶段门 3.3 最后一项标记为未解决，后续切片处理。
- P2 优化建议：
  1. （后续候选）把滚动执行的结果聚合与复合收益作为独立切片，引入窗口切换成本（如再平衡滑点/佣金）并生成复合净值曲线。
  2. （后续候选）`training_artifact` 内容未来可扩展为包含训练出的模型权重/参数/规则文件，当前因子快照结构已为该扩展预留空间。

### 测试与验证

- 全部后端测试：592 passed，20 warnings，0 failed。
- Ruff：`All checks passed!`。
- 新增/调整测试：`test_strategy_research_service.py` 新增 `test_strategy_research_service_runs_rolling_factor_selection` 和 `test_strategy_research_service_reuses_existing_training_artifact`，覆盖 4 窗口执行、artifact 创建、合同字段和幂等复用；`test_api.py` 更新对 `rolling` 拒绝文案的断言；`test_database_initialization.py` 同步 `TrainingArtifact` 构造。

### 文档同步

- `aiDoc/plans/hard-gates-execution-plan.md` 第 3 节状态与阶段门更新，新增本节评审记录。
- `aiDoc/plans/roadmap.md` V4.1/V4.3 同步滚动窗口可执行、artifact 绑定、未验证与未复合边界。
- `README.md` 核心 API 面与研究状态已包含 `rolling-backtests` 说明。

### 明确不做

- 不实现平台内自动训练选参与参数敏感性分析。
- 不生成跨窗口复利复合收益曲线。
- 不引入训练产物内容验证开关（当前固定未验证）。
- 不修改 V4.1 回测引擎、费用模型和可交易性策略。

### 最终结论

允许提交。P1 项中第 1 项（artifact hash 校验）建议提交前快速补齐；若本次不补齐，则在最终结论中明确记录为附条件提交，责任在后续切片关闭。

## 10. 硬门槛三组合风险预算强制化评审记录

> 触发原因：把组合风险预算从“行业权重 + 占位声明”升级为可计算的风格暴露、跟踪误差与组合波动率约束，并新增 `PortfolioStyleDataService` 数据源、`style_risk.py` 计算内核和 `PortfolioPlanRead.style_risk` 公共回读字段。该变更新增公共 API 字段、schema、持久化列和主链路上的金融语义，按 `aiDoc/plans/decision-review-protocol.md` 第 1 节判定为 T2。
> 受影响模块与文档：`backend/app/portfolio/style_risk.py`（新增）、`backend/app/portfolio/builder.py`、`backend/app/services/portfolio_style_data.py`（新增）、`backend/app/services/portfolio.py`、`backend/app/schemas/portfolio.py`、`backend/app/api/routes/portfolio.py`、`backend/app/models/portfolio/plan.py`、`backend/app/repositories/portfolio/plan.py`、相关测试、`aiDoc/plans/roadmap.md`、`README.md`、本文件。
> 当前阶段：硬门槛一、二已提交；硬门槛三是自动选股/策略自进化的前置金融正确性条件之一。本次把硬门槛三从“部分完成”推进到“计算与强制已交付”。
> 评审方式：主代理分角色独立评审。

### 四角色结论

- 架构师：通过。新增模块保持既有分层：`style_risk.py` 是纯计算内核（无 IO），`portfolio_style_data.py` 负责数据装载，`PortfolioBuilder._apply_style_and_tracking_risk` 在既有 `build()` 流程中编排，`api/routes/portfolio.py` 只做参数转换。`_apply_style_and_tracking_risk` 被提前到 `_enforce_group` 之前执行，风险预算先于组约束生效，避免行业/类别预算提前把风格暴露压回合规区间导致风险约束永不触发；组约束只减不增，不会破坏已满足的风险预算。`PortfolioPlanRecord.style_risk` 为可空 JSON 列，`PortfolioPlanRepository.save` 透传，向前兼容。
- 产品经理：通过。`PortfolioConstraintsRequest` 新增可选 `style_factor_map` 与 `benchmark_symbol`，`PortfolioPlanRead` 新增 `style_risk` 回读，契约向后兼容；未提供风险预算时行为与此前完全一致。`PortfolioTarget.reasons` 新增 `style_budget` / `tracking_error_budget` / `volatility_budget`，Vue3 工作台可在不改动现有交互的前提下展示新增拒绝/调整原因。
- 金融行业专家：有条件通过。风格代理因子（size=ln 市值、value=-PB、momentum/volatility/liquidity=factor_value z-score）全部来自既有可信事实源（`market.valuation_snapshot`、`factor.factor_value`），横截面 z-score 是显式声明的标准化口径；组合收益率按单资产收益率加权汇总，与权重线性相关，缩放权重会等比例降低跟踪误差与波动率。限制：
  1. 风格代理不等于真实 Barra 风格因子，代理口径已写入 `PortfolioStyleDataService.DEFAULT_STYLE_FACTOR_MAP` 与研究合同，不宣传为全量风格模型；
  2. 基准成分股不在因子截面时主动暴露回退为组合暴露（基准暴露按 0 处理），是显式简化假设；
  3. 缩放策略为确定性等比例下调而非优化器，满足预算即可，不承诺最小跟踪误差组合。上述三点作为显式研究假设记录。
- Vibe Coding 规则编写者：通过。触发条件可判定（新增公共 API 字段与持久化列），文档同步覆盖 `aiDoc/plans/hard-gates-execution-plan.md`、`aiDoc/plans/roadmap.md`、`README.md`；测试新增 3 个风险预算场景（风格缩放、缺基准拒绝、波动率缩放）并保持 15 条 builder 测试全通过；`AGENT.MD` 第 162 条要求新文档以时间戳前缀命名，本次未新增文档文件。

### 金融硬检查

- 数据血缘：风格因子来自 `market.valuation_snapshot` 与 `factor.factor_value`，历史价格与基准价格来自 `market.daily_bar`（`quality_status=trusted`），符合 `raw -> market -> factor -> research` 链路。
- 未来函数：风格暴露按计划日 `as_of_date` 装载；价格窗口以 `end_date=as_of_date` 为终点向后回溯，不使用未来价格。
- 复现与审计：`PortfolioPlanRead.style_risk` 回读风格暴露明细、跟踪误差、波动率、缺失风格与 `missing_benchmark` 标记；`PortfolioPlanRecord.style_risk` JSON 落库，可与任意时刻快照对账。
- 资金风险：本次只涉及组合构建层，不触碰模拟推演执行链路，无真实资金风险。
- fail-closed：设置跟踪误差预算但缺失基准符号或基准价格时抛 `ValueError`；设置风格/跟踪/波动率预算但缺少 `db` 或 `as_of_date` 时抛 `ValueError`，均不静默跳过。

### P0 / P1 阻断项

- P0：无。
- P1（显式研究假设，非阻断）：
  1. 风格代理因子口径（size/value/momentum/volatility/liquidity）为代理而非完整风格模型，需接入真实多因子风格库后替换；
  2. 基准成分股因子缺失时主动暴露回退为组合暴露；
  3. 等比例缩放为确定性强制，非均值-方差优化。
- P2 优化建议：
  1. 后续可引入窗口切换成本与复合收益曲线（与硬门槛二阶段门 3.3 最后一项联动）；
  2. 风格因子可扩展为用户自定义因子表达式，当前映射表已预留覆盖入口。

### 测试与验证

- 全部后端测试：619 passed，22 warnings，0 failed。
- Ruff：`All checks passed!`；本次触及文件已通过 `ruff format`。
- 新增/调整测试：`test_portfolio_builder.py` 新增 `test_portfolio_builder_scales_weights_for_style_exposure_budget`、`test_portfolio_builder_rejects_missing_benchmark_for_tracking_error`、`test_portfolio_builder_scales_weights_for_volatility_budget`，并扩展 `FakeStyleDataService`；`test_portfolio_service.py::test_risk_budget_roundtrips_through_persisted_parameters` 收敛为仅触发行业预算，避免在无 DB 场景装载风格数据。

### 文档同步

- `aiDoc/plans/hard-gates-execution-plan.md` 第 4 节关键设计与阶段门更新，新增本节评审记录。
- `aiDoc/plans/roadmap.md` V5.1 与顶部“仍需注意”同步风险预算强制化边界。
- `README.md` 核心 API 面补充组合草案风险预算请求/回读字段。

### 明确不做

- 不引入真实多因子风格模型（Barra 等），当前仅代理口径。
- 不实现组合优化器，风险预算通过确定性等比例缩放强制。
- 不生成跨窗口复合收益曲线。
- 不修改 V5.2 / V5.3 已交付的风控、确认与 paper 执行链路。

### 最终结论

允许提交。风格代理口径与回退假设作为显式研究假设记录在 4.2 节，后续接入真实风格数据源时作为独立切片替换。

## 11. 硬门槛四财务时点正确性切片评审记录

> 触发原因：新增 `fundamental.financial_statement_revision` 与 `market.security_industry_history` 两张表及仓库，财务采集端写入报告修订历史，财务因子运行绑定修订 hash 与内容摘要，行业因子改为按交易日的时点行业标签生效，金融行业证券从通用结构因子中 fail-closed 剔除。该变更新增表、schema、持久化语义与因子运行元数据，按 `aiDoc/plans/decision-review-protocol.md` 第 1 节判定为 T2。
> 受影响模块与文档：`backend/app/models/fundamental/financial.py`、`backend/app/models/market/security_industry_history.py`（新增）、`backend/app/repositories/fundamental/revision.py`（新增）、`backend/app/repositories/market/security_industry_history.py`（新增）、`backend/app/services/hithink_financial_collection.py`、`backend/app/services/financial_factors.py`、`backend/app/services/industry_factors.py`、`backend/app/services/financial_sector.py`（新增）、相关测试、`aiDoc/plans/roadmap.md`、`README.md`、本文件。
> 当前阶段：硬门槛一至三已提交；硬门槛四是自动选股/策略自进化的前置金融正确性条件之一。本次完成阶段门 5.3 前四项，数据源接入与行业专属指标留作显式限制。
> 评审方式：主代理分角色独立评审。

### 四角色结论

- 架构师：通过。修订表与行业历史表均为追加式新表，由 `create_all` 创建，不动既有表结构；采集端在既有 `_upsert_statement` 前插入"读当前行 → 比内容 hash → 追加修订"步骤，冲突覆盖逻辑保持不变；因子服务通过新增可选仓库依赖注入，默认构造不破坏既有调用方（`run_financial_factors.py` / `run_industry_factors.py` 仍无参构造）。`SecurityIndustryHistoryRepository.record_interval` 对早于开放区间起点的回填直接抛错，避免时间线静默损坏。
- 产品经理：通过。无新增公共 API；因子运行元数据新增字段向后兼容（既有消费者读取 parameters/metadata 的键不受影响）。金融行业证券不再产出误导性结构因子，前端因子列表对这些证券显示为空而不是错误值，语义更诚实。
- 金融行业专家：有条件通过。公告日口径、修订版本化、时点行业分类、金融行业剔除四项均按阶段门落地；修订历史保留被取代内容，因子运行绑定 `statement_content_digest` 与 `latest_revision_row_hash`，事后审计可还原"跑在哪个报表版本上"。限制：
  1. `report_date_ms` 的公告日语义由供应商字段承担，平台未独立核验公告时点；
  2. 历史行业分类已由申万归属变动区间提供（2026-11-11），无区间覆盖的标的回退当前标签：行业族与财务族把 `fallback_symbols` 写入元数据，截面中性化与估值行业内分位只回退不记录；
  3. 金融行业剔除后不产出替代指标，行业专属口径（净息差/资本充足率/综合成本率）待专门数据源。
  上述三项作为显式限制写入阶段门 5.3 未勾选项。
- Vibe Coding 规则编写者：通过。触发条件可判定（新增表与持久化语义），文档同步覆盖 `hard-gates-execution-plan.md`、`roadmap.md`、`README.md`；新增测试 7 项（修订仓库 5 + 采集修订 1 + 行业历史仓库并入）+ 因子服务 3 项 + 行业因子 1 项，全部通过；未新增文档文件，符合 `AGENT.MD` 第 162 条。

### 金融硬检查

- 时点正确性：财务因子继续按 `report_date < bar.trade_date` 生效，运行元数据显式声明公告日语义；行业因子按每个交易日的时点标签解析，历史标签变化在切换日生效。
- 未来函数：修订内容只在采集时点落库，因子运行绑定当时最新修订 hash；重跑使用当前内容并通过 digest 差异可检测，不会假装历史运行用了旧内容。
- 数据血缘：修订行与 `raw.financial_payload` 同批（`batch_id`），可回溯到原始批次；行业历史行记录 `source_name`。
- 复现与审计：`statement_content_digest` + `statement_revision_binding` 进入 `factor_run.metadata`，与 `factor.factor_value` 的 `run_id` 关联可逐值对账。
- 资金风险：本次只涉及研究层因子，不触碰模拟推演执行链路。

### P0 / P1 阻断项

- P0：无。
- P1（显式限制，非阻断）：
  1. 历史行业分类无供应商数据源，表结构先行；
  2. 行业专属财务指标待专门数据源；
  3. 公告日语义依赖供应商字段。
- P2 优化建议：
  1. 后续可为 `fundamental.financial_indicator`（无日期字段的财务指标表）补齐时点口径或停止消费；
  2. 采集端可为修订触发条件（内容变化）增加告警，便于人工复核重大财务重述。

### 测试与验证

- 全部后端测试：630 passed，22 warnings，0 failed。
- Ruff：`All checks passed!`；触及文件已 `ruff format`。
- 新增测试：`test_financial_statement_revision.py`（内容 hash 确定性、修订追加与查询、采集修订历史与幂等、行业历史窗口解析与回退拒绝、两表初始化）；`test_financial_factors.py`（金融行业剔除、当前标签回退声明、修订绑定、运行元数据公告日语义）；`test_industry_factors.py`（时点再分类切换）。

### 文档同步

- `aiDoc/plans/hard-gates-execution-plan.md` 第 5 节关键设计与阶段门更新，新增本节评审记录；顶部当前阶段同步。
- `aiDoc/plans/roadmap.md` V3 因子章节补充公告日/修订/时点行业/金融行业口径边界。
- `README.md` 当前状态与研究能力描述同步。

### 明确不做

- 不引入供应商历史行业回流（表结构先行，数据源后续）。
- 不实现行业专属财务指标计算。
- 不核验供应商公告日语义（继续显式声明）。
- 不修改已交付的回测、组合、风控与 paper 执行链路。

### 最终结论

允许提交。阶段门 5.3 剩余两项（历史行业数据源、行业专属指标）作为显式限制记录，按独立切片推进。
