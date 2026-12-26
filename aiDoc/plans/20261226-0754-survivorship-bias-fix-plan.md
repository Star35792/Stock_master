---
doc_type: plan
status: current
as_of: 2026-12-26
note: >-
  幸存者偏差修复方案。基于 2026-12-26 数据现状侦察：退市日期与状态事件已补入主档
  （12-18 后），初判的「信达/东兴 2 条误标退市」经上交所公告核实为真实的吸收合并退市、
  数据正确无需修复；剩余工作为用时点还原能力重跑回测并把 survivorship_bias_resolved
  改为真实判定。T2 评审后再动工。
---

# 幸存者偏差修复方案：退市样本时点还原

## 背景与目标

`training_ic_v1` 样本外评审（[20261226-0747](../research/20261226-0747-training-ic-v1-oos-review.md)）
P0 第 1 条要求「补齐 PIT 与退市样本，按历史时点还原上市/退市/ST/停牌/行业/财务数据，
不能用当前股票池回看历史」。本方案给出该缺口的修复路径。

## 现状侦察结论（2026-12-26）

### 数据层：退市与状态数据已补入（经核实无错误）

| 事实源 | 现状 | 备注 |
| --- | --- | --- |
| `market.security.list_date` | 5,930 / 5,933 只股票有值 | 上市日期覆盖充分 |
| `market.security.delist_date` | 345 条 | `baostock_status` 源 337 条 + `hithink_finance` 源 8 条 |
| `market.security_status_event` | 345 退市 + 785 ST + 2,600 停牌 + 1,030 万 normal | 覆盖 2016-10-26 至 2026-12-21，PIT 状态唯一事实源 |
| `raw.vendor_snapshot.id=11234` | Tushare 退市证据 | 12-18 文档记载，仅用于覆盖审计 |

关键变化：`20261218-1458-dynamic-stock-universe-replay.md` 第 42 条曾记载「主档没有股票
退市日期、状态事件表为空」，导致当时区间内退市的 94 个原代码均未匹配。**截至 12-26 这两处
数据已补入**（12-18 至 12-26 之间由 baostock_status / hithink 采集入库），但尚未用新数据
重跑时点还原回测。

### 数据质量核实：信达/东兴非误标，而是真实吸收合并退市

初判怀疑「信达证券/东兴证券被 hithink 误标退市」，经上交所官方公告核实**推翻**——两条
数据完全正确：

| 代码 | 名称 | delist_date | 来源 | 核实结论 |
| --- | --- | --- | --- | --- |
| 601059.SH | 信达证券 | 2026-10-19 | hithink_finance | **正确**，被中金公司换股吸收合并，10-19 终止上市 |
| 601198.SH | 东兴证券 | 2026-10-19 | hithink_finance | **正确**，同上，每 1 股换 0.4376 股中金公司 |
| 000562.SZ | 宏源证券 | 2015-01-26 | baostock_status | 正确（吸收合并 → 申万宏源） |
| 600837.SH | 海通证券 | 2025-03-04 | baostock_status | 正确（吸收合并 → 国泰海通） |

**核实依据（上交所公告，2026-12-26 检索）**：中金公司(601995)换股吸收合并东兴证券(601198)、
信达证券(601059)，证监会证监许可〔2026〕2377 号核准；9-8 公告合并、9-14 最后交易日、
9-15 起连续停牌、10-12 上交所决定终止上市（上证函〔2026〕3187/3129 号）、10-19 摘牌。
「无退无ST却带 delist_date」的股票（武钢股份、中国北车、招商地产、美的电器、白云山A、
中国重工、中航产融、玉龙股份、中航电测、德邦股份等）均为历史上真实的吸收合并/换股合并退市，
`delist_date` 字段语义为「证券终止上市（含吸收合并退市）」，数据一致可信。

**结论：无数据污染，步骤 1（修污染）撤销，不需要修改任何数据。**

### 消费层：时点还原能力已存在，未用新数据重跑

- `backend/scripts/research/dynamic_stock_universe.py`（VERSION `pv16-asof-v1`）已正确实现
  时点过滤：`trade_date >= list_date AND (delist_date IS NULL OR trade_date < delist_date)`，
  文档头明确 "Use market facts, never the whole-period exclusion set"。
- 生成 `stock-replay.json` 的 `replay_dynamic_stock_pool.py` 用的是基准 run #89-94 的
  **存档信号**（候选池在生成时就已定死），硬编码 `survivorship_bias_resolved=False`，
  本身不承担时点还原——它是"旧信号重放"，不是"时点池重算"。

