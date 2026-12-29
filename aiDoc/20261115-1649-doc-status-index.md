---
doc_type: index
status: current
as_of: 2026-12-28
note: >-
  由 scripts/doc_status_index.py 生成。索引日期取全部原文中最近的核实日。
---
# 文档状态索引

按状态查找记录，引用前核对原文的日期、适用范围和[引用规则](#如何引用)。

## 现行有效 `status: current`（198 份）

- [现行文档 · 数据、规划及其他主题](20261228-0000-doc-status-current.md)（41 份）
- [现行文档 · 研究](20261228-0000-doc-status-research.md)（157 份）

## 一次性快照 `status: snapshot`（114 份）

| 文档 | 类型 | 截至 | 取代/去向 | 备注 |
| --- | --- | --- | --- | --- |
| [`data/20261016-0024-low-price-oversold-screen.md`](data/20261016-0024-low-price-oversold-screen.md) | evidence | 2026-10-16 | — | — |
| [`data/20261019-low-price-rebound-backtest.md`](data/20261019-low-price-rebound-backtest.md) | evidence | 2026-10-19 | — | — |
| [`data/20261218-1040-data-completion-audit.md`](data/20261218-1040-data-completion-audit.md) | analysis | 2026-12-18 | [`data/20261218-1417-factor-ic-evidence-backfill-complete.md`](data/20261218-1417-factor-ic-evidence-backfill-complete.md) | 数据补全盘点：精确核查 daily_bar / 估值温层 / 调整因子 / 因子 IC 证据的当前 覆盖状态，产出可执行的补数据清单。源自「优化方向」判断——项目方法论已远超 数据可支撑程度，第一杠杆是把证据地基喂饱，而非引入新算法。 其中 §0/§4「10 个因子有 IC 证据、其余 9 域 0 证据」的结论已因 2026-12-18 的 IC 证据全量补跑而过时（现已 51 个因子有证据）， 见取代文档；本文其余数据面（daily_bar/估值/调整因子）结论仍有效。 |
| [`data/20261222-1440-warm-coverage-recovery.md`](data/20261222-1440-warm-coverage-recovery.md) | evidence | 2026-12-22 | — | — |
| [`data/20261222-1536-warm-release-coverage-refresh.md`](data/20261222-1536-warm-release-coverage-refresh.md) | evidence | 2026-12-22 | — | — |
| [`data/20261228-0301-csi300-total-return-receipts.md`](data/20261228-0301-csi300-total-return-receipts.md) | evidence | 2026-12-28 | — | 12 份中证全收益响应逐日覆盖沪深两所 2,210 个共同交易日。含多余休市日期的 2018 年原批次整批隔离。仅记录原件验收。 |
| [`data/20261228-0428-stock-inferred-fill-audit.md`](data/20261228-0428-stock-inferred-fill-audit.md) | evidence | 2026-12-28 | — | v2 近期基准推算成交逐笔核对，231 笔全匹配、17 笔量额差、51 笔无合格回包。补证前的只读快照。 |
| [`data/20261228-0609-small-csi300-comparison.md`](data/20261228-0609-small-csi300-comparison.md) | evidence | 2026-12-28 | — | 作业 419 无覆盖发布 2,210 条沪深 300 全收益收盘，独立重连验收。仅对照冻结的五万元历史结果。 |
| [`data/20261228-0634-stock-daily-audit-cutoff.md`](data/20261228-0634-stock-daily-audit-cutoff.md) | evidence | 2026-12-28 | — | 对全日回执逐条应用事后证据截止时间，早晚两次历史结果均逐字节重现。 |
| [`data/20261228-0645-small-fill-coverage.md`](data/20261228-0645-small-fill-coverage.md) | evidence | 2026-12-28 | — | 五万元最近独立历史段成交核对。原起点半预算 57 个相邻前收推算键全匹配，20 起点同方案仅 76/1546 有另源日线。 |
| [`data/20261228-0658-small-fill-checks.md`](data/20261228-0658-small-fill-checks.md) | evidence | 2026-12-28 | — | 单日精确回执追加至原始层后的新快照。原起点缺失归零，其他起点仍缺 3,778 个去重证券日。 |
| [`data/20261228-0938-main-board-evidence.md`](data/20261228-0938-main-board-evidence.md) | evidence | 2026-12-28 | — | 主板 60 日基础路径收盘推算价带的独立日线复核。最近变仓 575 个证券日，复用区间证据后缺 518 个。 |
| [`data/20261228-0955-main-board-receipts.md`](data/20261228-0955-main-board-receipts.md) | evidence | 2026-12-28 | — | 主板变仓最近 575 键全部取得，564 键完全一致，11 键仅成交额有差异。按原截止复验旧档。 |
| [`data/20261228-1056-main-board-history.md`](data/20261228-1056-main-board-history.md) | evidence | 2026-12-28 | — | 严格完成的 47 条原主板变仓长路径推算价带已有日线对照。量额差异 2,295 键，价格与状态一致。 |
| [`data/20261228-1217-002013-exchange-evidence.md`](data/20261228-1217-002013-exchange-evidence.md) | evidence | 2026-12-28 | — | 中航机电换股三份发行人公告的原件边界与事后研究观察。通过内存演练，未证明个人股数或公告盘前可知。 |
| [`data/20261228-1253-603883-distribution.md`](data/20261228-1253-603883-distribution.md) | decision | 2026-12-28 | — | — |
| [`data/20261228-1319-main-board-rights.md`](data/20261228-1319-main-board-rights.md) | decision | 2026-12-28 | — | 三笔沪市配股仅核对普通境内 A 股股东不缴款的条款与结果。已做内存演练，本文不表示已写主库。 |
| [`data/20261228-1404-sz-grants.md`](data/20261228-1404-sz-grants.md) | evidence | 2026-12-28 | — | 佛燃能源和金富科技两份实施公告已做内存演练。按普通流通股登记余额估算零碎股上下界及深圳代派现金，未确认个人到账。 |
| [`modules/20261227-2359-schema-v1-table-contracts.md`](modules/20261227-2359-schema-v1-table-contracts.md) | plan | 2026-12-27 | — | 保留 V1 初始设计，用于核查字段与约束沿革。 |
| [`plans/20261118-1435-frontend-backend-capability-gap-analysis.md`](plans/20261118-1435-frontend-backend-capability-gap-analysis.md) | analysis | 2026-11-18 | — | — |
| [`plans/20261218-1016-pbo-backtest-overfit-diagnostic-plan.md`](plans/20261218-1016-pbo-backtest-overfit-diagnostic-plan.md) | plan | 2026-12-18 | — | PBO（回测过拟合概率）诊断脚本的详细落地方案，已实施并验证。 实现：`app/services/backtest_overfit.py`（CSCV-PBO + block bootstrap 纯函数）、 `scripts/factors/backtest_overfit_probability.py`（CLI 只读入口）、 `tests/test_backtest_overfit.py`（9 项单测）。冒烟：volume_stability_20 版本间 PBO=0、difference 模式 p=0.4689 不显著，均只读不写库。 |
| [`plans/20261227-2359-hard-gates-reviews.md`](plans/20261227-2359-hard-gates-reviews.md) | evidence | 2026-12-27 | — | 原执行计划第 8–11 节各次评审，仅反映当时交付和验证范围。 |
| [`plans/20261227-2359-roadmap-backtest-experiments.md`](plans/20261227-2359-roadmap-backtest-experiments.md) | evidence | 2026-12-27 | — | V4.1 的历史实验及证据链接，仅供研究与诊断。 |
| [`plans/20261227-2359-roadmap-research-progress.md`](plans/20261227-2359-roadmap-research-progress.md) | evidence | 2026-12-27 | — | 保留各次核验与交付记录。训练窗优化顺序以路线图和后续独立复核为准。 |
| [`plans/20261227-2359-roadmap-stage-deliveries.md`](plans/20261227-2359-roadmap-stage-deliveries.md) | evidence | 2026-12-27 | — | 保留 V1–V4 交付明细、验证结果和早期计划。当前阶段与验收边界见路线图。 |
| [`plans/20261227-2359-roadmap-value-and-factors.md`](plans/20261227-2359-roadmap-value-and-factors.md) | evidence | 2026-12-27 | — | 按原审计日期保留历史策略、因子池与研究资格结果。 |
| [`research/20261024-1706-training-window-selection-first-run.md`](research/20261024-1706-training-window-selection-first-run.md) | evidence | 2026-10-24 | — | — |
| [`research/20261024-1822-pool-expansion-price-volume-ext.md`](research/20261024-1822-pool-expansion-price-volume-ext.md) | evidence | 2026-10-24 | — | — |
| [`research/20261027-2003-single-factor-stability-review.md`](research/20261027-2003-single-factor-stability-review.md) | evidence | 2026-10-27 | — | 文中「历史行业时点不足」的偏差已被 2026-11-11 交付关闭，其余偏差声明仍是本次快照的一部分。 |
| [`research/20261027-2027-exposure-budget-comparison.md`](research/20261027-2027-exposure-budget-comparison.md) | evidence | 2026-10-27 | — | — |
| [`research/20261116-2207-backtest-comparison-acceptance.md`](research/20261116-2207-backtest-comparison-acceptance.md) | evidence | 2026-11-16 | — | — |
| [`research/20261117-0310-portfolio-plan-discovery-acceptance.md`](research/20261117-0310-portfolio-plan-discovery-acceptance.md) | evidence | 2026-11-17 | — | — |
| [`research/20261227-2359-factor-research-replays.md`](research/20261227-2359-factor-research-replays.md) | evidence | 2026-12-27 | — | 汇集原决策因子体系第 1 节的研究对照，结果只适用于各自记录的样本与假设。 |
| [`research/20261228-0537-small-stock-capital.md`](research/20261228-0537-small-stock-capital.md) | evidence | 2026-12-28 | — | 五万元、双向万一五且单笔最低五元，按开盘定量的诊断。整手与手续费占比改变信号排序，不作为事前可下单结果。 |
| [`research/20261228-0545-stock-suspended-settlement.md`](research/20261228-0545-stock-suspended-settlement.md) | evidence | 2026-12-28 | — | 百万账户历史对照的停牌分配压力测试。严格版 82 对，估算 100 对。未把假定到账日写回行情或小额账户。 |
| [`research/20261228-0547-small-stock-close-budget.md`](research/20261228-0547-small-stock-close-budget.md) | evidence | 2026-12-28 | — | 五万元账户收盘锁单。五段八种预算和四种成交假设，区分主动现金、整手约束和无成交。广度叠加趋势未稳定增收。 |
| [`research/20261228-0606-small-drawdown-phases.md`](research/20261228-0606-small-drawdown-phases.md) | evidence | 2026-12-28 | — | 五万元独立现金起点，20 种偏移另加整周期延后。主板留存八只半预算有 60/80 对同时改善，近期 20 个起点仅 9 个盈利。 |
| [`research/20261228-0610-small-interleaved.md`](research/20261228-0610-small-interleaved.md) | evidence | 2026-12-28 | — | 一个五万元账户合并两批错开十日的目标，44 对共同完成，39 对减小回撤，22 对同时增收。低仓对照存在再次取整偏差。 |
| [`research/20261228-0620-small-matched-plans.md`](research/20261228-0620-small-matched-plans.md) | evidence | 2026-12-28 | — | 收盘计划匹配后，合并双批在 48 对中 38 对回撤更浅、25 对双改善。跳过小额补仓在上涨段十组全落后。 |
| [`research/20261228-0644-small-continuous.md`](research/20261228-0644-small-continuous.md) | evidence | 2026-12-28 | — | 同一资金账户连续 2,210 日，分段冻结选股。半预算 14/20 完成，累计收益中位 +11.44%，最大回撤中位 17.57%。仅 4 组可与原版严格配对。 |
| [`research/20261228-0700-small-market-budget.md`](research/20261228-0700-small-market-budget.md) | evidence | 2026-12-28 | — | 共同完成的 14 个调仓起点，趋势和组合预算均无一降低回撤，波动预算仅一对兼得。核对双向最低佣金。 |
| [`research/20261228-0705-small-turnover.md`](research/20261228-0705-small-turnover.md) | evidence | 2026-12-28 | — | 旧股延留一次节约交易成本，但新股同分排序翻转就改变结论。暂停微调可小幅节省费用，未稳定改善回撤。 |
| [`research/20261228-0706-small-downside-plan.md`](research/20261228-0706-small-downside-plan.md) | plan | 2026-12-28 | — | 先锁定 D 对 A。流动性加低下行波动并减少调股数，对比流动性加普通低波动按目标交易。仓位不是验收条件。 |
| [`research/20261228-0717-small-downside-lists.md`](research/20261228-0717-small-downside-lists.md) | evidence | 2026-12-28 | — | 重算全截面两组低风险名单，2,210 日共用 10,763 个目标席位。精确处理百分位并列，未读取账户结果。 |
| [`research/20261228-0719-small-tie-plan.md`](research/20261228-0719-small-tie-plan.md) | plan | 2026-12-28 | — | 固定四对正反排列及全部起点交集，检验延留一次的结果有多依赖同分排序，不按表现选方向。 |
| [`research/20261228-0726-small-downside-study.md`](research/20261228-0726-small-downside-study.md) | evidence | 2026-12-28 | — | 下行波动加减少微调的事前主比较未通过。严格共同完成 5 对，净收益差中位 −9.12 个百分点，回撤加深 4.07 个百分点。 |
| [`research/20261228-0735-small-etf-plan.md`](research/20261228-0735-small-etf-plan.md) | plan | 2026-12-28 | — | 五万元账户的股、债、金 ETF 对照方法和输入指纹，先约定比较再计算业绩。仓位和空仓天数只作解释。 |
| [`research/20261228-0738-small-tie-comparison.md`](research/20261228-0738-small-tie-comparison.md) | evidence | 2026-12-28 | — | 预先固定的 8 组排列均降低换手，收益和回撤对顺序敏感。原半预算为对照，不采纳任一排列。 |
| [`research/20261228-0743-small-etf-execution.md`](research/20261228-0743-small-etf-execution.md) | evidence | 2026-12-28 | — | 按事前方案逐笔复核三只基金的整手委托、分配和现金路径。价格区间为推算，成交仍待验证。 |
| [`research/20261228-0750-small-etf-comparison.md`](research/20261228-0750-small-etf-comparison.md) | evidence | 2026-12-28 | — | 等额股债金对股票 75% 的回撤优势稳定，增收依起点而变。倒波动提高国债敞口，低回撤需要反向压力和固定权重对照。 |
| [`research/20261228-0754-small-etf-controls.md`](research/20261228-0754-small-etf-controls.md) | plan | 2026-12-28 | — | 先锁定同起点的首次权重对照、新建账户及独立国债冲击。用来检验动态倒波动与减少调仓是否有效。 |
| [`research/20261228-0801-small-etf-cadence.md`](research/20261228-0801-small-etf-cadence.md) | evidence | 2026-12-28 | — | 5 万元、双向万 1.5 最低 5 元。更新权重减轻了全程回撤，低频省费，二者没有在全部检验中同时提高收益与降低回撤。 |
| [`research/20261228-0803-small-etf-bond-hit.md`](research/20261228-0803-small-etf-bond-hit.md) | evidence | 2026-12-28 | — | 独立的国债 ETF 跌价情景，不代表实际发生、利率预测或损失上限。每个分支只延长到下一次虚拟开盘。 |
| [`research/20261228-0813-fund-risk-and-cost.md`](research/20261228-0813-fund-risk-and-cost.md) | plan | 2026-12-28 | — | 预先锁定国债价格风险标签和已有仓位的小额增持试验。仓位与现金仅作解释，不作合格条件。 |
| [`research/20261228-0816-common-stock-etf.md`](research/20261228-0816-common-stock-etf.md) | evidence | 2026-12-28 | — | 同日和同显式冲击的五万元研究。11 个共同起点，倒波动股债金对低波个股 11 对兼得。资产、预算和可交易证据不同。 |
| [`research/20261228-0820-fund-bond-volatility.md`](research/20261228-0820-fund-bond-volatility.md) | evidence | 2026-12-28 | — | 国债 ETF 波动分组后 20 日回撤中位差跨两段为正，后段只有 8.50 基点，早期最深回撤出现在普通波动组。 |
| [`research/20261228-0827-fund-small-adds.md`](research/20261228-0827-fund-small-adds.md) | evidence | 2026-12-28 | — | 小额增持过滤省下了最低手续费，但 20 日组两段基础账户均无一对同时增收降回撤。附最后 240 日历史建账样例。 |
| [`research/20261228-0828-flexible-allocation-plan.md`](research/20261228-0828-flexible-allocation-plan.md) | plan | 2026-12-28 | — | 预先固定允许全部现金至无杠杆全额目标的检验，分开预算、资产取舍、整手和实际成交。不设空仓或持仓率门槛。 |
| [`research/20261228-0839-flexible-allocation-results.md`](research/20261228-0839-flexible-allocation-results.md) | evidence | 2026-12-28 | — | 允许全部现金至无杠杆全额目标。60 日正收益筛选在两个全程主比较均无一对同时增收降回撤。较高预算带来更高收益和更大回撤。 |
| [`research/20261228-0910-main-board-ranks.md`](research/20261228-0910-main-board-ranks.md) | evidence | 2026-12-28 | — | 先限定当日合格主板再计算两个截面秩。冻结五段前 16 和动量方向，未使用账户收益。 |
| [`research/20261228-0923-main-board-accounts.md`](research/20261228-0923-main-board-accounts.md) | evidence | 2026-12-28 | — | 仅沪深普通主板。全段 60 日变仓严格完成 47/60，最近段 60/60。按同起点配对，不将缺数据或未成交当主动空仓。 |
| [`research/20261228-0934-main-board-matched.md`](research/20261228-0934-main-board-matched.md) | evidence | 2026-12-28 | — | 五万元主板配对补齐。最近变仓降频 40/60 兼得，估算补足的 13 条长路径回撤更深。 |
| [`research/20261228-0958-main-board-index.md`](research/20261228-0958-main-board-index.md) | evidence | 2026-12-28 | — | 主板 60 日策略扣费后与同仓位全收益指数配对，并区分等待、零目标和未持有。 |
| [`research/20261228-1000-main-board-experiments.md`](research/20261228-1000-main-board-experiments.md) | plan | 2026-12-28 | — | 冻结两组主板试验，分开检验行业轮选与持续性、整手替代与现金分红后重试。 |
| [`research/20261228-1009-main-board-factors.md`](research/20261228-1009-main-board-factors.md) | evidence | 2026-12-28 | — | 在主板 60 日规则上检验行业轮选和前 16 正动量出现频次。分散了行业，未稳定降低组合尾部回撤。 |
| [`research/20261228-1013-main-board-execution.md`](research/20261228-1013-main-board-execution.md) | evidence | 2026-12-28 | — | 主板整手替代及分红后重试让最近正目标空仓由 360 降至 1 个账户日，但仅 4/60 对兼得。 |
| [`research/20261228-1025-main-board-income-plan.md`](research/20261228-1025-main-board-income-plan.md) | plan | 2026-12-28 | — | 将历史现金分红的候选排序和正目标权重分离，并在连续账户及九个不重叠的现金起步窗口检验。 |
| [`research/20261228-1043-main-board-fresh-plan.md`](research/20261228-1043-main-board-fresh-plan.md) | plan | 2026-12-28 | — | 固定主板降频的跨窗口配对比较，分别核算交易成本和净值变化，保留不利年份。 |
| [`research/20261228-1101-main-board-income.md`](research/20261228-1101-main-board-income.md) | evidence | 2026-12-28 | — | 主板历史分红准入组严格完成 60 条长路径，与原版的 47 对中 18 对兼得，九个重开窗口仅三个双中位改善。 |
| [`research/20261228-1114-main-board-fresh.md`](research/20261228-1114-main-board-fresh.md) | evidence | 2026-12-28 | — | 九窗降频同首日比较。成本节省在九窗重现，严格基础组只有三窗的配对最深回撤变浅。 |
| [`research/20261228-1115-main-board-liquidity.md`](research/20261228-1115-main-board-liquidity.md) | evidence | 2026-12-28 | — | 在固定资格及其余因子下，对 2,210 个交易日的主板流动性排名做同时扰动检验。 |
| [`research/20261228-1124-main-board-sharpe.md`](research/20261228-1124-main-board-sharpe.md) | evidence | 2026-12-28 | — | 原账户净值核对与日频夏普。最近一段明显高于九年连续样本，费用与参照利率会改变结论。 |
| [`research/20261228-1126-main-board-exit-plan.md`](research/20261228-1126-main-board-exit-plan.md) | plan | 2026-12-28 | — | 锁定低频选股、中间两次仅检查持股动量的退出对照。事后研究，禁止按结果调整条件。 |
| [`research/20261228-1138-main-board-risk.md`](research/20261228-1138-main-board-risk.md) | evidence | 2026-12-28 | — | 日频下行、回撤持续期、长线按年拆分和指数敏感性。补估账户最长低于前高的时长中位数 1,388.5 个交易日。 |
| [`research/20261228-1205-cash-trading-rules.md`](research/20261228-1205-cash-trading-rules.md) | decision | 2026-12-28 | — | 用户五万元个人账户的主板个股和普通境内股票 ETF 研究规则。费用按日计，权限、持仓权益、现金分配与税务单独核对。 |
| [`research/20261228-1208-main-board-exit-review.md`](research/20261228-1208-main-board-exit-review.md) | evidence | 2026-12-28 | — | 原税费对照。中途退出在九窗里满足预设六次，全段对六十日基准的配对收益差为负，不采用。 |
| [`research/20261228-1209-cash-dividend-tax.md`](research/20261228-1209-cash-dividend-tax.md) | decision | 2026-12-28 | — | 仅用于沪深普通主板 A 股个人账户的现金红利补税估算。实际登记、派付和扣款时点需逐笔核对。 |
| [`research/20261228-1209-cash-share-actions.md`](research/20261228-1209-cash-share-actions.md) | decision | 2026-12-28 | — | 主板与 ETF 研究的拆并、换股和现金对价处理约定。仅核实所列样例，保持历史账户和资格门槛不变。 |
| [`research/20261228-1223-main-board-opportunities.md`](research/20261228-1223-main-board-opportunities.md) | decision | 2026-12-28 | — | — |
| [`research/20261228-1227-002013-entitlement.md`](research/20261228-1227-002013-entitlement.md) | evidence | 2026-12-28 | — | 中航机电换股的历史账户核对。只追踪单笔权益，严格模式缺个人零碎股凭据，两个整数边界均为研究估算。 |
| [`research/20261228-1230-main-board-tax-results.md`](research/20261228-1230-main-board-tax-results.md) | evidence | 2026-12-28 | — | 仅作现金红利卖出补税的历史敏感性重放。旧研究原样保留。 |
| [`research/20261228-1231-mixed-account-metrics.md`](research/20261228-1231-mixed-account-metrics.md) | decision | 2026-12-28 | — | — |
| [`research/20261228-1236-industry-etf-checks.md`](research/20261228-1236-industry-etf-checks.md) | decision | 2026-12-28 | — | — |
| [`research/20261228-1236-mixed-etf-actions.md`](research/20261228-1236-mixed-etf-actions.md) | decision | 2026-12-28 | — | 股票与行业 ETF 共用持仓时，按登记、除息、支付及拆并日分阶段核对 ETF 权益。限研究用。 |
| [`research/20261228-1236-mixed-selection-plan.md`](research/20261228-1236-mixed-selection-plan.md) | plan | 2026-12-28 | — | 在查看混合账户盈亏前固定第一轮假设与检验。已见旧账户、名单覆盖、行业及市场表现，不能视作盲测。 |
| [`research/20261228-1238-industry-etf-results.md`](research/20261228-1238-industry-etf-results.md) | evidence | 2026-12-28 | — | — |
| [`research/20261228-1241-frozen-stock-queues.md`](research/20261228-1241-frozen-stock-queues.md) | evidence | 2026-12-28 | — | 事后冻结收盘候选，未累计交易和收益。不替代历史公告时点验证。 |
| [`research/20261228-1241-mixed-stock-actions.md`](research/20261228-1241-mixed-stock-actions.md) | decision | 2026-12-28 | — | — |
| [`research/20261228-1244-mixed-pairs.md`](research/20261228-1244-mixed-pairs.md) | decision | 2026-12-28 | — | — |
| [`research/20261228-1245-mixed-candidate-queue.md`](research/20261228-1245-mixed-candidate-queue.md) | evidence | 2026-12-28 | — | 混合候选排序与个股部分的逐日核验。基金输入留空以隔离个股名次，不推断成交或收益。 |
| [`research/20261228-1246-mixed-603883-preflight.md`](research/20261228-1246-mixed-603883-preflight.md) | decision | 2026-12-28 | — | — |
| [`research/20261228-1300-mixed-positions-and-opening.md`](research/20261228-1300-mixed-positions-and-opening.md) | decision | 2026-12-28 | — | 按已登记的混合账户方案实现研究专用下单、估值与核账。成交与权限仍属研究假设。 |
| [`research/20261228-1308-mixed-index.md`](research/20261228-1308-mixed-index.md) | decision | 2026-12-28 | — | 首轮混合账户的事后沪深 300 全收益对照，只核对归档，不给交易提供输入。 |
| [`research/20261228-1309-mixed-etf-attribution.md`](research/20261228-1309-mixed-etf-attribution.md) | analysis | 2026-12-28 | — | 五万元混合账户成交后逐只核对行业基金贡献。仅解释历史净值，不改变信号或交易。 |
| [`research/20261228-1309-mixed-stock-attribution.md`](research/20261228-1309-mixed-stock-attribution.md) | decision | 2026-12-28 | — | — |
| [`research/20261228-1312-mixed-first-results.md`](research/20261228-1312-mixed-first-results.md) | evidence | 2026-12-28 | — | 主板与十二只行业 ETF 首次共用五万元现金。保留全部中断，强度混排淘汰，收益及归因只作历史研究。 |
| [`research/20261228-1315-mixed-002013-rights.md`](research/20261228-1315-mixed-002013-rights.md) | evidence | 2026-12-28 | — | 混合账户中四条中航机电换股中断的独立权益核实。没有个人尾股分配记录，原组合维持中断。 |
| [`research/20261228-1315-mixed-second-plan.md`](research/20261228-1315-mixed-second-plan.md) | plan | 2026-12-28 | — | 已看首轮历史结果后的二次研究。先登记主假设、对照和失败标准，不能作为样本外检验。 |
| [`research/20261228-1322-mixed-second-execution.md`](research/20261228-1322-mixed-second-execution.md) | decision | 2026-12-28 | — | 二轮试验的执行与复现约束，仅限收盘名单和中间离榜复查。券商盘中价格条件单另行核对。 |
| [`research/20261228-1325-main-board-price-panel.md`](research/20261228-1325-main-board-price-panel.md) | decision | 2026-12-28 | — | — |
| [`research/20261228-1327-cash-conditional.md`](research/20261228-1327-cash-conditional.md) | decision | 2026-12-28 | — | 主板股票与普通境内股票 ETF 定价卖出条件。只生成研究用委托意图，日线仅供触价诊断，未接交易。 |
| [`research/20261228-1329-mixed-declined-rights.md`](research/20261228-1329-mixed-declined-rights.md) | decision | 2026-12-28 | — | 仅在事前统一放弃缴款的派生情形中核验三笔配股。原严格与补充结果各自保留。 |
| [`research/20261228-1334-fixed-sell-and-factor-tests.md`](research/20261228-1334-fixed-sell-and-factor-tests.md) | plan | 2026-12-28 | — | 先登记股票与 ETF 价格条件卖出及同期因子研究。用户确认最新价达到或跌破指定值时卖出，回测价差和成交场景为研究假设。 |
| [`research/20261228-1336-mixed-rights-replay.md`](research/20261228-1336-mixed-rights-replay.md) | decision | 2026-12-28 | — | 仅重放首轮被三笔配股阻断的 90 个严格账户，原始矩阵保留，后续失败不得计入收益。 |
| [`research/20261228-1337-main-board-price-queues.md`](research/20261228-1337-main-board-price-queues.md) | decision | 2026-12-28 | — | — |
| [`research/20261228-1341-mixed-second-results.md`](research/20261228-1341-mixed-second-results.md) | evidence | 2026-12-28 | — | 二轮原档复现与新组合核验。保留手续费原值，修复成交价小数位串用；股基补位净收益上升，但配对回撤恶化。 |
| [`research/20261228-1344-mixed-pair-report.md`](research/20261228-1344-mixed-pair-report.md) | decision | 2026-12-28 | — | 任意两组同频账户的配对复核。分开报告同一结算下的双费用交集和两个结算版本均完整的交集。 |
| [`research/20261228-1348-mixed-condition-ledgers.md`](research/20261228-1348-mixed-condition-ledgers.md) | evidence | 2026-12-28 | — | 仅核对日线研究情景的股票和 ETF 持仓、委托与结算。没有盘中监控和成交回报证据。 |
| [`research/20261228-1353-mixed-followup-execution.md`](research/20261228-1353-mixed-followup-execution.md) | evidence | 2026-12-28 | — | 记录配股情景实际复验和后续实验的控制方法。弃权是统一的研究假设，原严格档与补充档均保持不变。 |
| [`research/20261228-1358-matched-etf-budget-plan.md`](research/20261228-1358-matched-etf-budget-plan.md) | plan | 2026-12-28 | — | 基于已看过的混合账户结果预设，仅研究。此次只检验共同基金总预算内的分配方法。 |
| [`research/20261228-1401-mixed-conditional-and-selection-results.md`](research/20261228-1401-mixed-conditional-and-selection-results.md) | evidence | 2026-12-28 | — | 主检验未通过。区分条件单触发与成交，报告两种退出、七种选股、配对分母和费用压力。 |
| [`research/20261228-1402-mixed-breadth-plan.md`](research/20261228-1402-mixed-breadth-plan.md) | plan | 2026-12-28 | — | 使用已观察过的历史，检验等规则的股票排名与行业 ETF 预算。保留原门槛和失败账户。 |
| [`research/20261228-1407-matched-etf-budget-replay.md`](research/20261228-1407-matched-etf-budget-replay.md) | decision | 2026-12-28 | — | 同一收盘目标下两种 ETF 分配的执行与自查。本文记录实现和合成验证，历史比较另行留证。 |
| [`research/20261228-1408-mixed-breadth-controls.md`](research/20261228-1408-mixed-breadth-controls.md) | decision | 2026-12-28 | — | 宽度仅使用当日完整可观测集合。另列公告约束的配股弃权复核，不能替换预设严格结算。 |

## 部分被取代 `status: partially_superseded`（45 份）

| 文档 | 类型 | 截至 | 取代/去向 | 备注 |
| --- | --- | --- | --- | --- |
| [`data/20261015-0254-historical-attribute-gaps.md`](data/20261015-0254-historical-attribute-gaps.md) | analysis | 2026-10-15 | [`data/20261016-0024-low-price-oversold-screen.md`](data/20261016-0024-low-price-oversold-screen.md)、[`relations/20261111-1810-industry-point-in-time-history.md`](relations/20261111-1810-industry-point-in-time-history.md) | 本文所列「行业时点」缺口已于 2026-11-11 由申万生效区间交付关闭；ST 与退市时点缺口继续挂账。 |
| [`data/20261023-0247-warm-factor-ic-evidence.md`](data/20261023-0247-warm-factor-ic-evidence.md) | evidence | 2026-10-23 | [`research/20261027-2122-strategy-readiness-audit.md`](research/20261027-2122-strategy-readiness-audit.md) | IC 数字是 v2-qfq-2y 旧口径下的日级快照，因子池资格以 2026-10-27 审计为准。 |
| [`data/20261026-valuation-history-backfill.md`](data/20261026-valuation-history-backfill.md) | evidence | 2026-10-26 | [`relations/20261111-1810-industry-point-in-time-history.md`](relations/20261111-1810-industry-point-in-time-history.md)、[`plans/20261217-1454-quant-dimension-expansion-plan.md`](plans/20261217-1454-quant-dimension-expansion-plan.md) | §7「行业时点不可得」只否证东财 BOARD_NAME 这一条路径，已被 2026-11-11 申万区间交付取代；估值字段级 PIT 判定与偏差登记继续有效。 项目级实盘范围以 2026-12-17 的 P6 计划为准。 |
| [`data/20261027-0118-daily-data-factor-closure.md`](data/20261027-0118-daily-data-factor-closure.md) | evidence | 2026-10-27 | [`relations/20261111-1810-industry-point-in-time-history.md`](relations/20261111-1810-industry-point-in-time-history.md) | 数据→因子闭环链路继续有效；其中行业族按当前标签口径的部分已被时点区间交付取代。 |
| [`plans/20261021-1708-research-output-maximization-plan.md`](plans/20261021-1708-research-output-maximization-plan.md) | plan | 2026-10-21 | [`plans/20261025-2340-data-backfill-review-brief.md`](plans/20261025-2340-data-backfill-review-brief.md)、[`data/20261125-1025-stock-price-limit-lineage.md`](data/20261125-1025-stock-price-limit-lineage.md)、[`plans/20261217-1454-quant-dimension-expansion-plan.md`](plans/20261217-1454-quant-dimension-expansion-plan.md) | 优先级与工作量估算为计划快照。P2-1 的历史回填推导口径已改为原始双边价带恢复，旧覆盖率仅描述旧规则运行。 项目级实盘范围以 2026-12-17 的 P6 计划为准。 |
| [`plans/20261024-1522-training-window-selection-plan.md`](plans/20261024-1522-training-window-selection-plan.md) | plan | 2026-10-24 | [`research/20261218-0937-stock-training-universe-and-factor-dedup.md`](research/20261218-0937-stock-training-universe-and-factor-dedup.md) | 训练证券类型、选参镜像信号归并、配置哈希和窗口 ID 已更新。原门槛、首跑记录与窗口结构保留。 |
| [`plans/20261025-2340-data-backfill-review-brief.md`](plans/20261025-2340-data-backfill-review-brief.md) | plan | 2026-10-25 | [`relations/20261111-1810-industry-point-in-time-history.md`](relations/20261111-1810-industry-point-in-time-history.md) | 方案 C 的行业时点部分已于 2026-11-11 落地；ST 历史与指数成分历史序列仍为待决选项。 |
| [`plans/20261118-1711-external-project-absorption-plan.md`](plans/20261118-1711-external-project-absorption-plan.md) | plan | 2026-11-18 | — | Hikyuu、New Tea Quant、TickFlow 两轮本地源码扫描的吸收方案与证据快照。A1、A2、B 首片及 C 训练窗统计诊断首片已交付；当前状态见取代文档及其引用。其余候选、准入条件和来源证据继续有效，不改变事实源或策略资格。真实公司行为仍 reject，候选内部顺序不替代 roadmap 的正式近期优先级。 |
| [`plans/20261119-1049-agent-overall-plan-and-sqlite.md`](plans/20261119-1049-agent-overall-plan-and-sqlite.md) | plan | 2026-11-19 | — | 整体需求、存储决定和阶段4—5继续适用；阶段2—3“未交付”的状态由后续决定取代。 正文保留第一阶段落定时的事实与验证记录，当前阶段见living docs和取代文档。 |
| [`plans/20261119-1405-agent-reviewable-plans.md`](plans/20261119-1405-agent-reviewable-plans.md) | decision | 2026-11-19 | — | 冻结计划、输入来源和审批合同继续适用；执行尚未交付的阶段描述由第三阶段取代。 正文保留第二阶段落定时的事实与验证，恢复与跨库核验继续留在第四阶段。 默认先规划入口由 plans/20261120-1424-agent-streaming-and-query-default.md 取代为默认查询；原计划合同继续适用。 |
| [`plans/20261119-1457-agent-permissions-and-execution.md`](plans/20261119-1457-agent-permissions-and-execution.md) | decision | 2026-11-19 | — | 第三阶段权限与执行合同继续适用；恢复待交付状态已由第四阶段决定取代。 正文保留第三阶段落定时的实施边界与验证记录；默认写关闭，未知写结果不重放。 |
| [`plans/20261217-1454-quant-dimension-expansion-plan.md`](plans/20261217-1454-quant-dimension-expansion-plan.md) | plan | 2026-12-17 | [`research/20261217-1630-research-monitoring-and-execution-boundaries.md`](research/20261217-1630-research-monitoring-and-execution-boundaries.md) | 量化维度补全计划，源自 2026-12-17 与 ima 订阅知识库（H-Skill 量化研究员链路、 卖方金工择时/轮动/配置体系）的对照缺口分析。六个维度按「不依赖新数据优先」排序， P0/P1 阶段实施与验收口径、P4 版本名和 P6 授权以同日后续决定为准。各阶段进度见 roadmap.md。 |
| [`relations/20260722-1519-autonomous-agent-team.md`](relations/20260722-1519-autonomous-agent-team.md) | config | 2026-07-22 | [`../AGENTS.md`](../AGENTS.md) | 文中引用的规则真源 AGENT.MD 已降级为兼容入口，协作规则与长期小组口径以仓库根 AGENTS.md 为准；本文保留为历史小组配置。 |
| [`relations/20260722-1721-tiered-storage-architecture.md`](relations/20260722-1721-tiered-storage-architecture.md) | decision | 2026-07-22 | [`relations/20261023-1925-position-ledger-sqlite.md`](relations/20261023-1925-position-ledger-sqlite.md)、[`relations/20261024-1427-research-database-split.md`](relations/20261024-1427-research-database-split.md)、[`relations/20261112-1341-local-storage-retention-and-cleanup.md`](relations/20261112-1341-local-storage-retention-and-cleanup.md)、[`plans/20261119-1049-agent-overall-plan-and-sqlite.md`](plans/20261119-1049-agent-overall-plan-and-sqlite.md) | 分层思路仍在位；具体库划分与清理策略由后续决策扩展或取代，新增独立智能体 SQLite 状态库。 |
| [`relations/20261021-1045-storage-split-phase1.md`](relations/20261021-1045-storage-split-phase1.md) | decision | 2026-10-21 | [`relations/20261112-1341-local-storage-retention-and-cleanup.md`](relations/20261112-1341-local-storage-retention-and-cleanup.md) | 决策在位，文中的容量与行数数字是当日执行快照。 |
| [`relations/20261021-1150-storage-split-phase2-warm-layer.md`](relations/20261021-1150-storage-split-phase2-warm-layer.md) | decision | 2026-10-21 | [`relations/20261109-1648-control-plane-compaction-and-index-recovery.md`](relations/20261109-1648-control-plane-compaction-and-index-recovery.md)、[`relations/20261112-1341-local-storage-retention-and-cleanup.md`](relations/20261112-1341-local-storage-retention-and-cleanup.md) | 决策在位，文中的容量与行数数字是当日执行快照。 |
| [`relations/20261021-1424-storage-split-phase3-warm-layer-extension.md`](relations/20261021-1424-storage-split-phase3-warm-layer-extension.md) | decision | 2026-10-21 | [`relations/20261109-1648-control-plane-compaction-and-index-recovery.md`](relations/20261109-1648-control-plane-compaction-and-index-recovery.md) | 决策在位，文中的容量与行数数字是当日执行快照。 |
| [`relations/20261023-1925-position-ledger-sqlite.md`](relations/20261023-1925-position-ledger-sqlite.md) | decision | 2026-10-23 | [`relations/20261024-1427-research-database-split.md`](relations/20261024-1427-research-database-split.md)、[`plans/20261119-1049-agent-overall-plan-and-sqlite.md`](plans/20261119-1049-agent-overall-plan-and-sqlite.md)、[`relations/20261130-2147-ths-ledger-position-sync.md`](relations/20261130-2147-ths-ledger-position-sync.md)、[`plans/20261217-1454-quant-dimension-expansion-plan.md`](plans/20261217-1454-quant-dimension-expansion-plan.md) | 保留持仓账本独立 SQLite 决定。研究分库和智能体状态库取代单 DuckDB、SQLite 唯一例外的表述。 2026-11-30 增加同花顺手工账本输入。第 5 条项目级券商边界由 P6 更新，账本本身不承担交易执行。 |
| [`relations/20261106-1442-duckdb-unreplayable-wal-recovery.md`](relations/20261106-1442-duckdb-unreplayable-wal-recovery.md) | decision | 2026-11-06 | [`relations/20261112-1341-local-storage-retention-and-cleanup.md`](relations/20261112-1341-local-storage-retention-and-cleanup.md) | ATTACH 无损恢复手法仍在用；WAL 处置与备份口径以本地存储保留与清理决策为准。 |
| [`relations/20261109-1648-control-plane-compaction-and-index-recovery.md`](relations/20261109-1648-control-plane-compaction-and-index-recovery.md) | decision | 2026-11-09 | [`relations/20261112-1341-local-storage-retention-and-cleanup.md`](relations/20261112-1341-local-storage-retention-and-cleanup.md) | CTAS 压缩与序列/索引恢复流程仍在位；文中测试基线与空间数字是当日快照。 |
| [`relations/20261111-1415-a-stock-data-integration-assessment.md`](relations/20261111-1415-a-stock-data-integration-assessment.md) | analysis | 2026-11-11 | [`relations/20261111-1458-multi-source-reconciliation-activation.md`](relations/20261111-1458-multi-source-reconciliation-activation.md)、[`relations/20261111-1531-tencent-valuation-source.md`](relations/20261111-1531-tencent-valuation-source.md)、[`relations/20261111-1810-industry-point-in-time-history.md`](relations/20261111-1810-industry-point-in-time-history.md) | 评估结论中的 P0/P1 已由同日两份决策落地，P3 行业时点历史已由 20261111-1810 交付；其余分期建议仍未执行。 |
| [`relations/20261111-1531-tencent-valuation-source.md`](relations/20261111-1531-tencent-valuation-source.md) | decision | 2026-11-11 | [`relations/20261112-1005-tencent-quote-day-roll.md`](relations/20261112-1005-tencent-quote-day-roll.md) | 接入决策在位；取哪一天收盘的判定被行情日滚动决策修正。 |
| [`relations/20261130-2147-ths-ledger-position-sync.md`](relations/20261130-2147-ths-ledger-position-sync.md) | decision | 2026-11-30 | [`plans/20261217-1454-quant-dimension-expansion-plan.md`](plans/20261217-1454-quant-dimension-expansion-plan.md) | 接入同花顺投资账本 MCP，把用户自己的记账账本流水同步进本机持仓账本。 不连券商、不下单；只读的是用户手工记的账本，不是券商账户。 2026-12-17 项目级券商边界更新，本账本接口继续只读且无交易权限。 |
| [`research/20260722-1511-quant-readiness-gap-analysis.md`](research/20260722-1511-quant-readiness-gap-analysis.md) | analysis | 2026-07-22 | [`plans/20261217-1454-quant-dimension-expansion-plan.md`](plans/20261217-1454-quant-dimension-expansion-plan.md) | 缺口清单大量条目已在后续 ADR 中关闭，引用前先核对当前 roadmap 现状章节。 项目级实盘范围以 2026-12-17 的 P6 计划为准。 |
| [`research/20261013-2021-strategy-optimization-review.md`](research/20261013-2021-strategy-optimization-review.md) | analysis | 2026-10-13 | — | 评审建议为当时切片，落地情况以 roadmap 与各 ADR 为准。 |
| [`research/20261014-1445-project-optimization-proposal-1.md`](research/20261014-1445-project-optimization-proposal-1.md) | analysis | 2026-10-14 | [`plans/20261217-1454-quant-dimension-expansion-plan.md`](plans/20261217-1454-quant-dimension-expansion-plan.md) | 提案为当时切片，其中存储与备份建议已被撤销或改写。 项目级实盘范围以 2026-12-17 的 P6 计划为准。 |
| [`research/20261116-1440-backtest-sharpe-visibility.md`](research/20261116-1440-backtest-sharpe-visibility.md) | decision | 2026-11-16 | — | — |
| [`research/20261116-1546-backtest-run-discovery.md`](research/20261116-1546-backtest-run-discovery.md) | decision | 2026-11-16 | — | — |
| [`research/20261116-1734-backtest-comparison-curves.md`](research/20261116-1734-backtest-comparison-curves.md) | decision | 2026-11-16 | — | — |
| [`research/20261117-0129-portfolio-plan-discovery.md`](research/20261117-0129-portfolio-plan-discovery.md) | decision | 2026-11-17 | — | — |
| [`research/20261118-1746-signal-behavior-audit.md`](research/20261118-1746-signal-behavior-audit.md) | decision | 2026-11-18 | — | 三项目吸收方案 A1 的首个前后端实现：有界内存行为审计器及因子选股运行适配器。 只核验 factor_frame 到 signal 的抽样稳定性，不认证历史 PIT、收益或公司行为会计。 A1 已交付事实与范围继续有效。A2 仅有合同、B–H 全部待实施的状态被后续文档部分取代： 已新增 A2 合成工具和 B 比较首片，真实事件引擎与其余能力仍待准入。 |
| [`research/20261121-1354-volume-stability-challenger.md`](research/20261121-1354-volume-stability-challenger.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1409-volume-stability-continuous-scenario.md`](research/20261121-1409-volume-stability-continuous-scenario.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1505-etf-trend-forward-observation.md`](research/20261121-1505-etf-trend-forward-observation.md) | evidence | 2026-11-21 | — | — |
| [`research/20261125-0947-conditional-order-fill-paths.md`](research/20261125-0947-conditional-order-fill-paths.md) | evidence | 2026-11-25 | [`data/20261125-1025-stock-price-limit-lineage.md`](data/20261125-1025-stock-price-limit-lineage.md) | 结果保留为成交情景对照。后续严格回放按原始价带与状态血缘阻断两个历史窗口。 |
| [`research/20261128-1110-stock-exit-auction-acceptance.md`](research/20261128-1110-stock-exit-auction-acceptance.md) | evidence | 2026-11-28 | [`research/20261128-1158-stock-price-tick-replay-audit.md`](research/20261128-1158-stock-price-tick-replay-audit.md) | 合成持仓、受理故障表与失败预算保留。整数档位的跌停价取整顺序已修正，受影响的回撤值以复核记录为准。 |
| [`research/20261128-1226-stock-auction-continuous-cutoff-observation.md`](research/20261128-1226-stock-auction-continuous-cutoff-observation.md) | decision | 2026-11-28 | [`research/20261128-1558-stock-forward-quote-read-witness.md`](research/20261128-1558-stock-forward-quote-read-witness.md) | 冻结参数和两个截止仍在用。实读现在可经独立凭证回看，取代只标注当次读取时间的显示方式。 |
| [`research/20261128-2310-stock-signal-lookback-forward-cohort.md`](research/20261128-2310-stock-signal-lookback-forward-cohort.md) | plan | 2026-11-28 | [`research/20261129-1136-stock-forward-single-slot-tenure.md`](research/20261129-1136-stock-forward-single-slot-tenure.md) | 盘前冻结、四个目标和第五日主价格指标继续沿用。第三日单委托补充标签使用新计划。 |
| [`research/20261226-0747-training-ic-v1-oos-review.md`](research/20261226-0747-training-ic-v1-oos-review.md) | analysis | 2026-12-26 | — | 问题清单与优化优先级已被 20261228-0940 独立复核取代（后者含更细的数字证据、参数门槛与执行优先级）； 本文件的业绩复核表与分窗口数据仍然有效，故为 partially_superseded 而非 withdrawn。 原结论：风控闸门有效、因子选股未通过样本外检验；PIT/可交易性/幸存者偏差三项仍未验证。 |
| [`research/20261227-0115-stock-target-market-scope.md`](research/20261227-0115-stock-target-market-scope.md) | evidence | 2026-12-27 | [`data/20261227-0616-baostock-daily-status-refresh.md`](data/20261227-0616-baostock-daily-status-refresh.md) | 沪深状态截至 12 月 21 日的覆盖描述已由后续四日增量更新。原对照数字保留，北交所缺口未变。 只读研究。在发现北交所逐日状态覆盖缺口后追加的目标市场范围对照。 保留全市场训练、评分和原执行约束，不变更默认策略、冻结结果或状态数据。 |
| [`research/20261228-0859-main-board-scope.md`](research/20261228-0859-main-board-scope.md) | plan | 2026-12-28 | [`research/20261228-1205-cash-trading-rules.md`](research/20261228-1205-cash-trading-rules.md) | 股票限制与原对照保留。新研究另允许经核实的境内股票型 ETF 与主板个股共用现金。 |
| [`research/20261228-1600-tiered-provisional-status-scenario.md`](research/20261228-1600-tiered-provisional-status-scenario.md) | evidence | 2026-12-28 | — | 仅推导价带版本由 v2 接替。下述状态逻辑和 v1 历史实跑记录保留。 分层 provisional 状态执行场景（tiered_provisional_status_v1）的定义、契约测试、金融专家 独立复核与 recent 时段实跑。实跑结论：该时段的 unknown 全部来自整段无观察的证券， 场景按设计零提级，tiered 与 adjacent 逐项相同；stored→adjacent 差距来自参考价而非状态。 产物 research_only，不构成晋级依据。 |
| [`strategy/20260922-1314-price-value-margin-strategy.md`](strategy/20260922-1314-price-value-margin-strategy.md) | decision | 2026-11-16 | [`research/20261217-1022-value-investing-growth-audit.md`](research/20261217-1022-value-investing-growth-audit.md) | 策略定义 @v3、锁定阈值和治理规则继续生效。内核修订号、完整窗口检查、成长路径归因与只读复查以 2026-12-17 修订为准。原实跑为历史快照。 |
| [`strategy/20261227-2359-price-value-v1-v2.md`](strategy/20261227-2359-price-value-v1-v2.md) | decision | 2026-11-16 | [`research/20261217-1022-value-investing-growth-audit.md`](research/20261217-1022-value-investing-growth-audit.md) | 策略定义 @v3、锁定阈值和治理规则继续生效。内核修订号、完整窗口检查、成长路径归因与只读复查以 2026-12-17 修订为准。原实跑为历史快照。 |
| [`strategy/20261227-2359-price-value-v3.md`](strategy/20261227-2359-price-value-v3.md) | decision | 2026-11-16 | [`research/20261217-1022-value-investing-growth-audit.md`](research/20261217-1022-value-investing-growth-audit.md) | 策略定义 @v3、锁定阈值和治理规则继续生效。内核修订号、完整窗口检查、成长路径归因与只读复查以 2026-12-17 修订为准。原实跑为历史快照。 |

## 已撤销 `status: withdrawn`（1 份）

| 文档 | 类型 | 截至 | 取代/去向 | 备注 |
| --- | --- | --- | --- | --- |
| [`relations/20261013-2207-storage-diagnosis-and-plan.md`](relations/20261013-2207-storage-diagnosis-and-plan.md) | plan | 2026-10-13 | [`relations/20261112-1341-local-storage-retention-and-cleanup.md`](relations/20261112-1341-local-storage-retention-and-cleanup.md) | 保留灾备副本、滚动备份、直接清理 WAL 与保留 30 份筛选快照的建议均已被撤销，不得作为当前口径引用。 |

合计 358 份带时间戳文档，不含自动生成的索引页。

## 如何引用

- `current` 的决策或口径仍然有效。正文中的运行数字仅反映当时情况。
- `snapshot` 记录单次实验、回测或清单。引用时须注明日期及当时的偏差声明。
- `partially_superseded` 只可引用仍然有效的部分。取代去向见 `superseded_by`。
- `withdrawn` 已撤销，仅保留作审计。

原文 YAML 中的 `doc_type` 取 `decision` / `plan` / `evidence` / `analysis` / `config` / `index`。
`as_of` 表示口径的最后核实日期，文件名前缀表示创建时间。
`superseded_by` 的路径相对 `aiDoc/`，`../` 开头表示仓库根方向。
`note` 说明有效范围。即使决策仍在执行，部分事实也可能已经更新。
例如[研究库拆分决策](relations/20261024-1427-research-database-split.md)仍然有效，其备注说明研究库表数已由 6 增为 7。

无时间戳的路线图、系统地图、模块索引和 Schema 规划等文档维护当前状态。
历史记录与现状冲突时，以当前文档和代码为准，按[项目规则](../AGENTS.md)更新原文备注或补充新决策。

索引根据原文的 YAML 生成。运行 `uv run --project backend python scripts/doc_status_index.py` 重建全部页面，加 `--check` 可只读核对。
