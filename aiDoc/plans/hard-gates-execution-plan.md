# 前置硬门槛执行计划

> 目标：在启动自动选股与策略自进化之前，完成四项金融正确性硬门槛。
> 执行顺序：A股真实交易成本与可交易性 → 滚动 walk-forward → 组合风险预算 → 财务时点正确性。
> 当前阶段：硬门槛一已经完成版本化费用模型、回测可交易性检查与公共 paper 接入执行日行情与可交易性检查；硬门槛二滚动窗口已可执行并绑定不可变训练产物；硬门槛三已完成行业、风格暴露、跟踪误差与组合波动率四类风险预算的计算与强制；硬门槛四已完成公告日生效、报告修订版本化、金融行业口径隔离与按时点查询/回退披露机制；历史行业分类已于 2026-11-11 由申万归属变动区间接入可信层，但供应商区间尚未做独立核验，仍按外部源默认不可靠处理，其他数据源缺口继续作为显式限制。

> 阅读历史评审时注意：[第 8–11 节](20261227-2359-hard-gates-reviews.md)中带日期的“尚未自动选参”“待拼接曲线”等为当时切片记录。当前专用滚动入口已支持可选训练窗选参与非重叠窗统计曲线拼接；`training_artifact_verified=false`、历史行业/ST/退市、公司行为事件会计与证据血缘缺口仍按 [路线图](roadmap.md) 和 [资格审计](../research/20261027-2122-strategy-readiness-audit.md) 保留，代码机制存在不等于硬门槛全部通过。文中历史评审记录所引用的 `AGENT.MD` 第 N 条是当时的行号；AI 协作规则真源现为根 `AGENTS.md`（分层嵌套，`AGENT.MD` 仅兼容入口）。

## 1. 总体原则

- 每项硬门槛必须有明确的版本化契约（versioned policy）。
- 回测和模拟盘必须使用同一套成本与可交易性模型。
- 所有变更必须通过回归测试，并更新研究合同。
- 不影响既有成功运行的历史结果；新增参数默认显式声明简化假设。

## 2. 硬门槛一：A股真实交易成本与可交易性

### 2.1 真实交易成本模型 `a_share_cost_v1`

研究 API 与回测服务默认保留 `linear_commission_v1`，只支持双边佣金和滑点。显式选择 `a_share_cost_v1` 可使用以下费用组件；公共 paper 确认和执行使用固定的该模型参数。所有费率都是显式研究假设，当前不按历史日期、交易所或证券类别推导真实费率。

| 费用项 | 当前 | 目标 | 说明 |
|---|---|---|---|
| 佣金 | 双边 `commission_rate` | 双边，含最低佣金 `min_commission` | 买入/卖出均可能触发最低佣金 |
| 印花税 | 无 | 卖出 `stamp_duty_rate = 0.0005` | 2023 年减半后税率 |
| 过户费 | 无 | 双向 `transfer_fee_rate` | 沪市按成交金额比例，深市可忽略或设 0 |
| 交易所规费 | 无 | 双向 `exchange_fee_rate` | 可合并到佣金中或单独列出 |
| 滑点 | `slippage_bps` | 保留 | 买入加价、卖出折价 |

费用模型版本化字段：

- `fee_model_version`: `a_share_cost_v1`
- `fee_model_name`: `a_share_cost`
- `fee_model_components`: `["commission", "min_commission", "stamp_duty", "transfer_fee", "slippage"]`
- `fee_model_limitations`: 明确声明未包含融资融券成本、大宗交易成本等

### 2.2 可交易性规则

A 股特殊交易约束：

