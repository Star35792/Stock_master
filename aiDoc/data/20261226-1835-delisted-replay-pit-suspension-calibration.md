---
doc_type: evidence
status: current
as_of: 2026-12-26
note: >-
  步骤 3 首轮重跑证据：95 只退市股真正进入时点还原回测，用 PIT 停牌日历修复 #91 中断；
  reference 组存档净值不变，dynamic 组累计收益由 +0.8526% 变为 -0.8167%；
  不合成停牌 bar、不改引擎核心、不宣称 survivorship_bias_resolved。
---

# 退市股入池后的时点还原回测：PIT 停牌日历校准与六窗重跑证据

> 上游：[幸存者偏差修复方案](../plans/20261226-0754-survivorship-bias-fix-plan.md)、
> [步骤 2 专项 T2](../plans/20261226-0814-delisted-history-backfill-t2.md)、
> [步骤 3/4 上游 P1 收紧方案](../plans/20261226-1705-upstream-p1-tightening-for-steps-3-4.md)。
> 数据依据：[步骤 2 执行证据](20261226-1730-delisted-daily-backfill-execution-evidence.md)、
> [PIT 覆盖与涨跌停暴露](20261226-1656-delisted-window-pit-coverage-and-limit-exposure.md)、
> [95 只分类清单](20261226-1700-delisted-reason-classification-and-backfill-policy.md)。

## 1. 触发与授权

2026-12-26 用户指令「把退市股补上，重跑一遍回测看能不能补全」。步骤 2 已交付温层发布
`20261226-1755-delisted-daily-backfill`（父 `20261223-0926-checkpoint`，新增 21,518 个键），
但 `--release-tag` 完整回放在 #91 的 2023-05-05 中断。本轮修复该消费侧口径并重跑六窗，
**不新增数据、不改 schema、不改 `app/backtest/engine.py` 核心逻辑、不改判定标记**。

## 2. 诊断（只读，可复核）

`600767.SH`（退市运盛，`list_date=1996-11-15`、`delist_date=2023-06-29`）是 95 只之一，
回补 333 行到 LTD 2023-06-20。`market.security_status_event` 的 PIT 序列为：

| 区间 | 状态 | 交易日数 |
| --- | --- | --- |
| 2023-04-03 ~ 04-27 | `st` | 18 |
| 2023-04-28 ~ 05-30 | `suspended` | 20 |
| 2023-05-31 ~ 06-20 | `normal`（退市整理期） | 15 |
| 2023-06-21 ~ 06-29 | `suspended` | 5 |
| 2023-06-30 起 | `delisted` | — |

状态无同日冲突，来源均为 `baostock` 的 PIT 快照（batch 20266 / 20194），不是当前值回填。
#91 窗口 2023-04-26 ~ 2023-07-25 的信号里，`600767.SH` 于 04-26 以权重 0.05 入选、
04-27（LTD）买入，05-29 发出退出信号。回补按设计不写停牌 bar，
`frozen_marks()` 只 carry 前收最多 2 天，而 `WarmResearchReadRepository.load_execution_calendar()`
按交易所全局日历生成执行日，于是 `app/backtest/engine.py:363` 在 05-05 抛
`missing trusted held-position bar on open date 2023-05-05: 600767.SH`。
**根因是执行日历的个股状态假设，不是数据缺陷**；补齐退市股后它们首次入池才暴露。

## 3. 评审（T2 固定模板）

- **触发原因与分级**：T2（回测假设 / 核心金融计算的输入口径变化）。
- **项目现状**：步骤 2 数据层与温层发布已交付、默认发布回放与 `check_control()` 通过；
  步骤 3/4 上游 4 项 P1 已收紧为可执行条款但尚未实施关闭。
- **证据**：§2 的 PIT 序列、六窗信号只读重算、引擎 `last_close` 结算与 `_next_execution_date`
  语义、步骤 2 证据 §4 与 P1-2 条款。