## 修复方案（分两步，按依赖顺序）

### 步骤 1（已撤销）：~~修复 hithink 源 2 条误标退市~~

经上交所公告核实，信达/东兴为真实吸收合并退市，数据正确，**无需任何修改**。本步骤撤销，
不改动 `market.security` 任何字段。

### 步骤 2：用补齐后的退市数据重跑时点还原回测

- 复用 `dynamic_stock_universe.py` 的 `pv16-asof-v1` 实现，在 `delist_date` 已补齐（345 条，
  含真实吸收合并退市）的前提下重跑六窗（#89-94 同参数），验证：
  1. 区间内退市的原代码（12-18 记载的 94 个 + 后续补入的）能否进入历史候选池；
  2. 退市股在退市日之前的行情仍参与训练/选股/成交，退市日之后不再进入候选池；
  3. 对比「退市日期补齐前（12-18，delist_date 空）」与「补齐后」的时点池规模、训练摘要、
     信号与净值差异。
- 产出：新的时点还原回测证据文档（`aiDoc/research/`），含池规模、退市股命中数、净值对照与 SHA-256。

### 步骤 3：把 `survivorship_bias_resolved` 从硬编码 false 改为真实判定

- 在时点还原回测链路中，依据「本轮候选池是否按 `list_date`/`delist_date` + `security_status_event`
  做了时点还原」动态计算该标记，而非硬编码 false。
- 保留 fail-closed：若退市/状态数据在目标区间不完整，仍回落为 false 并注明缺口原因。

## 验收口径

1. 步骤 2 后：时点还原回测能报告「区间内退市股票 X 只，其中进入历史候选池 Y 只」，
   且退市股在退市日之前的行情被正确消费、之后被正确排除；吸收合并退市股（信达/东兴/海通等）
   在退市日前正常参与、退市日后正确剔除。
2. 步骤 3 后：新回测产物 `survivorship_bias_resolved` 为 true 当且仅当时点还原已生效且数据完整，
   否则 false 并附缺口原因；旧产物保持 false 不被篡改。

## 变更分级与后续

- 属 **T2**（数据契约与血缘、回测假设、退市样本口径）。原步骤 1 的数据修复经核实后撤销
  （数据正确无需改动）；步骤 2/3 涉及回测口径与产物血缘，需评审确认后再动工。
- 本方案不触碰因子准入闸门、策略内核参数与 schema 变更（确需新增表/字段时另行 T2 评审）。
- 相关既有文档：
  - 被取代/更新：`aiDoc/research/20261218-1458-dynamic-stock-universe-replay.md`（其「主档无退市日期」
    结论已被本方案的数据现状更新）。
  - 数据源规范：`aiDoc/data/source-ingestion-policy.md`、`aiDoc/data/quality-validation-and-repair.md`。

## T2 评审材料（步骤 2/3，2026-12-26）

> 按 [决策与提交评审协议](decision-review-protocol.md) 生成。步骤 1（修污染）已撤销，本节评审对象为步骤 2/3。

### 变更目标与分级

T2。触发条款：修改回测假设（幸存者偏差口径）、数据血缘（`delist_date`/`security_status_event` 消费）、
金融语义（退市样本时点还原）；涉及 `raw -> market -> factor -> research/backtest` 链路的时点资格。

### 触发原因

`training_ic_v1` 样本外评审 P0 第 1 条要求补齐退市样本时点还原；现状侦察确认数据已补入但回测
链路未消费（`replay_dynamic_stock_pool.py` 硬编码 `survivorship_bias_resolved=false`），需打通。

### 当前阶段与近期优先级

roadmap「推荐近期执行顺序」：研究可信基线维护与 V4 后续研究编排之下；本方案属研究层只读能力，
不改因子准入闸门与策略内核。

### 受影响模块与文档

- 代码：`backend/scripts/research/dynamic_stock_universe.py`（重跑消费）、
  `backend/scripts/research/replay_dynamic_stock_pool.py`（步骤 3 改硬编码判定）。
- 文档：`aiDoc/research/`（新回测证据文档）、`aiDoc/research/20261218-1458-dynamic-stock-universe-replay.md`
  （状态更新）、`aiDoc/plans/roadmap.md`（进度记录）、本方案文档。
- 数据库：主库只读消费 `market.security` / `market.security_status_event`；无 schema/迁移变更。

### 评审触发条件与选择理由

触发「改变回测假设、数据血缘、金融语义」→ 需金融行业专家独立复核；同时涉及数据库只读消费
与数据一致性，由数据库专家复核。两角色独立复核结论见下方「独立复核结论」。

