---
doc_type: plan
status: current
as_of: 2026-12-28
note: >-
  把 20261228-0940 独立复核的三档优化建议转成带验收门槛、T 分级与阻断项的执行计划。
  本轮只交付门槛与文档层，不擅自改写运行时因子口径或回测假设（T2，需评审并关闭 P0 后动工）。
---

# training_ic_v1 优化执行计划：门槛先行，数据优先，再修因子

## 1. 目标与边界

依据 [独立复核评价](../research/20261228-0940-training-ic-v1-independent-review.md)，把"先修数据和验证 → 再修因子体系 → 再修组合与成本 → 最后拉长样本"转成可执行、可验收、可被门禁拦截的任务序列。

本轮**已完成**的是门槛层与文档层：机读门槛 `scripts/research_qualification_gate.py`、契约测试、验证入口挂接、文档归档与既有交付物迁移。本轮**不做**的是运行时口径改动：`training_ic_v1` 的 `ic_horizon`、`min_ic_observations`、方向翻转、去重规则、费用滑点、组合约束与回测假设均属 T2（评审协议第 1 节），须先完成项目现状评审、关闭 P0、并由用户确认方案后再动工；否则会破坏既有回测产物的可比性与血缘。

当前门槛状态与晋级流程见 [研究资格门槛](research-qualification-gates.md)。

## 2. 与既有方案文档的映射（避免重复建设）

用户建议中多项已有专门方案或证据，执行时以这些文档为落点，不另建平行方案：

| 建议条目 | 已有落点 | 当前状态 |
| --- | --- | --- |
| PIT / 退市样本 / 幸存者偏差 | [幸存者偏差修复方案](20261226-0754-survivorship-bias-fix-plan.md)、[专项 T2](20261226-0814-delisted-history-backfill-t2.md)、[回补执行证据](../data/20261226-1730-delisted-daily-backfill-execution-evidence.md) | 步骤 2 回补已交付；步骤 3/4（`survivorship_bias_resolved` 真实判定、吸收合并权益转换）仍待闭合 |
| 上游 4 项 P1 收紧 | [上游 P1 收紧方案](20261226-1705-upstream-p1-tightening-for-steps-3-4.md) | 方案已出，动工阻断未全清 |
| PIT 状态覆盖 / 涨跌停暴露 | [退市窗口 PIT 覆盖与涨跌停暴露](../data/20261226-1656-delisted-window-pit-coverage-and-limit-exposure.md)、[状态补录至 12-25](../data/20261227-0616-baostock-daily-status-refresh.md) | 95 只窗口内 PIT 快照 24,404/24,404 全覆盖；沪深逐日状态已补录至 12-25（**注意：回测产物 `stock_market_tail` 仍是历史事实，不会因补录改变**） |
| 涨跌停参考价推算与分级 | `app/market/price_limit.py::derive_price_limits`、`scripts/research/stock_status_audit.py`、[价带来源与整手压力](../research/20261128-1204-stock-band-source-and-single-lot-stress.md) | 现有推算从 bar 自身 `pre_close` 出发，属研究假设；分级处理与推算来源标注尚未落地 |
| dump 批次拒收 | `aiDoc/data/source-ingestion-policy.md`、`aiDoc/data/quality-validation-and-repair.md` | 拒收原因未按批次归因排查 |
| 因子诊断 / 相关性 / 分层 | [动态池因子诊断](../research/20261226-1212-stock-factor-diagnostics.md)、[训练宇宙与因子去重](../research/20261218-0937-stock-training-universe-and-factor-dedup.md)、[PBO 诊断计划](20261218-1016-pbo-backtest-overfit-diagnostic-plan.md) | 16 项价量因子诊断已做；相关性聚类去重、多视界 IC 未落地 |
| 中性化 / 风格暴露 / 成本 | [硬门槛三：组合风险预算与风格暴露](hard-gates-execution-plan.md)、[回测冲击成本与归因](../research/20261217-2047-backtest-impact-cost-and-attribution.md) | 风格中性化、滑点分档敏感性待做 |
| 样本长度 / 参数敏感性 | [硬门槛二：滚动 walk-forward 验证](hard-gates-execution-plan.md)、[量化维度补全计划](20261217-1454-quant-dimension-expansion-plan.md) | 3~5 年多段样本与 ±50% 敏感性面未做 |
| 空仓降级策略 | [空仓/现金机会成本系列](../research/20261121-1750-boc-deposit-opportunity-cost.md) 及 ETF/国债 sleeve 证据 | 研究候选已有，未接入 `selection_rejected` 回退路径 |

## 3. 第一优先：数据与验证（P0，先修沙基）