- **风险等级**：中。改动只作用于 `replay_dynamic_stock_pool.py` 的 dynamic 组输入，
  control 组（存档信号）保持交易所日历不变；引擎、公共仓储、schema 与温层发布均不动。
- **阻断项（P0）**：无。不允许合成停牌 bar、不允许用未来函数指定 LTD 卖出日、
  不允许放宽 `missing trusted execution bar` 检查，三项均在契约测试中验证。
- **验证结果**：见 §5；六窗全通、reference 组哈希不变、6 项新契约测试与全量回归通过。
- **文档同步**：本文 + 专项方案 §4、上游方案 P1-2、修复方案步骤 3、roadmap、状态索引。
- **独立性缺口（如实标注）**：本轮为主代理自查与只读复核，未启动独立复核角色；
  上游金融专家 / 数据库专家 / 架构师的历史复核结论在各自文档中，不冒充本轮独立评审。

## 4. 实施（最小改动）

`backend/scripts/research/replay_dynamic_stock_pool.py`：

1. `pit_suspended_days(con, symbols, start, end)` 从 `control.market.security_status_event`
   读 `status IN ('suspended','delisted')` 的交易日，返回 `frozenset[(symbol, date)]`。
2. `tradable_calendar()` 纯函数按个股剔除这些交易日，保留交易所日顺序；
   `_market_groups()` 先保留原有 `calendar == test` 交易所日历断言，再按
   `exclude_suspended=True` 过滤，并断言过滤后无空日历。
3. `market_inputs()` 新增 `exclude_suspended` 开关；`run()` 只对 **dynamic 组**启用，
   `market_inputs(con, old, test)`（control 组）保持交易所日历不动。
4. `ReplayInputs.suspended_days` 把 PIT 证据透传到 `verify_execution()`：
   停牌日持仓若 `start <= day < delist_date` 且命中 PIT 停牌证据则放行
   （引擎已用 `last_close` 结算），否则仍走原有 marks / lifetime fail-closed 检查。
5. `--continuous` 路径的 `_compare_paths()` 另有一处 `_market_groups()` 直调，
   首轮漏传开关导致同一报错复现；已补齐 `exclude_suspended=True` 并加契约测试。

**不变量**：不合成任何停牌 bar；`DailyEventBacktestEngine` 的
`missing trusted held-position bar` 与 `missing trusted execution bar` 检查一字未改；
`_next_execution_date` 用过滤后的日历自然把卖单顺延到复牌日，不使用未来信息；
`check_control()` 与 `control_digest()` 不变。新增契约测试
`backend/tests/test_replay_suspended_calendar.py`（6 项）。

## 5. 验收结果

### 5.1 六窗完整重跑（`--release-tag 20261226-1755-delisted-daily-backfill`，EXIT=0）

| 窗口 | 池规模 旧→新 | dynamic 收益 旧→新 | 备注 |
| --- | --- | --- | --- |
| #89 | 4634/4667/4698 → 4680/4713/4743 | +9.4118% → +9.4118% | 不变 |
| #90 | 4742/4794/4858 → 4785/4835/4897 | -8.7313% → -6.4728% | 选股与信号变化 |
| #91 | 4873/4864/4877 → 4908/4863/4875 | +8.9678% → +4.5765% | `blocked=1`，见 5.2 |
| #92 | 4922/4998/5053 → 4920/5001/5055 | -6.9170% → -6.9170% | 不变 |
| #93 | 5100/5122/5125 → 5101/5122/5125 | +1.9199% → +1.9199% | 不变 |
| #94 | 5135/5166/5193 → 5133/5162/5188 | -2.3048% → -2.3048% | 不变 |

- **reference 组**：`equity_sha256=ca53cb3b…` 与存档完全一致，`check_control()` 六窗逐日净值比对通过。
- **dynamic 组**：累计 `total` 由 `0.008525793699807115314521321` 变为
  `-0.0081668951703316989814858433`（约 **-1.67 个百分点**），
  `equity_sha256` `2ae509cf…` → `cde9c119…`；夏普 0.1257 → 0.0656；
  `tax20` 同步由 `0.0065759733…` 变为 `-0.0100395649…`。
