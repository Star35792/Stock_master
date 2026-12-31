# V4 研究、回测和绩效归因（分篇）

返回[路线图](roadmap.md#v4-研究回测和绩效归因)。本分篇承载 V4 阶段目标、历史实验链接清单与 V4.1–V4.3 交付明细；当前优先级见路线图「推荐近期执行顺序」。

## V4 研究、回测和绩效归因

[训练门槛、目标仓位与市场方向对照](../research/20261228-0021-stock-gate-effects.md)已完成四段 1,610 日研究，保留价带与交易限制。

[260 日沪深选股的拒绝处理](../research/20261228-0037-grouped-stock-fallbacks.md)比较退出、固定组合和仓位限制。27 个窗口仅两次连续拒绝事件，原始参考价覆盖仍限制验证。

[两套股票排序合并](../research/20261228-0046-dual-stock-rankings.md)在一个账户中分配 20 个目标名额。四段对照保留选股顺序、席位、容量与风格开关，历史重复使用，尚未晋级。

[创业板历史价带修正](../research/20261228-0118-chinext-historical-limits.md)区分改革前、过渡期和改革后。回测新产物记录价带 v2，旧记录按原版本核对。

[股票连续账户](../research/20261228-0126-stock-calendar-ledger.md) · [原六窗同条件复现](../research/20261228-0127-stock-reset-comparison.md) · [连续账户结果](../research/20261228-0136-stock-continuous-results.md) · [更早 600 日压力测试](../research/20261228-0138-stock-earliest-stress.md)验证分段与连续账户，早期下跌放大回退风险。

[调仓日敏感性](../research/20261228-0144-stock-schedule-stress.md) · [回退仓位对照](../research/20261228-0151-stock-exposure-protocol.md) · [分批调仓协议](../research/20261228-0205-stock-rotation-protocol.md)检验起点、仓位与延迟换股。

[五段连续回测结果](../research/20261228-0211-stock-exposure-results.md)保留 v2 拒绝降仓后五段均盈利，披露成交参考缺口与近期落后。

[原六窗预算配对](../research/20261228-0212-stock-reset-budgets.md)按原有每窗重置方式复验，逐日核对前五窗，单列最后一窗降仓的收益与回撤。

[近期分批结果](../research/20261228-0224-stock-rotation-recent.md)独立重训降仓版 11 个起点盈利，加重成本后中位数转负，纯延迟弱于原名单再平衡。

[长样本起点检验](../research/20261228-0229-stock-breadth-schedule-protocol.md)将两种选股方式与五种资金预算交叉比较，固定 20 种日历，不按历史成绩选起点。

[分批长期复验](../research/20261228-0254-stock-rotation-full.md)每十日重选半数降仓版单一起点 +78.64%，优势集中，延迟和独立时钟各有六条路径遇公司行动中断。

[仓位复核设计](../research/20261228-0258-stock-gate-recheck-protocol.md)固定股票与训练日历，检验每二十日更新拒绝判断能否减轻反弹期的仓位滞后。

[保留阻断](../research/20261228-0323-stock-execution-bounds.md) [红利税账](../research/20261228-1209-cash-dividend-tax.md) [主板六组](../research/20261228-1223-main-board-opportunities.md) [全池量价](../research/20261228-1325-main-board-price-panel.md) [同池七组](../research/20261228-1337-main-board-price-queues.md) [同预算预案](../research/20261228-1358-matched-etf-budget-plan.md) [分配核验](../research/20261228-1407-matched-etf-budget-replay.md) [含等待期统计](../research/20261228-1231-mixed-account-metrics.md) [主板权益](../research/20261228-1241-mixed-stock-actions.md) [重叠阻断](../research/20261228-1246-mixed-603883-preflight.md) [公告核验](../data/20261228-1253-603883-distribution.md) [深市转增](../data/20261228-1404-sz-grants.md)

[价带遮盖检验](../data/20261228-0354-stock-band-masking.md)在 8,436 对中发现 805 对差异，保留推算与原始场景并列。[成交逐笔复核](../data/20261228-0428-stock-inferred-fill-audit.md)的 51 个缺口已[补齐](../data/20261228-0535-stock-receipt-coverage.md)，299 笔中 282 笔全匹配。[全收益基准](../data/20261228-0609-small-csi300-comparison.md)已隔离验收 2,210 日，半预算 49/94 跑赢。[五万元成交凭证](../data/20261228-0645-small-fill-coverage.md)按新委托重算，原起点半预算 57 项均匹配，全部起点证据稀疏。[补查](../data/20261228-0658-small-fill-checks.md)后原起点 390 笔中 387 笔全匹配，另 3 笔有量额差。

[回退因子消融](../research/20261228-0403-rejection-factor-ablation.md)去稳量后五段换手下降，四段净收益上升，全截面预测未改善。[前 20 名对照](../research/20261228-0512-rejection-top-selection.md)在 43 个完整日期的均差为 +0.48 个百分点，区间跨零。

[训练拒绝后的持仓处理](../research/20261228-0410-rejection-action-comparison.md)分步降仓三胜两负，在原六窗加深回撤。[五万元开盘定量](../research/20261228-0537-small-stock-capital.md)核对整手、最低佣金与板块，缩席未稳定降回撤。[收盘锁单](../research/20261228-0547-small-stock-close-budget.md)避免用次日开盘定量，广度叠加趋势未稳定增收。[调仓日历](../research/20261228-0606-small-drawdown-phases.md)中半预算八只 60/80 对净收益和回撤同改善，最近 20 个起点仅 9 个盈利。[五万元连续账户](../research/20261228-0644-small-continuous.md)半预算严格完成 14/20，累计收益中位 +11.44%，最大回撤中位 17.57%。[下行波动](../research/20261228-0726-small-downside-study.md)主比较 0/5 对同时改善。[延留](../research/20261228-0738-small-tie-comparison.md)对排序敏感。[股债金](../research/20261228-0750-small-etf-comparison.md)、[同日对照](../research/20261228-0816-common-stock-etf.md)与[可变仓位](../research/20261228-0839-flexible-allocation-results.md)为历史研究，未假设基金权限。
[五万元主板范围](../research/20261228-0859-main-board-scope.md)与境内行业 ETF 共用现金，可空仓。[交易](../research/20261228-1205-cash-trading-rules.md) · [回撤归因](../research/20261228-1440-mixed-drawdown-diagnostics.md) · [条件实证](../research/20261228-1459-scoped-fixed-sells-results.md) · [选股、择时与持仓](../research/20261228-1525-mixed-three-way-plan.md) · [分品种佣金](../research/20261228-1532-personal-mixed-costs.md)

[调仓边界与零费用](../research/20261228-0422-rejection-boundary.md)复核 30 对，去稳量均降低换手，收益优势依赖时期。[平移起点](../research/20261228-0446-rejection-calendar-phases.md)后 82 对全部减换手，56 对提高收益。[零股压力](../research/20261228-0450-fractional-grant-sensitivity.md)保留严格阻断。[停牌递延估算](../research/20261228-0545-stock-suspended-settlement.md)扩至 100 对，回撤仅 53 对改善。

[训练标签断档与成交时点](../research/20261228-0442-stock-label-continuity.md)检出 69,772 个中途断档，采用开盘标签后另有三窗转为拒绝。[名单与预算分解](../research/20261228-0453-stock-label-attribution.md)显示两者方向并不固定。

目标：建立可复现的研究闭环，而不是一次性脚本。

### V4.1 回测事件模型

V4 已交付单次研究合同、批量运行、跨运行及基准比较、样本外区间和交易日滚动规划与执行。`POST /api/v1/strategy-research/rolling-backtests` 按调用方公共参数只跑测试期。每窗独立 `backtest_run` 绑定不可变 `strategy.training_artifact`，含训练期因子快照与 SHA-256。

[2026-10-24 训练选参](20261024-1522-training-window-selection-plan.md)默认关闭，旧行为不变。可选 `selection_policy=training_ic_v1` 逐训练窗筛因子和方向（|mean RankIC1|≥0.02、|IR|≥0.30、方向正率≥0.55、观测≥10）。相对先验只维持或拒绝，少于 60 开市日禁翻转。证据入 artifact 快照 v2，window_id 加 `|sel-<policy>-<config_hash8>` 区分配置。

[2026-12-28 独立复核后新增](../research/20261228-1054-training-ic-v2-implementation-and-replay.md) `selection_policy=training_ic_v2` 修正 B1/B2/B3。IC 视界可配，默认跟持有期，API 与滚动入口跟 `rebalance_interval`。`min_ic_observations` 默认 40。翻转默认关闭，开启时训练前后两段独立样本均须显著。存活因子按方向对齐共同日期的日 IC 聚类去重，默认 |rho|≥0.7。v1 快照和 config_hash 逐字节冻结。

[回测模型交付明细](20261227-2359-roadmap-stage-deliveries.md#v41-回测事件模型) · [压力测试与回放记录](20261227-2359-roadmap-backtest-experiments.md)

阶段门：

- 回测输入全部来自 `market` 和 `factor`。
- 同一参数、同一数据版本、同一代码版本结果一致。

### V4.2 策略研究模板

状态：已完成因子选股回测模板及研究合同输入，策略名称、调仓规则、持有期、基准元数据和交易成本均显式记录；更多策略模板仍属后续工作。

[策略模板交付明细](20261227-2359-roadmap-stage-deliveries.md#v42-策略研究模板)

阶段门：

- 策略结果能追溯到因子版本、数据版本和代码版本。已满足。
- 收益、回撤、换手、暴露和交易成本敏感性在 V4.3 统一完善。

### V4.3 绩效归因和风险暴露

状态：已完成最小可运行归因闭环，并保留失败运行状态和错误信息；已交付验证区间合同、交易日窗口生成与执行、不可变训练产物绑定、基准/跨运行比较和同合同回归漂移诊断。既有运行的只读参数敏感性比较首片已交付；新训练产物可选记录逐日 RankIC、固定 lag=1 HAC 与声明候选族 BH 统计诊断，旧产物不回填且不改变选择/资格。自动扫描、训练内相关去重、嵌套验证、完整尝试历史与晋级仍属后续 V4 工作。

[归因与比较交付明细](20261227-2359-roadmap-stage-deliveries.md#v43-绩效归因和风险暴露)

阶段门：

- 任何策略进入模拟盘前必须通过归因和风险报告。已具备报告底座。
