---
doc_type: plan
status: partially_superseded
as_of: 2026-10-21
superseded_by:
  - plans/20261025-2340-data-backfill-review-brief.md
  - data/20261125-1025-stock-price-limit-lineage.md
  - plans/20261217-1454-quant-dimension-expansion-plan.md
note: >-
  优先级与工作量估算为计划快照。P2-1 的历史回填推导口径已改为原始双边价带恢复，旧覆盖率仅描述旧规则运行。
  项目级实盘范围以 2026-12-17 的 P6 计划为准。
---
# 研究产出最大化行动计划

**制定时间**：2026-10-21
**触发原因**：用户询问「研究产出确实还没怎么产出，我需要怎样才可以得到最大化的收益」。

**项目边界**：本项目只用于**选股研究与持仓管理**，不连接券商、不做实盘自动化交易、不发送真实订单。系统产出止于「研究结论 + 选股名单 + 组合持仓方案 + 风险预算 + 持仓推演」，实际下单由人工在外部券商终端完成。本计划的所有"收益"均指研究结论与持仓建议的质量，不涉及自动交易能力建设。

## 结论先行

当前平台研究产出为空的根因不是「因子不够多」或「策略不够多」，而是**可信度链条断在两处**：

1. **历史数据在温层瘦身过程中被裁掉**：`market.daily_bar` 从 2016-07-25 ~ 2026-10-19（2483 交易日 / 1066 万行）退化为 2026-07-23 ~ 2026-10-21（59 交易日 / 32.5 万行）。任何需要 2 年历史的回测当前**无法复现**。
2. **报告数字与落盘证据不一致**：报告声称累计 +24.75% / 年化 12.20% / 夏普 0.556，落盘 `summary_*.json` 为 +7.83% / 年化 4.00% / 夏普 0.207。同一策略两组数字并存且无对应产出文件。

在这两点修复前，任何新增因子或策略都无法产生可信结论。因此**第一步不是加因子，是恢复数据与对账口径**。

## 事实基线（已实证核验）

### 数据可用性

| 项目 | 状态 | 证据 |
|---|---|---|
| 控制面 `market.daily_bar` | 325,774 行 / 59 交易日 / 2026-07-23~2026-10-21 | duckdb 直查 |
| 温层 `20261021-1045` 日线 | 10,668,757 行 / 2483 交易日 / 2016-07-25~2026-10-19 | `read_parquet` 全量 |
| 温层 `20261021-1407` 日线（最新） | 325,774 行 / 59 交易日 | `read_parquet` 全量 |
| `latest_release_tag` 选取逻辑 | 字典序取最新 → 选中 `1407`（短历史） | `backend/app/repositories/warm_layer.py:96-107` |
| 复权价 `market.prices_qfq` | 控制面与温层**均无该视图**；`data/warm/curated/prices_qfq` 仅 1 文件 2 行 1 只证券 | glob + duckdb |
| 完整历史日线物理位置 | `20261021-1045` 目录仍在（694M），但非 latest | 目录枚举 |
| 备份库 `stock_master-pre-slim-*.duckdb` | 5 份均为 325,774 行 / 59 交易日（瘦身后才生成） | duckdb 直查 |

### 因子证据

| 项目 | 状态 |
|---|---|
| `factor.factor_definition` | 79 行 / 71 distinct name；13 条代码 spec 未落库 |
| `factor.factor_value` | 1,041,533 行 / 39 因子 / 最多 11 个交易日 |
| `factor.factor_profile` | **0 行** |
| `__` 派生因子 run | **0 个**（`factor_cross_section.py:173` 每次必建 run，故截面诊断从未执行） |
| `job_log` 中 `factor_batch_profiler` | **0 条** |
| `factor_pool_classifier` 判定 | 71 个因子**全部 frozen**（`min_trade_dates=200` vs 实际最多 11） |

### 回测与策略

| 项目 | 状态 |
|---|---|
| `strategy.backtest_run` | **0 行**（平台内建路径从未运行） |
| 已落盘离线回测 | 5 组 summary：intent +7.83%、inverse ×3 +9.32%、短窗 -10.72% |
| 报告声称值 | +24.75% / 年化 12.20% / 夏普 0.556 / 回撤 -19.55% — **无对应落盘产出** |
| 报告参数敏感性 5 组（10/20/40 日、Top10/30） | **均未落盘** |
| 显著性检验 | `significance_test.py` 已实现，无任何结果文件落盘 |
| 2026-10-16 选股池次日 | 20 只中 17 只继续下跌，等权 -1.30%（已证伪） |
| 平台调仓频率 | 仅支持 `daily`（`strategy_research.py:274-279` 三道 fail-closed） |
| 平台回测行业中性 | **不支持**（`strategy_research.py:229-361` 不调用 PortfolioBuilder） |
| 平台分层回测 | **不支持**（仅因子诊断层有分层统计） |