| 编号 | 动作 | 现状证据 | 验收门槛 | 分级 / 阻断 |
| --- | --- | --- | --- | --- |
| A1 | 完成步骤 3/4，把 `pit_verified`、`tradability_verified`、`survivorship_bias_resolved` 由硬编码 false 改为真实判定 | 产物三项全 false；步骤 2 回补已交付，L0 覆盖率 94/95 | 三项均为 true 且附判定证据文档；逐只 LTD 上界、PIT 状态映射、权益转换建模 4 项 P1 关闭 | T2；上游 P1 未闭合前不得动工（见 §2） |
| A2 | 补齐涨跌停参考价并分级处理"未知状态" | `missing_reference=20,395/27,840`（73.3%）；status 变体 0 成交、120 次被拦 | `missing_reference` 占比 ≤5%；status/base 成交比 ≥80% 且差额可逐笔归因；推算价带标注来源与规则版本 | T2（改可交易性/回测假设）；须金融行业专家独立复核 |
| A3 | 排查主 dump 批次 60% 拒收原因 | `hithink_finance_dump` 55,742 行仅接受 22,292 行（40.0%） | 按拒收原因分类计数并写入 `aiDoc/data/`，主批次接受率 ≥90% 或逐条登记不可修复原因 | T1（只读诊断）→ 修复动作另判级 |
| A4 | 状态表覆盖到回测末日，消除估值/交易断层 | 产物 `stock_market_tail` 4 天；12-27 已补录沪深逐日状态 | 新回测产物的 `stock_market_tail` 为空，且末日交易状态可核验 | T1；产物重跑才更新，不改历史 JSON |
| A5 | 价格抽验覆盖面 | 仅 22 只股票 110 行 | 抽验 ≥100 只、覆盖各板块与状态类别，差异逐条归因 | T1 |

## 4. 第二优先：因子体系（负 alpha 根源）

| 编号 | 动作 | 目标门槛（当前值） | 分级 / 阻断 |
| --- | --- | --- | --- |
| B1 | `ic_horizon` 与持有期对齐，或按多视界 IC 加权 | 5~20 日且 ≤ `rebalance_interval`，或 `multi_horizon_ic=true`（当前 `ic_horizon=1`，20 日调仓） | T2（改因子评估与回测假设）；`TrainingSelectionPolicy` 现硬性只支持 1，须重构 IC 计算并做契约测试 |
| B2 | 扩充正交因子族并做相关性聚类去重 | `deduplication` 覆盖 correlation/cluster（当前 `directed_five_day_return_v1`，`momentum_5` 与 `reversal_5` ICIR 同为 0.1501209966、符号相反） | T2；新增基本面/预期/资金流因子须先过 PIT 判定（一致预期、评级、研报无首次可得时间 → look_ahead） |
| B3 | 关闭或严格限制方向翻转，提高观察数 | `allow_flip_min_training_days` 关闭或要求翻转前后两段独立样本均显著（当前 60）；`min_ic_observations` ≥40（当前 10） | T2；与 B1 同批改参数须做参数敏感性面 |
| B4 | 门槛拒绝时不再全仓退现金 | 回退固定对照或降仓至 30%，并计货币基金收益；避免 119 个交易日现金无息 | T2（改持仓管理/组合约束）；须验证重新入场条件与机会成本 |
| B5 | 因子失效状态机 | 区分正常/衰减/翻转/失效，单因子连续失效降权或暂停 | T2；与 B1~B3 一并评审 |

## 5. 第三优先：组合与成本

| 编号 | 动作 | 验收门槛 | 分级 / 阻断 |
| --- | --- | --- | --- |
| C1 | 基准统一为全收益指数，或改与策略风格匹配的指数 | `benchmark.type` 含 total；股息口径与策略端一致 | T2（改回测假设/比较口径） |
| C2 | 基准相对的行业/市值中性化，核对第 2 窗 16pp 风格暴露 | 中性化前后第 2 窗相对收益差可归因；风格暴露有量化表 | T2（改组合风控/金融语义）；须金融行业专家复核 |
| C3 | 调仓缓冲与降换手 | fixed 年换手由 20.6 倍、成本 1.63% 下降，且收益不显著恶化；keep40 与 top20 差异可解释 | T2 |
| C4 | 滑点分档敏感性、现金滞留收益 | 按成交额/流通市值 5~20bp 分档做敏感性面；现金期计货币基金收益 | T2；与 C1 口径一并验证 |
| C5 | 参数敏感性面（阈值 ±50%） | 至少 3~5 年、覆盖牛熊震荡；多段滚动窗超额与风险调整收益稳定 | T2；**这是从研究晋级模拟盘的前置条件** |

## 6. 门槛机读映射

`scripts/research_qualification_gate.py` 把上述缺口固化为八项门槛，默认 fail-closed；`--report` 供 CI 输出状态而不把研究失败转成构建失败。

