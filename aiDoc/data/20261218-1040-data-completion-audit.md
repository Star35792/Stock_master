---
doc_type: analysis
status: snapshot
as_of: 2026-12-18
superseded_by:
  - data/20261218-1417-factor-ic-evidence-backfill-complete.md
note: >-
  数据补全盘点：精确核查 daily_bar / 估值温层 / 调整因子 / 因子 IC 证据的当前
  覆盖状态，产出可执行的补数据清单。源自「优化方向」判断——项目方法论已远超
  数据可支撑程度，第一杠杆是把证据地基喂饱，而非引入新算法。
  其中 §0/§4「10 个因子有 IC 证据、其余 9 域 0 证据」的结论已因
  2026-12-18 的 IC 证据全量补跑而过时（现已 51 个因子有证据），
  见取代文档；本文其余数据面（daily_bar/估值/调整因子）结论仍有效。
---

# 数据补全盘点（截至 2026-12-18）

> 本文是「该往哪优化」结论的落地第一步。核查了四个数据面的真实覆盖状态，
> 结论是：**项目最该补的不是算法，是证据量**——82/122 个定义因子只有 10 个
> 跑出 IC 证据，且几乎全集中在价量风险与估值两域。

## 0. 结论先行

| 数据面 | 当前状态 | 缺口 | 优先级 |
| --- | --- | --- | --- |
| daily_bar（未复权） | 停在 2026-12-10 | 之后 45 个交易日未入库 | P0 |
| 估值温层 valuation_snapshot | 停在 2026-11-11 | 缺近 1 个月 | P1 |
| 调整因子 adjustment_factor | 停在 2026-11-20 | 缺近 1 个月 | P1 |
| 因子 IC 证据 | 10 个因子名有证据，全集中在价量/估值 | 其余 7 域近 0 证据 | P0（结构缺口） |

**核心洞察**：`factor_definition` 有 122 条定义（11 个 category 全覆盖），
但只有 10 个因子名真正算出了 `rank_ic` 证据，且这 10 个几乎全部属于
`price_volume_risk`（价量风险）和 `valuation`（估值）两域。**项目 11 域 82
因子是「定义齐、证据空」的状态**——方法论跑在前，数据没跟上。

## 1. daily_bar（未复权行情）—— P0

- `market.daily_bar` 最新 `trade_date = 2026-12-10`，`adjust_type='none'` 唯一，
  行数 469,186。
- `market.trading_calendar` 最新 `2026-12-31`，即 **2026-12-10 之后还有 45 个
  交易日未入库**（日历已覆盖到月末，行情落后）。
- **影响**：daily_bar 是全部因子的分母与价格宇宙；它停更一天，所有因子
  coverage 与 IC 都停在旧截面。这是**最优先、收益最大、风险最低**的一件补全。
- **动作**：跑行情回补脚本，把 daily_bar(none) 从 2026-12-10 补到最新收盘。

## 2. 估值温层 valuation_snapshot —— P1

- `market.valuation_snapshot` 最新 `trade_date = 2026-11-11`，行数 38,941。
- **影响**：`value_pe_ttm`、`value_earnings_yield`、`value_pb_mrq` 等估值因子
  依赖它；停更近 1 个月，估值因子（项目少数有证据的因子之一）正在失去新鲜度。
- **动作**：补估值快照到最新，并核对 TTM 财务的公告时点可得性（PIT 口径）。

## 3. 调整因子 adjustment_factor —— P1

- `market.adjustment_factor` 最新 `trade_date = 2026-11-20`。
- **影响**：qfq/hfq 复权序列依赖它；停更会拖累 `v2-qfq-2y` 等复权因子版本。
- **动作**：补调整因子到最新，与 daily_bar 补全同步做，避免复权因子用旧因子算新价。

## 4. 因子 IC 证据 —— P0（结构性缺口，最该被看见）

实际核查（`read_profiles(2026-12-18)`）：

- 共 **10 个因子名、19 个版本**有 `factor_profile`，且 10 个因子的 `rank_ic`
  证据**均非空**（记忆里「六族因子 IC 证据 0 条」已过时，实际已补上）。
- 覆盖天数：min=109、中位=483、max=595；≥500 天的版本只有 5 个。

**10 个有证据的因子，全集中在两个 category：**

| category | 有证据的因子 |
| --- | --- |
| price_volume_risk（价量风险） | downside_volatility_20、liquidity_20、max_drawdown_20、momentum_20、momentum_60、volatility_20、volume_stability_20 |
| valuation（估值） | value_earnings_yield、value_pb_mrq、value_pe_ttm |

**其余 9 个 category（financial_health、fundamental_quality、industry_prosperity、
macro、policy、sentiment、earnings_revision、capital_flow）目前 0 个有 IC 证据的因子。**

`factor_definition` 表有 122 条定义，按 category 分布：price_volume_risk=48、
fundamental_quality=14、valuation=14、capital_flow=13、sentiment=11、macro=7、
financial_health=6、earnings_revision=5、industry_prosperity=3、policy=1。

**判断**：项目的「11 域 82 因子」是**定义齐、证据空**。真正能进核心池、能支撑
策略的，只有价量风险 + 估值两域的 10 个因子。这不是因子设计的问题，是**这些因子
依赖的数据（财务健康、基本面质量、行业景气、盈利预期、资金结构等）没有可信的
时点化历史**——与 `decision-factor-framework.md` 的「财务时点与历史市值是多个因子
域的共同前置依赖」结论一致。

## 5. 可执行的补数据顺序

1. **P0-a**：回补 `daily_bar(none)` 从 2026-12-10 到最新（45 交易日）。
2. **P0-b**：为其余 9 域因子补齐可信的时点化数据源，使至少每个域有 1 个因子
   能算出 IC 证据。优先 `financial_health`、`fundamental_quality`（这两个是
   决策框架「六个公司与市场层因子域」的前两个，且是估值之外最基础的公司面）。
3. **P1-a**：补 `valuation_snapshot` 到最新，维持估值因子新鲜度。
4. **P1-b**：补 `adjustment_factor` 到最新，与 daily_bar 同步。

## 6. 本文边界

- 本文只盘点缺口与排序，**不改任何数据、不改因子口径、不触发回补**。实际回补
  需按 `aiDoc/data/source-ingestion-policy.md` 走 raw→market 血缘与审计。
- 「六族因子 IC 证据 0 条」这一历史记忆已在本轮核查中被证伪，实际 10 个因子
  证据均非空；真正缺口是「因子域覆盖不均」，而非「证据全空」。