### 偏差源

- **幸存者偏差**：`market.security` 7,728 只全部 `is_active=True`，`delist_date` 全 NULL。
- **ST 时点缺失**：`daily_bar.special_treatment_status` 1,972 / 325,774 非空（0.6%）。
- **涨跌停缺失**：`limit_up` / `limit_down` 非空 **0 行**，`tradability.py:26-28` 退化为「假定可交易」。
- **行业时点缺失**：`market.security_industry_history` **0 行**，行业因子全量回退当前标签；横截面中性化直接读 `market.security.industry`（当前标签，`repositories/market/security.py:98-104`），未接时点表。
- **size neutralize 默认版本错配已修复（2026-10-24）**：批量诊断的 service、API 与 CLI 默认值已统一为 `market_cap` / `v1`；调用方仍可显式覆盖。历史市值覆盖范围仍有限，尚不能据此宣称完整历史 IC 证据。
- **指数成分快照**：`market.index_constituent_snapshot` 120,343 行但 `snapshot_date` 仅 **1 个值**（2026-09-18），非历史成分序列。
- **估值快照**：`market.valuation_snapshot` 22,248 行 / **3 个交易日**（2026-09-18 ~ 09-24），非历史序列。
- **公司行为事件会计**未实现，回测区间命中即整次拒绝（`services/backtest.py:322-326`）。

## 行动分阶段

### P0 — 恢复可信基线（阻塞一切后续）

| # | 动作 | 说明 | 验收 |
|---|---|---|---|
| P0-1 | 修复温层历史日线继承 | 让 `20261021-1407` 或新 release 继承 `20261021-1045` 的 1066 万行历史；`latest_release_tag` 不应被字典序主导，应按「历史完整度」选取 | `WarmLayerStore.connect()` 读 `market.daily_bar` 得到 2483 交易日 |
| P0-2 | 重建 `market.prices_qfq` 视图 | 用 `market.daily_bar(none)` × `market.adjustment_factor` 物化前复权价，并纳入温层导出 | 回测脚本 `low_price_rebound_backtest.py` 可跑 2 年 |
| P0-3 | 回测报告数字对账 | 定位 +24.75% 的来源（报告 vs 落盘 +7.83%），修正 `aiDoc/data/20261019-low-price-rebound-backtest.md`，或补齐 5 组参数敏感性与显著性结果落盘 | 报告数字 = 落盘 JSON 数字 |
| P0-4 | 产物纳入版本控制 | **已完成（2026-10-27）**：唯一可核验的 intent 运行四类产物均已在版本控制中，并由 `deliverables/research/backtests/20261020-low-price-rebound-intent-manifest.json` 锁定路径、大小与 SHA-256；该清单仅证明受限研究证据的一致性，不补足敏感性、显著性或交易可得性缺口 | manifest 回归测试校验 equity / picks / trades / summary 四件套及核心指标 |

### P1 — 产出第一张因子有效性证据表

| # | 动作 | 说明 |
|---|---|---|
| P1-1 | 修复 `market_cap` 版本 | **已完成（2026-10-24）**：service、API、CLI 默认统一为 `v1`，使新批次的 `industry_size_neutral` 可读取市值输入；不回写旧批次结果 |
| P1-2 | 历史因子值回填 | 依据 P0-1 的历史日线，回填 3-5 年价量类因子（18 个因子，依赖仅 daily_bar，可立即算） |
| P1-3 | 跑批量截面诊断 | `POST /api/v1/factors/batch-profiles`，落库 `factor.factor_profile` |
| P1-4 | 因子池分级复核 | 满 200 交易日后重跑 `classify_factor_pool.py`，产出核心池名单 |
| P1-5 | 平台路径首次运行 | 用 `POST /api/v1/strategy-research/factor-selection/backtests` 跑通一次，`strategy.backtest_run` 从 0 变非 0 |