| 门槛 | 检查内容 | 对应建议 |
| --- | --- | --- |
| G1 | 三项验证标记全 true | 第一优先 1 |
| G2 | 产物脱离 `research_only` | 总体结论 |
| G3 | ≥720 交易日、≥12 滚动窗 | 最后：拉长样本 |
| G4 | 全收益基准 | 第三优先 1 |
| G5 | status/base 成交比 ≥80%、缺参考价 ≤5% | 第一优先 2 |
| G6 | IC 视界、观察数 ≥40、关闭翻转、相关性聚类去重 | 第二优先 1~3 |
| G7 | 状态覆盖末日、批次接受率 ≥90%、价格抽验 ≥100 只 | 第一优先 3~4 |
| G8 | 参数敏感性面、滑点分档、现金收益、中性化四项证据 | 第三优先 4 / 最后 |

当前产物实跑结果：`REJECT (0/8)`，八项明细与用户复核数字完全一致（含 240/720 交易日、4/12 窗、`0/239` 成交、`73.3%` 缺参考价、40.0% 批次接受率、22 只抽验）。

## 7. 提交前项目现状评审（T2，本轮变更）

- **变更目标与分级**：归档复核评价、建立机读门槛与执行计划、迁移既有交付物、同步项目规则与路线。命中「修改项目级 AI 规则」「修改阶段定位/路线优先级/验收边界」「改公共评审门」，判 **T2**。
- **触发原因**：`AGENTS.md` 新增跨模块准入门槛与文件落点约束；`ci_check.py` 公共门新增步骤；`roadmap.md` 近期执行顺序新增条目。
- **当前阶段与近期优先级**：V4 研究合同 + V5 持仓推演 + V6 运维闭环已交付；近期主线为幸存者偏差/退市样本 PIT 修复与训练窗证据核验。本变更只加门槛与归档，不改策略资格、不改因子或回测口径，与近期主线同向。
- **受影响模块和文档**：`scripts/`、`backend/tests/`、`AGENTS.md`、`aiDoc/README.md`、`aiDoc/plans/README.md`、`aiDoc/plans/roadmap.md`、`aiDoc/research/20261226-0747-*`（状态改为 partially_superseded）、文档状态索引；`deliverables/research/` 新增三份迁移文件。
- **评审触发条件与选择理由**：项目级 AI 规则变更按协议需「Vibe Coding 规则编写者独立复核」；本轮运行环境未启用该独立角色，按第 2 节回退为主代理自查，独立性缺口列为 P1。未触发金融/数据库/架构独立复核条件——本轮不修改血缘、schema、金融语义或数据。
- **独立复核结论**：未触发（fallback: 主代理自查，未做独立复核）。
- **主代理自查及独立性缺口**：协议固定模板逐项核对完成；`AGENTS.md` 新条款采用引用式读取、不复制规则正文、不削弱既有硬边界；`ci_check.py` 改动同步更新 `backend/tests/test_ci_check_runner.py` 契约测试。**P1 缺口**：规则编写者独立复核未执行，按协议只能给出有条件结论。
- **金融硬检查**：数据血缘、时点、复权、公司行为、金融精度、回测假设、组合风控、复现审计、模拟推演边界——本轮均为「不适用（只读门槛与文档变更）」；与变更直接相关的「未验证」项无。门槛本身把这些项作为未来晋级条件，不替它们背书。
- **P0/P1 阻断项**：P0 无。P1 一项（独立复核缺口），用户已明确要求本轮直接落地门槛与文件规范，按协议「P1 只有经用户明确接受并记录后才可附条件提交」记录：接受理由=用户指令要求直接执行、不要另起流程；后续责任=后续修改规则或门槛时补独立复核；影响=本轮规则条款的触发条件表述未经第二视角校验；退出条件=下一次 T2 规则变更时由规则编写者复核。最终结论为**附条件允许提交**。
- **P2 优化建议**（最多 3 条，不扩大本轮范围）：① 门槛阈值后续可按 3~5 年样本实跑校准；② `qualification_evidence` 字段可接入研究产物生成器自动填写；③ 迁移后的 HTML 报告可补一份清单文档。
- **测试与验证**：`ruff check`（含新脚本）通过；`pytest` 契约测试 22 passed；门槛脚本默认模式实跑 `REJECT (0/8)`、exit 1，`--report` 返回 0；文档状态索引重建后 `--check` 无漂移。
- **文档同步**：按「文档同步门槛」更新 `AGENTS.md`、`aiDoc/README.md`、`aiDoc/plans/README.md`、`aiDoc/plans/roadmap.md`、旧评审文档状态与索引；`README.md` 核心 API 面未变，不改。
- **明确不做**：不改 `TrainingSelectionPolicy` 运行时参数、不改 `price_limit.py` 推导口径、不改回测产物 JSON、不新建文件夹、不往 `.workbuddy/` 写交付物。
- **最终结论**：附条件允许提交（P1 已由用户明确接受并记录）。

## 8. 动工顺序

A3/A4/A5（只读诊断与状态表补录核实）→ A1（P0 阻断关闭后）→ A2 → B1/B3/B2/B5 → C1/C2/C3/C4 → C5 与拉长样本 → 晋级评审。任一 T2 动工前先按协议重新判级并关闭 P0；晋级前必须运行门槛默认模式并得到 `ALLOW (8/8)`。