- 三组 `days=360`、`trades` 592/592 与 reference 564；`missing_marks` 六窗全空。

### 5.2 关键事件：退市整理期跌停阻单（不是数据错误）

只读复算 #91 的 dynamic 组得到：

- `600767.SH` 的过滤后日历保留 04-26、04-27、05-31 ~ 06-20 共 17 天；
  dynamic 组共 43 个 `(symbol, date)` PIT 停牌日被剔除。
- 04-27 以 4.16 买入 11,400 股；04-28 ~ 05-30 持仓按 `last_close=4.16` 结算；
  05-31 复牌收盘 0.45，05-29 的退出信号在 05-31 触发
  `open is at or below limit-down; sell unavailable`，`retry_scheduled` 顺延到 06-01，
  最终以 0.43 卖出 11,400 股。这就是 `blocked=1` 与 #91 收益下降的主因，
  是补上退市股后**真实暴露的退市整理期风险**，而非伪造行情或放宽风控。

### 5.3 回归

- 新契约测试 7 项通过：PIT 读取只认快照状态且有区间上界、日历纯函数、
  **交易所日历下仍会抛 `missing trusted held-position bar`**、过滤后日历
  按 `last_close` 结算并顺延卖单到复牌日、`verify_execution` 无 PIT 证据时
  fail-closed、退市日后持仓仍被拒绝、连续路径也必须启用 PIT 日历。
- 全量 `pytest` **2729 passed / 3 skipped**（3:34），`ruff check app tests scripts` 通过；
  文档状态索引 207 文档、`--check` 无漂移。
- 既有 `test_continuous_stock_replay.py` 夹具随口径同步：基线路径现在读
  `control.market.security_status_event` 1 次（PIT 日历），status_audit 路径 3 次
  （1 次日历 + 每组 1 次审计）；`StatusAudit.blocked_attempts` 不再出现
  `status:suspended`——停牌日已从日历剔除、不安排订单，而非安排后被政策拒绝，
  补仓订单顺延到下一可交易日，夹具的 trades / terminal 断言据实更新。
- 默认发布（`20261021-1800`）回放不受影响：开关默认关闭、control 组日历不变。
- `--status-audit` 同发布回放 EXIT=0，主组三组 `equity_sha256` 与主回放逐字一致；
  `StatusAudit` 用过滤后日历得到 `security_days=3240`、状态仅 `normal`/`st`、
  `source_rows` 全为 `baostock`，与 PIT 快照一致（无 `conflict`/`unknown`）。
- `--continuous` 同发布回放 EXIT=0，两条连续路径（legacy_weight / plan_quantity /
  含 20% 股息税 / keep40 缓冲）全部完成，`execution_events=1`、`missing_marks` 全空。

## 6. 残留风险与后续 P1（不宣称已消除幸存者偏差）

1. **停牌持仓估值假设**：04-28 ~ 05-30 按停牌前收盘 4.16 估值，复牌首日跌到 0.45；
   这是常见「按最后可观测价 carry」口径，但未建模停牌期间的价值重估与退市清算，
   属于步骤 3 的估值 P1，本轮未改引擎。
2. `unknown_industry=22` 只出现在 #91：新入池退市股的行业历史覆盖不足，
   `portfolio_constraints` 的行业预算对这部分标的缺少归属，需步骤 3 补证据。
3. 2 只吸收合并样本（权益转换未建模）与 `unmodeled_equity_conversion` 标注仍未实施；
   95 只在回补窗口内 `market.corporate_action` 为 0 行的已知缺口仍在。
4. `survivorship_bias_resolved` 两处硬编码仍为 `false`，步骤 4 的 7 项输入 / 原因码 /
   fail-closed 判定契约未实施；P1-3 的四层验收（L0～L3）尚未全部闭合。
5. 本轮只做主代理自查，独立复核缺口见 §3。