**P1 的判据**（对齐 `quant-factor-research` 方法论）：单因子 RankIC > 0.01（当前 `factor_pool_classifier` 默认阈值）且方向正率 > 55%；IC > 0.03 视为有基本预测力；组合只取 5-10 个强因子，不堆 71 个。

### P2 — 补齐偏差源，让收益数字可信

| # | 动作 | 优先级理由 |
|---|---|---|
| P2-1 | 涨跌停价格回填 | **2026-10-24 控制面已回填**：`backfill_price_limits.py` 用 `derive_price_limits`（与温层读路径同一实现）填充 315,919/325,774（97%）`limit_up/limit_down`，跳过非股票与无板块行；温层读路径此前已即时推导（回测数字已含约束），本次使 paper 执行链路与后续温层导出也生效。ST 带宽用 name 前缀近似当前期（历史期偏宽松，脚本头部披露） |
| P2-2 | ST / 退市时点表 | 0.6% 覆盖率 + 0 退市股 = 幸存者偏差。**数据源卡死**：HiThink/Eastmoney/SDK 均无 ST 历史、退市时点、曾用名接口，本地不可修复；等新数据源接入（`security_status_event` 表与仓储已就绪） |
| P2-3 | 行业时点标签 | **2026-10-24 首切片已回填**：`backfill_industry_history.py` 为 5,579 只有当前标签的股票写入 `effective_from=list_date（或温层首条 bar）→ NULL` 区间（source=`current_label_backfill_20261024`），`industries_as_of` PIT 读路径与 `industry_factors` 的 PIT 分支全历史命中；这是「当前标签回填」近似（假设行业从未变更），真实行业变更史仍需数据源 |
| P2-4 | 历史 universe | 用 `index_constituent_snapshot` 扩展为多日期成分序列，回测按调仓日取成分 |
| P2-5 | 估值历史序列 | **2026-10-26 已交付首切片**：东财 `RPT_VALUEANALYSIS_DET` 补采 2024-05-01 起的估值历史序列，发布为温层 Parquet 研究表 `research.valuation_history`（只存在于 Parquet、无 ORM 模型、无 Alembic 迁移、不在控制面），并新增 `scripts/factors/compute_value_factor_ic.py` 计算 `value_pe_ttm` / `value_pb_mrq` / `value_earnings_yield` 的逐日 IC 与 RankIC 落 `factor.factor_profile`。双闸门为价格零容差一致 + 股票池覆盖 ≥95%（分母只含 `security_type='stock'`）+ 重复键拒收。**口径限制**：全部行 `pit_verified=false`（今天采集的历史数据），`pb_mrq` 按报告期末切换、最前视 120 天因而不可作可交易证据；`close` / `pe_ttm` / `ps_ttm` / 股本市值类为真 PIT。详见 `aiDoc/data/20261026-valuation-history-backfill.md` |
| P2-2（补充） | ST / 退市时点表 | **2026-10-26 部分解除**：`special_treatment_status` 曾无任何数据源写入而恒为 NULL，导致初筛把「未知」当「受限」、连续 83 次运行 0 候选；现由证券简称派生并回填控制面（个股 200 只 ST + 1 只退市），阻断已解除。但**历史时点仍不可得**（供应商历史行返回当前简称），P2-2 的时点表目标未完成 |
| P2-3（补充） | 行业时点标签 | **2026-10-26 复核**：`security_industry_history` 实为 5,579 行而非 0 行，但仍是「当前标签回填」（`source=current_label_backfill_20261024`），**不是**时点标签；供应商历史行的 `BOARD_NAME` 亦为当前值（2018 vs 2026 变化数 = 0），历史行业分类不可得 |

### P3 — 从「单策略回测」升级到「可交易收益」

