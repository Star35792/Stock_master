---
doc_type: plan
status: current
as_of: 2026-12-26
note: >-
  幸存者偏差修复方案。基于 2026-12-26 数据现状侦察：退市日期与状态事件已补入主档
  （12-18 后），初判的「信达/东兴 2 条误标退市」经上交所公告核实为真实的吸收合并退市、
  数据正确无需修复。数据库专家独立复核发现 P0 阻断：退市股历史日线全平台缺失
  （回测窗口内 95 只退市股 bar 数为 0），时点还原候选池 inner join daily_bar，
  补 delist_date 仍无法让退市股入池。金融行业专家独立复核（第二次运行成功）补齐
  独立性缺口，另发现 4 项 P1：吸收合并权益转换未建模、LTD 截止口径、回补血缘与
  复权口径、验收口径不足以为 true 的充分条件。方案已重构为前置数据回补 → 重跑 →
  改真实判定，P0 与相关 P1 关闭前不得动工。2026-12-26 用户确认 P0-1「仅窗口内」
  口径与 L0 ≥0.95 阈值并授权步骤 2 动工；4 项 P1 已收紧为可执行方案，按
  「步骤 2 只做数据层、步骤 3/4 再闭合」处理，不阻断数据层回补。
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

**决定性缺口（[数据库专家独立复核](#独立复核结论) 发现，主代理只读复核确认）：退市股历史行情
全平台缺失。** `market.daily_bar` 中 345 只退市股仅 8 只有 bar，且这 8 只全是 2026-08 行情采集
启动后新退市的股票（`*ST岭南`/`*ST清越`/`*ST卓然`/`*ST萃华`/`*ST元道`/`*ST康佳A`/
信达/东兴，bar 起点均为 2026-08-14）；回测窗口（2022-01-01～2024-04-23）内退市的 **95 只，
bar 数为 0**，温层 Parquet（`20261021-1800`）抽样 10 只同样 0 条。`dynamic_stock_universe.py`
的 `observed` 视图 inner join `daily_bar`，无 bar 即不可能入池——**幸存者偏差刻在行情层**，
补 `delist_date` 不能让其进入候选池，重跑结果将与 12-18 完全一致，原验收第 1 条 Y=0。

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

### 消费层：时点还原能力已存在，但被行情层缺口卡住

- `backend/scripts/research/dynamic_stock_universe.py`（VERSION `pv16-asof-v1`）已正确实现
  时点过滤：`trade_date >= list_date AND (delist_date IS NULL OR trade_date < delist_date)`，
  文档头明确 "Use market facts, never the whole-period exclusion set"。但 `observed` 视图
  从 `market.daily_bar` inner join 取价，退市股无 bar 时该条件无从生效。
- 生成 `stock-replay.json` 的 `replay_dynamic_stock_pool.py` 用的是基准 run #89-94 的
  **存档信号**（候选池在生成时就已定死），硬编码 `survivorship_bias_resolved=False`，
  本身不承担时点还原——它是"旧信号重放"，不是"时点池重算"。
- 口径澄清（[数据库专家 P2](#独立复核结论)）：`security_status_event` 实际只被 `StatusAudit`
  （`backend/app/backtest/stock_status_audit.py` 路径族）消费，候选池的可交易判定用的是
  `daily_bar.is_suspended` / `special_treatment_status`；本方案不改动这两者的职责边界。

## 修复方案（分三步，按依赖顺序，P0 阻断未关闭）

### 步骤 1（已撤销）：~~修复 hithink 源 2 条误标退市~~

经上交所公告核实，信达/东兴为真实吸收合并退市，数据正确，**无需任何修改**。本步骤撤销，
不改动 `market.security` 任何字段。

### 步骤 2（新增前置，P0 阻断项）：回补退市股历史日线

- **目标**：让回测窗口内退市的 95 只（以及窗口外但需覆盖的其余退市股）在退市日之前的历史
  行情进入 `raw` → `market.daily_bar` → 温层 Parquet，使 `observed` 视图能真正取到价。
- **范围**：以 `market.security.delist_date` 为清单，按回测窗口（2022-01-01～2024-04-23）与
  温层父发布 `20261021-1800` 的区间取交集；外部数据源沿用项目已接入的 baostock / AKShare /
  Tushare 退市股历史行情接口，先进 `raw` 留痕并保留来源、抓取时间、哈希与质量状态。
- **口径**：不得用当前股票池回看历史；退市股历史行情按 PIT 时点发布，与 `delist_date`（更宜
  **最后交易日 LTD**）对齐，回补上界 `max(trade_date) < delist_date` 并断言，防退市后信息混入；
  `quality_status`/停牌/ST 不得用当前值回填，须按 `security_status_event` 的 PIT 快照给出
  `is_suspended`/`special_treatment_status`，否则停牌空窗可能被写成可交易 bar；复权口径沿用
  `adjust_type='none'` 的可信日线，**且须留痕外部源的复权参数**（默认常返复权价，冒名 `none`
  会双重复权）。
- **同期回补**：退市股的 `actions` / `invalid_rights`（公司行为与无效配股条款）须与日线同期
  回补，否则 ASOF 倍率错、序列断裂并悄悄降低入池数 Y；与既有 8 只新退市股 bar（起点
  2026-08-14）重叠须幂等去重，避免触发 ambiguous bar 断言；温层重导出改变 `control_digest`/
  哈希，须与 12-18 基线分离血缘。
- **分类**：按 `delist_reason` 区分「强制退市 / 主动退市 / 吸收合并退市」，供步骤 3 处理存续方
  权益转换（换股合并不是清算，权益按比价延续）。
- **验收**：新增 raw 批次可复核（来源、抓取时间、哈希、复权参数、质量状态）；`market.daily_bar`
  中「回测窗口内退市股」有 bar 的数量从 0 升至覆盖清单目标值并给逐只缺失原因；温层重导出后
  抽样分区的行数与 manifest SHA-256 核对。
- **分级**：涉及 `raw -> market` 数据批量写入、温层重导出与数据契约，**本身属 T2**，须单独
  评审（含数据库专家复核存储容量/写锁/失败恢复）后动工；不关闭此 P0 则步骤 3、4 无意义。
- **专项方案**：[步骤 2 专项 T2：退市股历史日线回补](20261226-0814-delisted-history-backfill-t2.md)
  已完成技术侦察与数据库专家独立复核——Tushare `daily` 端点 4/4 有界窗口实测可取到退市股
  历史 OHLCV（状态类端点被 `provider_rejected`，PIT 状态改由 `security_status_event` 提供）；
  回测实际读取的温层 2022-2024 分区（108 文件 / 375 万行）95 只退市股 0 行；父发布
  10,668,757 行 / 385.8 MB、基线 `excluded_symbols: 4473`。复核结论「有条件通过」，
  发现 **P0-1**（范围口径矛盾，已裁决「仅窗口内」并重算）、**P0-2**（温层重导出消费链未打通：
  `replay_dynamic_stock_pool.py` 硬编码 PARENT/BASELINE 不走 `WarmLayerStore`，需改 `prepare()`
  并做父链三键去重契约测试）及 P1-3~8（`delist_reason` 无 schema 落点、容量/恢复 runbook、
  cleanup 守卫定位、CTAS 丢序列默认值、dangling 状态）。方案已按复核重写，
  **P0-2 闭合且架构师复核补齐前不得动工**。

### 步骤 3：用补齐后的退市数据重跑时点还原回测

> 金融专家 4 项 P1 的可执行收紧条款（权益转换、LTD 截止、四层验收、回补口径承接）
> 见 [步骤 3/4 上游 P1 收紧方案](20261226-1705-upstream-p1-tightening-for-steps-3-4.md)；
> 该文只归档方案与只读证据，不改代码/数据/schema，不宣称 P1 已关闭。
> 首轮重跑（PIT 停牌日历校准 + 六窗完整回放）见
> [步骤 3 首轮重跑证据](../data/20261226-1835-delisted-replay-pit-suspension-calibration.md)：
> 六窗跑通，reference 组存档净值不变，dynamic 组累计收益 +0.8526% → -0.8167%；
> 4 项 P1 仍未全部关闭。

- 复用 `dynamic_stock_universe.py` 的 `pv16-asof-v1` 实现，在 `delist_date` 与退市股历史日线
  均已补齐的前提下重跑六窗（#89-94 同参数），验证：
  1. 区间内退市的原代码能否进入历史候选池（Y > 0）及清单覆盖率阈值；
  2. 退市股在 LTD 之前的行情仍参与训练/选股/成交，LTD 之后不再进入候选池；
  3. 退市股产生**因子 / 信号 / 成交三层计数**，及补齐前后六窗池规模/IC/净值差异非零且方向可解释；
  4. 注意 `replay_dynamic_stock_pool.py` 重放的是存档信号，补 bar 不会凭空产生退市股信号；
     本步骤应以 `dynamic_stock_universe.py` 的逐日池重算为准。
- **吸收合并权益转换**：现有 `adjustments` 仅支持 cash/bonus/mixed/rights，`verify_execution`
  禁止跨 `delist_date` 持仓，换股合并会被按最后收盘价无声平仓、漏记存续方权益。须按
  `delist_reason` 分类，或结转存续方持仓，或明确标注「未建模权益转换」并做影响上限测算，
  不得宣称无偏。
- 产出：新的时点还原回测证据文档（`aiDoc/research/`），含池规模、退市股命中数、三层计数、
  净值对照、影响上限测算与 SHA-256。

### 步骤 4：把 `survivorship_bias_resolved` 从硬编码 false 改为真实判定

> 判定函数契约（7 项输入、`..._reason`、fail-closed、两处硬编码 `:603`/`:629`、四类测试夹具）
> 见 [步骤 3/4 上游 P1 收紧方案](20261226-1705-upstream-p1-tightening-for-steps-3-4.md) §4；
> 判定须建立在 L0～L3 四层验收之上，不得由 `Y>0` 单独置真。

- 在时点还原回测链路中，依据「本轮候选池是否按 `list_date`/`delist_date` 做了时点还原、
  且窗口内退市股入池数 > 0 且其 bar 覆盖完整」动态计算该标记，而非硬编码 false。
- 保留 fail-closed：数据不完整时回落 false，并附 `..._reason` 字段区分新旧产物血缘
  （[数据库专家 P1](#独立复核结论)）。

## 验收口径

> 本节三条在 [步骤 3/4 上游 P1 收紧方案](20261226-1705-upstream-p1-tightening-for-steps-3-4.md) §3.3
> 细化为 L0～L3 四层验收与 true 的充分条件；术语与阈值随 P0-1 口径确认。

1. 步骤 2 后：回测窗口内退市股在 `market.daily_bar` 有历史 bar（**清单覆盖率阈值**，逐只给
   缺失原因），回补上界 `max(trade_date) < delist_date`（更宜 < LTD）有断言；bar 与既有 8 只
   新退市股重叠已幂等去重（无 ambiguous 断言触发）；温层重导出可复核且血缘与 12-18 基线分离；
   `actions`/`invalid_rights` 同期回补，PIT 状态未用当前值回填。
2. 步骤 3 后：时点还原回测能报告「区间内退市股票 X 只，其中进入历史候选池 Y 只（Y > 0）」，
   且给出**退市股产生因子 / 信号 / 成交三层计数**（有 bar ≠ 出因子 ≠ 出信号 ≠ 成交）；
   补齐前后六窗池规模/IC/净值差异非零且方向可解释；吸收合并退市股在 LTD 前正常参与、
   LTD 后正确剔除，权益转换按 `delist_reason` 分类处理或明确标注「未建模权益转换」并给出
   影响上限测算。
3. 步骤 4 后：新回测产物 `survivorship_bias_resolved` 为 true 当且仅当时点还原已生效、数据完整、
   覆盖率达标且三层计数与差异检验通过；否则 false 并附 `..._reason` 缺口原因；
   旧产物保持 false 不被篡改。

## 变更分级与后续

- 属 **T2**（数据契约与血缘、回测假设、退市样本口径）。原步骤 1 的数据修复经核实后撤销
  （数据正确无需改动）；新增的步骤 2（回补退市股历史日线）涉及 `raw -> market` 批量写入与温层
  重导出，须单独 T2 评审；步骤 3/4 涉及回测口径与产物血缘，需评审确认后再动工。
- **P0 阻断未关闭**：退市股历史行情缺失，按 [评审协议](decision-review-protocol.md) 第 4 节，
  P0 关闭前不得动工、不得提交代码变更。本轮仅归档方案与评审材料。
- 本方案不触碰因子准入闸门、策略内核参数与 schema 变更（确需新增表/字段时另行 T2 评审）。
- 相关既有文档：
  - 被取代/更新：`aiDoc/research/20261218-1458-dynamic-stock-universe-replay.md`（其「主档无退市日期」
    结论已被本方案的数据现状更新）。
  - 数据源规范：`aiDoc/data/source-ingestion-policy.md`、`aiDoc/data/quality-validation-and-repair.md`。

## T2 评审材料（步骤 2/3/4，2026-12-26）

> 按 [决策与提交评审协议](decision-review-protocol.md) 生成。步骤 1（修污染）已撤销；本节评审
> 对象为步骤 2/3/4。**独立复核已发现 P0 阻断，评审结论为「修正后提交」/禁止动工。**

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

- 代码：步骤 2 涉及 `backend/scripts/ingest/` 退市股历史行情采集与温层重导出；步骤 3
  `backend/scripts/research/dynamic_stock_universe.py`（重跑消费）；步骤 4
  `backend/scripts/research/replay_dynamic_stock_pool.py`（改硬编码判定）。
- 文档：`aiDoc/research/`（新回测证据文档）、`aiDoc/research/20261218-1458-dynamic-stock-universe-replay.md`
  （状态更新）、`aiDoc/data/`（数据源与回填策略）、`aiDoc/plans/roadmap.md`（进度记录）、本方案文档。
- 数据库：步骤 2 会**写** `raw` 与 `market.daily_bar` 并重导出温层 Parquet（需单独 T2 评审，
  覆盖容量、写锁与失败恢复）；步骤 3/4 只读消费。无 schema/迁移变更。

### 评审触发条件与选择理由

触发「改变回测假设、数据血缘、金融语义」→ 需金融行业专家独立复核；新增的步骤 2 触发
「`raw -> market` 批量写入、温层重导出」→ 需数据库专家独立复核（已完成并发现 P0）。
两角色结论与金融专家失败情况见下方「独立复核结论」。

### 独立复核结论

**数据库专家（独立复核，结论：阻断 / P0）**

- **P0 阻断：退市股历史行情全平台缺失，步骤 2（原方案）无法达成验收口径。** 主库只读核验：
  `market.daily_bar` 中 345 只退市股仅 8 只有 bar（均为 2026-08 后采集的新退市股）；回测窗口
  （2022-01-01～2024-04-23）内退市的 **95 只，bar 数为 0**。温层 Parquet（`20261021-1800`）
  抽样 10 只同样 0 条。`build_history` 的 `observed` 视图 inner join `daily_bar`，无 bar 即
  不可能入池——幸存者偏差刻在行情层，补 `delist_date` 不能让其进入候选池。重跑结果将与 12-18
  完全一致，验收第 1 条 Y=0。**方案需新增前置步骤：回补退市股历史日线（含温层重导出），
  本身属 T2。**（主代理已用只读查询独立确认此结论）
- 其余清单核验均通过：
  - 主档 ↔ 事件表零矛盾：345↔345 双向一致，446,443 条 `delisted` 快照行全部晚于 `delist_date`
    （起点=摘牌次日）；方案所称 345/785/2600 为去重股票数，与实测相符；事件覆盖
    2016-10-26～2026-12-21 ⊇ 回测窗口。
  - join 无扇出：`security.symbol`、`sessions.trade_date` 均唯一，且有 ambiguous bar 断言
    （`dynamic_stock_universe.py:71-74`）。
  - 重跑只读：双库 ATTACH READ_ONLY + 内存连接 + 结束复核 `control_digest`/文件哈希
    （`replay_dynamic_stock_pool.py:98-99,660-661`），失败不影响既有数据，无回退负担。
- P1：`survivorship_bias_resolved` 动态判定应 fail-closed 于「窗口内退市股入池数 > 0 且其 bar
  覆盖完整」，并建议加 `..._reason` 字段区分新旧产物血缘。**采纳**（已写入步骤 4）。
- P2：方案表述偏差——`security_status_event` 只被 `StatusAudit` 消费（`stock_status_audit.py`），
  候选池实际用 `daily_bar.is_suspended` / `special_treatment_status`。**采纳**（已写入消费层澄清）。
- P2：3 只股票 `list_date` 为 NULL（`920305.BJ` 云创退、`301698.SZ`、`920316.BJ`），NULL 比较会被
  静默排除出池。**待用户决策/后续候选**（不影响回测窗口内的退市股回补）。
- 建议补测试：断言无持仓跨越 `delist_date`（`verify_execution` 现有 lifetime 校验可扩展）。
  **采纳**（已写入测试与验证）。

**金融行业专家（独立复核，已补齐）**

> 首次运行因子代理 429 频率限制中断、未产出任何评审文本（未伪造）；第二次以恢复机制
> 重跑成功（2m46s），已补齐协议第 2 节独立性缺口，P1 独立性缺口关闭。结论为
> **有条件通过，附 4 项 P1**（幸存者偏差维持 P0 阻断）。

1. **时点正确性｜有条件通过 / P1**：`trade_date < delist_date` 排除摘牌当日正确
   （`dynamic_stock_universe.py:64`、`replay_dynamic_stock_pool.py:375` `(end and day>=end)` 一致）。
   但真正截止应是**最后交易日 LTD**（信达/东兴 9-14 vs 摘牌 10-19），回补必须按 PIT 给出
   `is_suspended`/`special_treatment_status`，否则停牌空窗可能被写成可交易 bar；`:66` `IS FALSE`
   对 NULL 属 fail-closed（安全但压低覆盖）。3 只 `list_date` NULL 被 `:63` 静默排除、`:375`
   `not start` 再兜底，不引入未来函数，仅反向轻微样本缺失（P2），应显式列清单而非静默。
2. **吸收合并｜有条件通过 / P1**：退市日前参与训练/成交是消除偏差的应有之义。缺口：
   换股合并不是清算而是**权益按比价延续**（东兴 1→0.4376 股中金），`adjustments` 仅支持
   cash/bonus/mixed/rights（`:97-101` 会抛 `unsupported adjustment`），`segment` 断序列
   （`:57-59,75-76`），`verify_execution` 又禁止跨 `delist_date` 持仓（`:375`），等于按最后收盘价
   **无声平仓并漏记存续方权益 → 新的系统性收益偏差**。须分类 `delist_reason`、以 LTD 为成交
   截止、结转存续方持仓或明确标注「未建模权益转换」并做影响上限测算，不得宣称无偏。
3. **回补口径｜有条件通过 / P1**：沿用 `adjust_type='none'` + 消费端 `adjustments` Decimal 倍率
   正确（`:65,:77-121`）。风险：外部源默认常返复权价，冒名 `none` 即双重复权 → 须留痕源复权
   参数/抓取时间/哈希；退市股 `actions`/`invalid_rights`（`:50-53,68-69,78-86`）未同期回补则
   ASOF 倍率错、序列断裂并悄悄降低 Y；回补系事后抓取，`quality_status`/停牌/ST 不得用当前值
   回填（可用 `security_status_event`，覆盖 2016-10-26 起 ⊇ 窗口）；与既有 8 只新退市股 bar
   （起点 2026-08-14）重叠需幂等去重以免触发 `:71-74` ambiguous 断言；温层重导出改变
   `control_digest`/哈希，须与 12-18 基线分离血缘。硬约束：回补上界 `max(trade_date) < delist_date`
   （更宜 < LTD）并断言，防退市后信息混入；`:391-395`、`:344-354` 已有 signal_date 与 eligible
   校验可挡未来成交。用「今日已知 345 只」作清单属 universe 定义，非信号层未来函数。
4. **验收口径｜阻断（作为 true 的充分条件）/ P1**：`Y>0` 且「bar 覆盖完整」仅为必要条件——
   1 只即可置真，未定义到交易日级，而 `:65-69` 会剔除停牌/非 trusted/非正价量/无效配股日，
   `:126-127` 另有 `HISTORY` 最小观测门槛，有 bar ≠ 出因子 ≠ 出信号 ≠ 成交；且
   `replay_dynamic_stock_pool.py` 重放的是**存档信号**，补 bar 不会凭空产生退市股信号。须扩为：
   清单覆盖率阈值 + 逐只缺失原因 + 退市股产生因子/信号/成交三层计数 + 补齐前后六窗池规模/IC/
   净值差异非零且方向可解释，否则 `survivorship_bias_resolved=true` 是过度声明、可能误导因子准入。
5. **金融硬检查**：未来函数「有条件通过 / P1」（补回补上界断言与 raw 血缘留痕）；停牌涨跌停
   「部分通过 / P1」（涨跌停参考价 27.3 万行缺口虽属另一问题，退市整理期/LTD 前恰是高风险区，
   须只读量化窗口内退市股暴露，不处理也需声明）；可交易性「有条件通过 / P1」（`:66-67,353-354,375`
   fail-closed 正确，但 `observed` 实际只见 `is_suspended`、未见 `special_treatment_status`，与
   消费层表述不一致，P2）；**幸存者偏差维持 P0 阻断**，步骤 2 完成仅消除数据层，第 2、4 点未
   闭合前金融口径仍属 P1 未闭合。

**复核结论**：本次复核已补齐协议第 2 节独立性缺口（P1 可关），但 P0 数据阻断不可关，
动工前须先完成步骤 2 单独 T2 评审，并关闭上述 P1。

### 主代理自查及独立性缺口

- 时点过滤实现复核：`dynamic_stock_universe.py` `build_history` 的 `observed` 视图使用
  `trade_date >= list_date AND (delist_date IS NULL OR trade_date < delist_date)`，退市日边界为
  `trade_date < delist_date`（退市日当日即排除，正确——摘牌日不可交易）。
- 存疑点：信达/东兴最后交易日 2026-09-14，`delist_date=2026-10-19`，二者之间存在约 22 个
  交易日的停牌空窗（9-15 至 10-16 `suspended`，10-20 起 `delisted`）。时点过滤在停牌期不产生
  新 bar，退市日后被 lifetime 条件排除，逻辑一致。
- **独立性缺口已关闭**：金融行业专家独立复核第二次运行成功产出完整结论，数据库专家亦已独立
  完成；两角色独立复核齐备，满足协议第 2 节最低复核要求。主代理同时承担方案起草与自查，
  独立性以两角色独立复核补足。

### 金融硬检查

| 检查项 | 结论 |
| --- | --- |
| raw -> market -> factor 血缘 | 通过：退市数据经 `collect_delist_evidence` / `collect_baostock_status_history` 入 raw 后发布至 market，来源（baostock_status/hithink_finance/tushare）可追溯 |
| 未来函数 | 有条件通过 / P1：时点过滤只用 `list_date`/`delist_date`（历史事实），明确「never the whole-period exclusion set」；训练窗末日不产生跨窗 IC 观测。**须补回补上界断言与 raw 血缘留痕**（金融专家） |
| 复权/公司行为 | 有条件通过 / P1：`adjustments` 表按除权日前收盘与条款计算 Decimal 倍率、缺条款配股断序列不删除历史；但**换股合并权益转换未建模**（`adjustments` 仅支持 cash/bonus/mixed/rights），须按 `delist_reason` 分类处理或标注未建模并测算影响上限；外部源复权参数须留痕防双重复权 |
| 停牌/涨跌停 | 部分通过 / P1：`security_status_event` 提供停牌时点；涨跌停参考价缺口（27.3 万行）属另一独立问题，但退市整理期/LTD 前恰是高风险区，须只读量化窗口内退市股暴露，不处理也需声明 |
| 上市退市/幸存者偏差 | **未验证 / P0 阻断**：退市股历史日线全平台缺失（窗口内 95 只 bar=0），时点还原无法入池；须先完成步骤 2 数据回补，验收口径见上文 |
| 金融行业口径 | 通过：方案不引入金融指标计算，只改候选池时点还原 |
| 回测费用/滑点/容量 | 通过（沿用）：`a_share_cost_v1` 与单边 2 bp 滑点不变，容量未证声明保留 |
| 样本外/滚动验证 | 通过（沿用）：六窗滚动 walk-forward 结构不变 |
| 可复现性 | 有条件通过：重跑产物含池规模、退市股命中数、三层计数、净值对照与 SHA-256，可与 12-18 基线比对；温层重导出改变 `control_digest`/哈希，须与 12-18 基线分离血缘 |
| 人工确认/审计 | 通过：步骤 3/4 研究层只读，不写回策略/订单/运行；步骤 2 数据回补须单独 T2 评审后实施 |
| 可交易性 | 有条件通过 / P1：`:66-67,353-354,375` fail-closed 正确，但 `observed` 实际只见 `is_suspended`、未见 `special_treatment_status`，与消费层表述不一致（P2） |

### P0/P1 阻断项

- **P0 阻断（数据库专家 + 金融专家一致，主代理复核确认）**：退市股历史日线全平台缺失。
  回测窗口内 95 只退市股 `market.daily_bar` bar=0，温层同样 0 条；`observed` 视图
  inner join `daily_bar`，补 `delist_date` 仍无法让退市股进入候选池。关闭方式：完成步骤 2
  （回补退市股历史日线 + 温层重导出，单独 T2 评审 + 数据库专家复核），并使窗口内退市股
  入池数 > 0 且 bar 覆盖完整。
- **P1（独立性缺口）已关闭**：金融行业专家独立复核第二次运行成功，两角色独立复核齐备。
- **P1（金融专家，未闭合）**：吸收合并退市的权益转换未建模——换股合并是权益按比价延续
  （东兴 1→0.4376 股中金），现有 `adjustments`/`verify_execution` 会按最后收盘价无声平仓并漏记
  存续方权益，形成新的系统性收益偏差。须分类 `delist_reason`、以 LTD 为成交截止、结转存续方
  持仓或明确标注「未建模权益转换」并做影响上限测算。
- **P1（金融专家，未闭合）**：`Y>0` + 「bar 覆盖完整」不足以作为 `survivorship_bias_resolved=true`
  的充分条件；须按扩展后的验收口径（覆盖率阈值 + 三层计数 + 差异可解释）闭合，否则属过度声明。
- **P1（金融专家，回补口径）**：外部源复权参数留痕、退市股 `actions`/`invalid_rights` 同期回补、
  PIT 状态不得用当前值回填、与既有 8 只新退市股 bar 幂等去重、温层血缘与 12-18 基线分离、
  回补上界 `max(trade_date) < delist_date`（更宜 < LTD）并断言。
- **P1（金融专家，可交易性）**：涨跌停参考价缺口在退市整理期/LTD 前属高风险区，须只读量化
  窗口内退市股暴露，不处理也需声明。
- P1（数据库专家建议，已采纳）：`survivorship_bias_resolved` 动态判定 fail-closed 于
  「窗口内退市股入池数 > 0 且 bar 覆盖完整」并加 `..._reason` 字段；金融专家进一步要求该判定
  必须建立在扩展验收口径之上。

### P2 优化建议（最多 3 条）

1. （后续候选）退市日边界 `trade_date < delist_date` 与交易所摘牌日公告口径的细微差异（摘牌日
   当日是否可交易）可在步骤 3 重跑证据中抽样人工核对 2 只退市股；金融专家指出真正截止应为 LTD。
2. （后续候选）3 只 `list_date` 为 NULL 的股票（`920305.BJ` 云创退、`301698.SZ`、`920316.BJ`）
   会被 NULL 比较静默排除出池（不引入未来函数，仅反向轻微样本缺失），应显式列清单而非静默。
3. （后续候选）`observed` 实际只见 `is_suspended`、未见 `special_treatment_status`，与消费层
   表述不一致；`replay_dynamic_stock_pool.py` 与 `dynamic_stock_universe.py` 的时点还原逻辑
   长期看应收敛为共享模块，避免两套候选池口径漂移。

### 测试与验证

- 步骤 2 后：新增 raw 批次行数、哈希、源复权参数与抓取时间可复核；`market.daily_bar` 中
  窗口内退市股有 bar 的数量从 0 升至覆盖率阈值并给逐只缺失原因；回补上界断言、幂等去重、
  `actions`/`invalid_rights` 同期回补与 PIT 状态不回填当前值均有校验；温层重导出抽样分区行数
  与 manifest SHA-256 核对、血缘与 12-18 基线分离。
- 步骤 3 重跑后以 12-18 基线为对照：六窗池规模、训练摘要、信号、净值哈希与退市股命中数、
  因子/信号/成交三层计数、补齐前后 IC/净值差异方向可解释；吸收合并退市股在 LTD 前正常参与、
  LTD 后正确剔除，权益转换按 `delist_reason` 处理或标注未建模并给出影响上限；补测试断言
  无持仓跨越 `delist_date`（扩展 `verify_execution` 现有 lifetime 校验）。
- 步骤 4 以新旧产物并存验证：新产物 `survivorship_bias_resolved=true` 仅在时点还原生效、数据
  完整且退市股入池数 > 0 时出现，否则 false 且 `..._reason` 有值；旧产物保持 false 不被篡改。

### 文档同步

- 步骤 2 完成后在 `aiDoc/data/` 记录退市股历史行情回填策略与血缘；步骤 3 完成后新增
  `aiDoc/research/` 回测证据文档；更新 `20261218-1458-dynamic-stock-universe-replay.md`
  的 frontmatter（`status`/`superseded_by`/`note`）；重跑 `scripts/doc_status_index.py`。
- roadmap「推荐近期执行顺序」记录步骤 2/3/4 进度与 P0 阻断状态。

### 明确不做

- 不修改 `market.security` 任何字段（步骤 1 撤销）。
- 不改因子准入闸门、策略内核参数、`a_share_cost_v1`、schema/迁移。
- 不处理涨跌停参考价缺口（另一独立 P0 项），但步骤 2 评审须只读量化窗口内退市股在该缺口的
  暴露并声明。
- 步骤 3/4 不写回策略/运行/订单；研究产物与回测引擎存量数据保持只读。
- **P0 与金融专家 4 项 P1 未关闭前不动工**（本轮仅归档文档；两角色独立复核已齐备）。