### 独立复核结论

（待回填：金融行业专家 + 数据库专家独立复核文本）

### 主代理自查及独立性缺口

- 时点过滤实现复核：`dynamic_stock_universe.py` `build_history` 的 `observed` 视图使用
  `trade_date >= list_date AND (delist_date IS NULL OR trade_date < delist_date)`，退市日边界为
  `trade_date < delist_date`（退市日当日即排除，正确——摘牌日不可交易）。
- 存疑点：信达/东兴最后交易日 2026-09-14，`delist_date=2026-10-19`，二者之间存在约 22 个
  交易日的停牌空窗（9-15 至 10-16 `suspended`，10-20 起 `delisted`）。时点过滤在停牌期不产生
  新 bar，退市日后被 lifetime 条件排除，逻辑一致。
- 独立性缺口：主代理同时承担方案起草与自查，独立性以两角色子代理独立复核补足；无未复核领域。

### 金融硬检查

| 检查项 | 结论 |
| --- | --- |
| raw -> market -> factor 血缘 | 通过：退市数据经 `collect_delist_evidence` / `collect_baostock_status_history` 入 raw 后发布至 market，来源（baostock_status/hithink_finance/tushare）可追溯 |
| 未来函数 | 通过：时点过滤只用 `list_date`/`delist_date`（历史事实），`dynamic_stock_universe.py` 明确「never the whole-period exclusion set」；训练窗末日不产生跨窗 IC 观测 |
| 复权/公司行为 | 通过（沿用）：`adjustments` 表按除权日前收盘与条款计算 Decimal 倍率，缺条款配股断序列不删除历史 |
| 停牌/涨跌停 | 部分通过：`security_status_event` 提供停牌时点；涨跌停参考价缺口（27.3 万行）属另一独立问题，本方案不处理 |
| 上市退市/幸存者偏差 | 待验证：步骤 2 即为此目的，验收口径见上文 |
| 金融行业口径 | 通过：方案不引入金融指标计算，只改候选池时点还原 |
| 回测费用/滑点/容量 | 通过（沿用）：`a_share_cost_v1` 与单边 2 bp 滑点不变，容量未证声明保留 |
| 样本外/滚动验证 | 通过（沿用）：六窗滚动 walk-forward 结构不变 |
| 可复现性 | 通过：重跑产物含池规模、退市股命中数、净值对照与 SHA-256，可与 12-18 基线比对 |
| 人工确认/审计 | 通过：研究层只读，不写回策略/订单/运行 |

### P0/P1 阻断项

- P0：无。
- P1：无（数据已核实无错误；步骤 2 为只读重跑，不引入新数据写操作）。

### P2 优化建议（最多 3 条）

1. （后续候选）退市日边界 `trade_date < delist_date` 与交易所摘牌日公告口径的细微差异（摘牌日
   当日是否可交易）可在步骤 2 重跑证据中抽样人工核对 2 只退市股。
2. （后续候选）`security_status_event` 与 `security.delist_date` 双源的时点一致性可做一次全量
   对账（345 只退市股的事件-主档交叉验证）。
3. （后续候选）`replay_dynamic_stock_pool.py` 与 `dynamic_stock_universe.py` 的时点还原逻辑
   长期看应收敛为共享模块，避免两套候选池口径漂移。

### 测试与验证

- 步骤 2 重跑后以 12-18 基线为对照：六窗池规模、训练摘要、信号、净值哈希与退市股命中数；
  吸收合并退市股（信达/东兴/海通等）在退市日前正常参与、退市日后正确剔除。
- 步骤 3 以新旧产物并存验证：新产物 `survivorship_bias_resolved=true` 仅在时点还原生效且数据
  完整时出现；旧产物保持 false 不被篡改。

### 文档同步

- 步骤 2 完成后新增 `aiDoc/research/` 回测证据文档；更新 `20261218-1458-dynamic-stock-universe-replay.md`
  的 frontmatter（`status`/`superseded_by`/`note`）；重跑 `scripts/doc_status_index.py`。
- roadmap「推荐近期执行顺序」记录步骤 2/3 进度。

### 明确不做

- 不修改 `market.security` 任何字段（步骤 1 撤销）。
- 不改因子准入闸门、策略内核参数、`a_share_cost_v1`、schema/迁移。
- 不处理涨跌停参考价缺口（另一独立 P0 项）。
- 不写回策略/运行/订单；研究产物与回测引擎存量数据保持只读。