| # | 动作 | 说明 |
|---|---|---|
| P3-1 | 回测路径接 PortfolioBuilder | **2026-10-23 已完成首个切片**：`FactorSelectionBacktestRequest`/`RollingFactorSelectionBacktestRequest` 新增可选 `portfolio_constraints`（单标的上限/行业上限/现金留存率/证券类型预算），引擎每个执行日将到期目标连当前持仓一起过 `PortfolioBuilder`（proportional 缩放），回测与 paper 链路约束同源；行业标签暂用 `market.security` 当前值（时点历史见 P2-3），风格/TE/波动率预算仍只在 paper 路径（需因子历史 join） |
| P3-2 | 支持多日调仓 | **2026-10-23 已完成（含 T2 评审修复）**：`rebalance_rule` 支持 `daily/weekly/monthly/every_n_trading_days`（后者配 `rebalance_interval`，如 20 交易日）。调仓日以 `decision_dates` 传入策略决策层（`previous_symbols` 沿调仓链传递），**不是**事后过滤信号——首版事后过滤会丢失周期内退出信号形成僵尸持仓（T2 评审 P0，已修复并有换股回归测试锁定）；T+1 执行语义不变；非日频仅支持 SH 交易所（HK 显式拒绝，待按所实现调仓日历）；research contract 与可比参数键同步落盘 |
| P3-3 | 分层回测入口 | 引擎层支持 quantile 组合，替代当前仅诊断层的分层统计 |
| P3-4 | 平台内训练选参 | `training_artifact` 表已建但 0 行，内容目前只是训练期因子快照 |
| P3-5 | 组合收益曲线 | 多窗口拼接需计入换手切换成本（`hard-gates-execution-plan.md:147` 已标 P1 未关闭） |

## 明确不做（收益/成本比不划算）

- **实盘自动化交易（永久不在项目范围）**：本项目不连接券商；当前任何策略的收益数字也未经偏差修正。
- **新增因子族**：71 个因子的 IC 证据仍为 0。加因子前先出证据表。
- **复杂前端**：`frontend/src/pages` 仅 5 个页面，V6 写侧重跑仍是禁用占位，对收益无直接贡献。
- **分钟线 / Tick / 高频**：路线图已明确暂缓。

## 收益最大化路径（回答「怎样最大化收益」）

按对最终收益的影响排序：

1. **让数字变真**（P0）— 收益不是算出来的，是修出来的。回撤 -24.33% 而非报告的 -19.55%、年化 4.00% 而非 12.20%，差的不是策略，是口径。
2. **让因子可被评估**（P1）— 71 个因子一次都没被检验过。批量诊断跑一次，24 小时内就能知道哪些因子值得进组合。
3. **让偏差被扣除**（P2）— 涨跌停与 ST 缺失会系统性高估收益，尤其影响低价超跌类策略（这些恰恰是最容易涨跌停的票）。
4. **让约束进回测**（P3）— 行业/风格/换手约束不进回测，paper 链路的风险预算在研究阶段形同虚设。

### 策略层面的高价值方向

基于当前唯二可验证的研究：

- **低价超跌反弹**：落盘 2 年 +7.83% / 年化 4.00% / 夏普 0.207 / 回撤 -24.33% / 超额 +5.73%。绝对收益尚可但夏普极低，问题在回撤与换手（年换手 9.94 倍）。**降换手、提胜率**比加信号更有效。
- **2026-10-16 选股池次日 -1.30%**：该逻辑已被短期证伪，不应作为主线。
- **已具备但未用上的组合能力**：84 个 spec 因子、60 个 API、组合风险预算四约束（行业/风格/跟踪误差/波动率）全部就绪，但从未在真实回测中组合过。**「5-10 个强因子等权/IC 加权 + 行业中性 + 低换手」是当前投入产出比最高的研究配置。**

### 预期收益区间

- **短期（1-2 周）**：P0 全部完成后，2 年回测可复现，数字可信。收益预期 = 真实的 +4% 年化，而非报告的 +12%。
- **中期（1-2 月）**：P1 完成后得到第一张 71 因子 IC 表 + 因子池分级名单。此时才具备「选因子」的决策依据。
- **长期（3-6 月）**：P2+P3 完成后，回测-归因-组合-风控-持仓推演全线打通，具备稳定选股与持仓建议的产出能力。届时可谈策略收益，但无法事前承诺数值。

## 风险提示

- 上述路径**不保证正收益**。P1 的 IC 表可能显示大部分因子无效——这本身就是高价值结论，能避免在无效因子上继续投入。
- 涨跌幅/ST/涨跌停数据回填受外部数据源可得性限制，可能只能做到部分覆盖。
- 收益数字从「报告 +12.2% 年化」修正到「落盘 +4.0% 年化」是**下调**而非上调，目的是让决策基于真实值。

## 文档同步

本文件为新增计划文档（`aiDoc/plans/20261021-1708-research-output-maximization-plan.md`）。后续 P0 各项落地时，需同步更新 `aiDoc/plans/roadmap.md` 当前状态段。