1. **涨停不可买入**
   - 买入执行价 ≥ 涨停价时，订单不能成交。
   - 涨停价计算：普通股票为前收盘 × 1.10，ST/*ST 为前收盘 × 1.05。

2. **跌停不可卖出**
   - 卖出执行价 ≤ 跌停价时，订单不能成交。
   - 跌停价计算：普通股票为前收盘 × 0.90，ST/*ST 为前收盘 × 0.95。

3. **停牌日无行情**
   - 停牌证券当日无 `market.daily_bar`；`market.daily_bar.is_suspended` 在 market 层应恒为 `false`。
   - 停牌、ST、*ST、退市整理、未上市、已退市等状态由 `market.security_status_event` 记录。
   - 可信停牌证据完整时可按显式政策携价，但不可交易。通用日频因子回测当前使用 `daily_event_v4` / `reject_on_open_date_v1`，尚未接入该例外：持仓证券在自身开市日缺行情严格失败，不能仅从缺行推断停牌；闭市日可沿价。
   - 价格价值回测等要求连续 execution calendar 的策略必须允许停牌日无 bar，并在该日产生 `wait/suspended` 决策。

4. **ST/*ST 状态**
   - 由 `market.security_status_event` 记录每日 ST/*ST/退市整理状态。
   - 影响涨跌停幅度；选股 universe 构建时直接过滤。

5. **最小交易单位**
   -  already via `lot_size`，保留。

### 2.3 数据与 Schema 变更

已落地的字段与模型：

- `market.daily_bar` 新增字段：
  - `limit_up`: Decimal | None
  - `limit_down`: Decimal | None
  - `is_suspended`: bool（默认 false）
  - `special_treatment_status`: str | None（标记 ST/*ST 等状态，供后续扩展）
  - `pre_close`: Decimal（已有）
- `raw.daily_bar` 同步新增以上字段， market build 从候选 raw bar 透传。
- `market.security_status_event` 记录每日交易状态，区分真实停牌与数据缺失。
- 来源若携带停牌/状态信息，写入 `market.security_status_event`，不进入 `market.daily_bar`。
- `app/backtest/tradability.py` 提供 `AShareTradabilityPolicy`：
  - 停牌日不可买卖；
  - 开盘价 ≥ 涨停价时不可买入；
  - 开盘价 ≤ 跌停价时不可卖出；
  - 缺失 `limit_up`/`limit_down` 时退化为可交易（在费用模型 limitations 中声明）。

### 2.4 代码变更范围

1. `app/backtest/engine.py`
   - `DailyEventBacktestEngine.__init__` 接收 `fee_model` 对象，替代 `commission_rate` / `slippage_bps`。
   - 执行订单前检查涨停/跌停/停牌。
   - 卖出佣金计算加入印花税、过户费。

2. `app/trade/broker.py`
   - `PaperBrokerAdapter` 接收 `FeeModel` 与 `AShareTradabilityPolicy`，`execute` 默认在执行前调用可交易性检查；任一方向被 `limit_up/limit_down/is_suspended/special_treatment_status` 拒绝时抛 `_PaperExecutionBlocked`。
   - 新增 `execute_with_tradability(order, *, enforce_tradability)`，允许确认阶段以 `enforce_tradability=False` 重建订单摘要而不被同一份策略重复阻断；执行路径仍走默认 `execute`，强制执行可交易性。
   - `execute` 返回的 `BrokerFill.commission` 保存全部显式费用合计，当前未分别返回各费用项。

3. `app/services/backtest.py`
   - `DailyBacktestService.run` 支持新的费用参数。
   - 研究合同记录 `fee_model_version` 和全部费用参数。

4. `app/services/paper_execution.py`
   - `EXECUTION_POLICY` 升级到 `a_share_cost_v1` + `v3`，并显式记录 `tradability_policy: enforced_via_execution_day_market_daily_bar`。
   - 模拟盘执行使用与回测一致的费用模型。
   - `PaperExecutionService` 在 `_load_execution_day_bars` 中读取 `market.daily_bar`（adjust_type=`none`）的 `open/limit_up/limit_down/is_suspended/special_treatment_status`，并对每个 risk order 调用 `_assert_execution_day_tradable`（同 `AShareTradabilityPolicy`），任何 `missing_execution_day_bar`、`buy_blocked_by_execution_day_tradability` 或 `sell_blocked_by_execution_day_tradability` 都会以 `status=rejected` 落库并记录 `execution_day_bar_hash`。
   - `execution_policy_hash` 显式包含 `execution_day_bar_hash`，把执行批次绑定到该次预演时使用的执行日行情快照；任何后续修改都会让批次与快照失配，必须重新确认。
   - `BrokerOrderRequest` 在执行 preflight 时附带执行日 bar；`PaperBrokerAdapter.execute` 仍按回测语义强制执行 `AShareTradabilityPolicy`，与研究回测共用同一份可交易性规则。

5. `app/services/paper_approval.py`
   - `PaperExecutionApprovalService.create` 在构造订单批次前调用 `assert_execution_day_tradable`（同 `AShareTradabilityPolicy`），任一方向被禁止或缺失执行日 bar 都会以 `PaperApprovalConflict` 拒绝，不写入确认。
   - `build_paper_order_batch` 接受可选 `execution_day_bars`，并通过新增的 `PaperBrokerAdapter.execute_with_tradability(enforce_tradability=False)` 重新构造订单摘要；确认阶段不再依赖 `broker.execute` 的强校验，避免和预飞重复阻断。真正的执行路径仍走默认 `execute`，强制执行可交易性。
   - 确认阶段的 `risk_evaluation` 哈希、订单批次哈希、确认策略与执行日 bar 一起进入 `approval_hash`；任何执行日行情变化都会让已确认的 approval 与执行批次失配。

6. `app/schemas/strategy.py`
   - `FactorSelectionBacktestRequest` 等 schema 扩展费用字段。

7. 测试
   - `test_backtest_engine.py`: 涨停买入失败、跌停卖出失败、最低佣金、印花税。
   - `test_backtest_service.py`: 新费用模型参数持久化。
   - `test_paper_execution.py`: 模拟盘费用与回测一致；新增 5 个测试覆盖 `test_paper_execution_blocks_buy_at_execution_day_limit_up`、`test_paper_execution_blocks_sell_at_execution_day_limit_down`、`test_paper_execution_blocks_all_when_security_suspended_on_execution_day`、`test_paper_execution_blocks_when_no_execution_day_bar` 和 `test_paper_execution_executes_when_execution_day_is_tradable`。
   - `test_paper_approval.py`: 新增 2 个测试覆盖 `test_create_paper_execution_approval_blocks_buy_at_limit_up` 和 `test_create_paper_execution_approval_blocks_when_no_execution_day_bar`。
   - `test_paper_execution_transactions.py`: 集成路径上的回滚与并发回放测试已注入 `FakeDailyBarRepository` 提供可信未复权执行日 bar，确保测试断言的失败原因不再被新增的 tradability 预飞误吃。

### 2.5 阶段门

- [x] `a_share_cost_v1` 费用模型实现并通过单测（`test_backtest_fees.py`、`test_backtest_engine.py`）
- [x] 涨停/跌停/停牌可交易性检查实现并通过单测（`test_backtest_engine.py`）
- [x] 回测与模拟盘共用版本化费用组件；研究默认保留线性模型，paper 策略固定使用 `a_share_cost_v1`
- [x] 研究合同正确记录 `fee_model_version` 和全部费用参数
- [x] 公共 paper 接入执行日行情与可交易性检查：确认阶段由 `app/services/paper_approval.py::assert_execution_day_tradable` 预飞；执行阶段由 `app/services/paper_execution.py::_assert_execution_day_tradable` 强制，并以 `execution_day_bar_hash` 绑定执行批次快照
- [ ] 核验证券类别、历史费率和缺失涨跌停数据边界，完成完整金融正确性验收；组件测试通过不等于阶段门通过

## 3. 硬门槛二：滚动 walk-forward 验证

### 3.1 目标

把当前仅规划的滚动窗口升级为可执行、可持久化、可生成验证报告的流程。

### 3.2 关键设计

1. **训练产物不可变存储**
   - 每个训练窗口生成 `strategy.training_artifact`。
   - 当前保存训练期因子数据快照（`training_input_snapshot.factor_frame`），并写入 `artifact_hash`（SHA-256）。
   - 未来引入机器学习模型或因子权重优化时，产物可扩展为包含训练出的权重/参数/规则文件。
   - 按 `window_id` 幂等创建：同一窗口重复执行时复用已有 artifact。

2. **窗口到运行绑定**
   - 每个滚动窗口生成一个独立的 `strategy.backtest_run`。
   - `backtest_run.training_artifact_id` 外键绑定到本窗口的训练产物。
   - 研究合同记录 `validation_mode="rolling"`、`validation_protocol="rolling_walk_forward_v1"`、`validation_window_id` 和 `window_binding_status="artifact_bound"`。

3. **执行接口**
   - 新增 `POST /strategy-research/rolling-backtests`：给定滚动窗口规划与公共策略参数，逐个窗口创建 artifact 并执行回测。
   - `/strategy-research/factor-selection/backtests` 与 `/factor-selection/backtests/batch` 继续拒绝 `validation_mode="rolling"`，因为单个请求无法表达滚动窗口参数。

4. **验证报告增强**
   - `ResearchValidationReportService.build_report` 已支持按 `validation_window_id` 前缀聚合同一滚动序列的 runs；本次把 `validation_window_id` 固定为 `rolling:{exchange}:...` 格式，报告可直接复用现有聚合逻辑。
   - 复合收益曲线（考虑窗口切换成本）尚未实现，在阶段门中明确标记为 P1 后续项。

### 3.3 阶段门

- [x] 滚动窗口可执行并生成独立 backtest_run：`app/services/strategy_research.py::run_rolling_factor_selection` 已落地，`POST /strategy-research/rolling-backtests` 已开放
- [x] 训练产物进入不可变存储：`strategy.training_artifact` 表新增 `artifact_hash`，按 `window_id` 幂等创建，训练期因子快照完整落库
- [x] 验证报告自动聚合滚动序列：研究合同写入 `validation_window_id`，现有报告服务可直接按窗口 ID 聚合
- [ ] 重叠窗口只标记、不复合收益的问题解决或明确声明：当前每个窗口独立报告收益，未跨窗口复利复合；需要在验证报告中显式说明切换成本与未复合边界，后续作为 P1 增强

## 4. 硬门槛三：组合风险预算与风格暴露

### 4.1 目标

在组合构建阶段引入行业集中度、风格暴露、基准跟踪误差和组合波动率约束，并可计算、可强制、可审计。

### 4.2 关键设计

1. **风险预算对象**
   - `PortfolioRiskBudget`：最大行业权重、最大风格暴露、最大跟踪误差、最大组合波动率、benchmark。
   - 已落地为 `backend/app/portfolio/risk_budget.py` 中的不可变数据类。

2. **组合构建升级**
   - `PortfolioConstraints` 增加 `risk_budget: PortfolioRiskBudget | None`。
   - `PortfolioBuilder.build` 把 `max_industry_weight` 与 `risk_budget.max_industry_weight` 取较小值作为实际行业上限；权重被削减时 `PortfolioTarget.reasons` 记录 `industry_budget`。
   - 约束执行顺序：单标的上限（构造期）→ 风格暴露/跟踪误差/组合波动率（`_apply_style_and_tracking_risk`）→ 证券类型预算 → 行业预算 → 现金保留。风格风险预算先于组约束执行，避免组预算提前把暴露压回合规区间导致风险约束永远不触发。

3. **风格暴露代理因子**
   - `PortfolioStyleDataService`（`backend/app/services/portfolio_style_data.py`）从现有数据源构造风格代理：
     - `size`：`market.valuation_snapshot` 总市值的自然对数，横截面 z-score；
     - `value`：`-PB`，横截面 z-score；
     - `momentum` / `volatility` / `liquidity`：`factor.factor_value` 的 `momentum_20` / `volatility_20` / `liquidity_20`，横截面 z-score。
   - 风格因子映射可通过 `style_factor_map` 覆盖（默认见 `DEFAULT_STYLE_FACTOR_MAP`）。

4. **风格暴露计算与缩放**
   - `compute_style_exposures` 计算组合暴露 `Σ(w_i · f_i)`、基准暴露与主动暴露（active exposure）。当基准成分股不在因子截面中时，主动暴露回退为组合暴露，确保风格预算仍能约束绝对暴露。
   - `scale_style_exposures` 按 `max_active_exposure / max|active|` 等比例缩放全部权重；触发时 `PortfolioTarget.reasons` 记录 `style_budget`，缩放后的原因即使被后续组约束覆盖也保留，保证审计可追溯。

5. **跟踪误差与组合波动率**
   - 组合收益率按单资产收益率加权汇总（`Σ w_i · r_i`），与权重线性相关；跟踪误差为组合与基准日收益差的年化标准差，组合波动率为组合日收益的年化标准差（`_std` 使用 `Decimal.sqrt`，`compute_returns` 提供日收益序列）。
   - 超出 `max_tracking_error` / `max_portfolio_volatility` 时按预算等比例下调权重，并在 `reasons` 记录 `tracking_error_budget` / `volatility_budget`；缩放系数额外收紧（×0.9999999999 后量化到 1e-10）以吸收 `Decimal.sqrt` 的尾差，保证重算后严格落在预算内。
   - 跟踪误差预算要求基准符号存在且基准价格序列可得，缺失时 fail-closed 抛 `ValueError`，不会静默跳过。

6. **事前风控同源**
   - `BoundRiskEvaluationService.evaluate` 从 `plan.parameters` 读取保存的约束构造 `RiskLimits`，使 `PreTradeRiskEngine` 使用的 `max_symbol_weight` / `max_industry_weight` 与组合构建时实际生效的值一致。

7. **指数增强支持**
   - `PortfolioRiskBudget.benchmark` 参与风格主动暴露计算与跟踪误差强制；`PortfolioPlanRead.style_risk` 暴露风格暴露明细、跟踪误差、波动率、缺失风格与缺失基准标记；`PortfolioPlanRepository.save` 持久化 `plan.style_risk`。

### 4.3 阶段门

- [x] 组合构建支持行业风险预算约束（`PortfolioBuilder` 已读取 `risk_budget.max_industry_weight`）
- [x] 风险预算违反时有明确原因记录（`PortfolioTarget.reasons` 包含 `industry_budget`）
- [x] 事前风控使用同一套风险预算（`_risk_limits_from_plan` 从 `plan.parameters` 构造 `RiskLimits`）
- [x] 风格暴露、跟踪误差、组合波动率约束的计算与强制：`app/portfolio/style_risk.py` + `app/services/portfolio_style_data.py` 落地，`PortfolioBuilder._apply_style_and_tracking_risk` 强制执行，`PortfolioPlanRead.style_risk` 可回读

## 5. 硬门槛四：财务/基本面因子时点正确性

### 5.1 目标

所有基本面因子使用公告日或首次可得时间，而不是报告期结束日；报告修订可追溯；金融行业不套用通用结构比率；行业分类按时点生效。

### 5.2 关键设计

1. **公告日生效（已具备）**
   - `fundamental.financial_statement` 记录 `report_date`（源侧 `report_date_ms`，即公告日）与 `period_end`（报告期结束日）。
   - `FinancialFactorsService._write_factor_values` 与 `ValuationFactorsService` 均按 `report_date < bar.trade_date` 生效；因子运行参数写入 `availability_policy="announcement_date_before_trade_date"`，元数据写入 `report_date_semantics="source_provided_announcement_date"`，显式声明公告日口径来自供应商字段而非平台推导。

2. **报告修订版本化**
   - 新增 `fundamental.financial_statement_revision`：与 `financial_statement` 同键（symbol/statement_type/period/fiscal_year/fiscal_period），按 `revision_no` 单调递增，保存每次内容变化的完整快照（`report_date`/`period_end`/`currency`/`metrics`/`row_hash`/`batch_id`）。
   - `HithinkFinancialCollectionService._upsert_statement` 写入前比较内容 hash：相同内容幂等跳过；内容变化（修正披露、更正公告、公告日变化）先追加修订再覆盖当前行，被取代的内容留在前一修订中可查。
   - `FinancialStatementRevisionRepository.latest_by_key` 提供每键最新修订；`FinancialFactorsService` 在运行元数据写入 `statement_content_digest`（本次消费的报表内容摘要）与 `statement_revision_binding`（键→最新修订 hash），事后可核对"这次因子跑在哪个报表版本上"。

3. **金融行业独立口径**
   - 新增 `app/services/financial_sector.py`：金融行业（银行/保险/证券/券商/期货/金融/信托）证券不再套用通用结构比率（资产负债率、流动比率、利息保障倍数、应计比率、毛利率、营运利润率、ROIC 等），改为 fail-closed 跳过并在运行元数据记录 `financial_sector_policy`（版本、被跳过因子清单、被跳过证券、限制说明）。
   - ROE/ROA、增长率、CAGR、稳定性类因子对金融发行者仍计算（报表确有对应科目）。
   - 行业专属指标（净息差、资本充足率、综合成本率等）需要专门数据源，作为显式限制声明，不用通用因子代理。

4. **历史行业分类（时点）**
   - 新增 `market.security_industry_history`：`(symbol, industry, effective_from, effective_to)`，`effective_to` 为 NULL 表示开放区间；`record_interval` 在写入新区间时关闭此前的开放区间，并拒绝早于开放区间起点的回填。
   - `SecurityIndustryHistoryRepository.industries_as_of` 按交易日解析生效标签；重叠区间取 `effective_from` 最新者，避免数据缺陷静默丢行。
   - `IndustryFactorService` 按每个交易日的时点标签计算机械动量/宽度/成交额占比变化；无历史时回退当前标签，并在运行元数据记录 `industry_classification.policy`（`pit_history` 或 `pit_history_with_current_label_fallback`）与回退证券清单，不静默混用。

### 5.3 阶段门

- [x] 所有财务因子能追溯到公告日：`report_date < trade_date` 生效 + 运行元数据显式声明公告日语义
- [x] 报告修订版本化：`financial_statement_revision` 表、采集端修订写入、因子运行绑定修订 hash 与内容摘要
- [x] 金融行业使用独立口径：通用结构比率 fail-closed 跳过并显式记录；行业专属指标限制已声明
- [x] 历史行业分类可用：`security_industry_history` 表与仓库落地，行业因子按 as-of 生效，回退显式记录
- [x] 历史行业分类数据源接入：2026-11-11 起由申万归属变动表写入真实生效区间（`app/services/industry_history_collection.py`，source `sw_industry_history`），无区间覆盖的标的仍显式回退当前标签；见 [行业时点事实落地](../relations/20261111-1810-industry-point-in-time-history.md)
- [ ] 行业专属财务指标（净息差/资本充足率/综合成本率）：需要专门数据源，作为显式限制声明

## 6. 执行顺序与依赖

```
阶段 1: A股真实交易成本与可交易性
   │ 依赖：market.daily_bar 有 pre_close，新增 limit_up/limit_down 和 security_status
   │ 时间：4-6 周
   ▼
阶段 2: 滚动 walk-forward 验证
   │ 依赖：阶段 1 完成、训练产物存储
   │ 时间：4-6 周
   ▼
阶段 3: 组合风险预算与风格暴露
   │ 依赖：阶段 2 完成、风格因子可用
   │ 时间：6-8 周
   ▼
阶段 4: 财务/基本面因子时点正确性
   │ 依赖：公告日数据源、历史行业分类
   │ 时间：8-12 周
```

## 7. 结论

四项硬门槛完成后，系统才具备支持自动选股和策略自进化的金融正确性基础。在此之前，任何自动选股结果都只能作为研究参考，不能进入持仓推演。

## 历史评审记录

- [8. 硬门槛一执行日可交易性接入评审记录](20261227-2359-hard-gates-reviews.md#8-硬门槛一执行日可交易性接入评审记录)
- [9. 硬门槛二滚动 walk-forward 可执行化评审记录](20261227-2359-hard-gates-reviews.md#9-硬门槛二滚动-walk-forward-可执行化评审记录)
- [10. 硬门槛三组合风险预算强制化评审记录](20261227-2359-hard-gates-reviews.md#10-硬门槛三组合风险预算强制化评审记录)
- [11. 硬门槛四财务时点正确性切片评审记录](20261227-2359-hard-gates-reviews.md#11-硬门槛四财务时点正确性切片评审记录)
