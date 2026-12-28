---
doc_type: index
status: current
as_of: 2026-11-15
note: >-
  本表由各时间戳文档自身的 YAML frontmatter 生成（`uv run --project backend python scripts/doc_status_index.py`），状态真源是 frontmatter；索引不一致由 backend/tests/test_doc_status_index.py 挡住。
---
# 文档状态索引

`aiDoc/` 下所有带时间戳前缀的文档都有一段 YAML frontmatter，标注它现在还能不能当现状用。本索引按状态聚合，供人和 AI 在引用历史文档前先查一次。

## 状态词表

- `current`（现行有效）：决策或口径仍然成立，可以作为当前依据引用。正文中的运行数字是当时快照，不因数字变化而降状态。
- `snapshot`（一次性快照）：某次实验/回测/清单的结果记录，本身不声称仍然成立；引用时必须连同其日期与当时的偏差声明一起带出。
- `partially_superseded`（部分被取代）：决策骨架仍在位，但正文里的某些事实已被更新的文档改写。只能引用未被取代的部分，取代去向见 `superseded_by`。
- `withdrawn`（已撤销）：建议已被整体撤回，不得作为当前口径引用，仅保留作审计。

字段约定：`doc_type` 取 `decision` / `plan` / `evidence` / `analysis` / `config` / `index`；`as_of` 是该文档口径的最后核实日期，不是文件名里的生成时刻；`superseded_by` 列出取代它的文档，**路径相对 `aiDoc/`**（`../` 开头表示仓库根方向）；`note` 说明「哪一部分仍然作数」。

## 双重标注

一份文档可能同时「被当作现行依据引用」且「正文部分事实已过期」，这由 `status` 与 `note` 分别表达，不必为此新增第三种状态。例如 [研究库拆分决策](relations/20261024-1427-research-database-split.md) 的 `status: current` 表示拆分决策仍在执行，其 `note` 说明研究库表数已由 6 增为 7。

## 引用规则

- living docs（不匹配时间戳命名的 `roadmap.md`、`system-map.md`、`module-index.md`、`schema-plan.md`、`README.md` 等）承载当前状态，不带 frontmatter；时间戳文档只承载当时的决策与证据。
- 两者冲突时以 living docs 与代码为准，并按 `aiDoc/README.md` 的同步规则回写时间戳文档的 `note` 或补一份新 ADR。
- 本文件不复制各文档的结论，只做状态聚合；要读结论请打开原文。

## 现行有效 `status: current`（173 份）

| 文档 | 类型 | 截至 | 取代/去向 | 备注 |
| --- | --- | --- | --- | --- |
| [`data/20261121-1521-etf-forward-source-publication.md`](data/20261121-1521-etf-forward-source-publication.md) | evidence | 2026-11-21 | — | — |
| [`data/20261121-1700-etf-forward-dividend-review.md`](data/20261121-1700-etf-forward-dividend-review.md) | evidence | 2026-11-21 | — | — |
| [`data/20261125-1006-stock-decision-time-evidence.md`](data/20261125-1006-stock-decision-time-evidence.md) | evidence | 2026-11-25 | — | — |
| [`data/20261125-1025-stock-price-limit-lineage.md`](data/20261125-1025-stock-price-limit-lineage.md) | evidence | 2026-11-25 | — | — |
| [`data/20261128-1048-stock-daily-recovery-and-band-capture.md`](data/20261128-1048-stock-daily-recovery-and-band-capture.md) | evidence | 2026-11-28 | — | — |
| [`data/20261128-1303-stock-daily-revision-timestamps.md`](data/20261128-1303-stock-daily-revision-timestamps.md) | evidence | 2026-11-28 | — | — |
| [`data/20261203-0605-etf-518880-historical-publication.md`](data/20261203-0605-etf-518880-historical-publication.md) | evidence | 2026-12-03 | — | — |
| [`data/20261210-0213-cv20-forward-daily-data-recovery.md`](data/20261210-0213-cv20-forward-daily-data-recovery.md) | evidence | 2026-12-10 | — | — |
| [`data/20261218-1417-factor-ic-evidence-backfill-complete.md`](data/20261218-1417-factor-ic-evidence-backfill-complete.md) | evidence | 2026-12-18 | — | 因子 IC 证据全量补跑完成的结果记录：有 rank_ic_1d 的因子从 10 个涨到 51 个， 7 个因子域全覆盖，「有值无证据」的原始因子清零。取代 ../data/20261218-1040-data-completion-audit.md 中「10 个因子有 IC 证据」的 过时结论（该文档其余部分仍有效）。 |
| [`data/20261226-1656-delisted-window-pit-coverage-and-limit-exposure.md`](data/20261226-1656-delisted-window-pit-coverage-and-limit-exposure.md) | evidence | 2026-12-26 | — | 步骤 2 动工前的只读核实证据：95 只窗口内退市股在 2022-01-01～2024-04-23 的 security_status_event PIT 快照 24,404/24,404 全覆盖；但最后可交易日 LTD 与 delist_date 相差 1～81 日历日，按摘牌日作回补上界会把停牌空窗写成可交易 bar； 温层 2022-2024 分区 limit_up/limit_down 全为 NULL，依赖 pre_close 推导。 |
| [`data/20261226-1700-delisted-reason-classification-and-backfill-policy.md`](data/20261226-1700-delisted-reason-classification-and-backfill-policy.md) | evidence | 2026-12-26 | — | 步骤 2 P1-3 的 delist_reason 文档清单落点：95 只窗口内退市股按吸收合并退市 2 只、 主动退市 1 只、强制退市 92 只分类，逐只标注证据等级；不改 schema，raw 批次以 request_params 标签承载。外部证据含中上协 2022 年度退市情况表与深交所终止上市公告。 |
| [`data/20261226-1730-delisted-daily-backfill-execution-evidence.md`](data/20261226-1730-delisted-daily-backfill-execution-evidence.md) | evidence | 2026-12-26 | — | 步骤 2 数据回补从动工到验收的完整证据：P0-1「仅窗口内」与 L0 ≥0.95 由用户确认， backfill_delisted_daily 完成 95 只窗口内退市股的 raw/market/温层链路； 实施中修复公共写锁的短事务删除行为，并把 31 日探测窗口优化为年度分段； 新温层发布下回放暴露的个股停牌日历缺口属上游步骤 3 的 P1，本步骤不改回测口径； 该缺口后续由 20261226-1835-delisted-replay-pit-suspension-calibration.md 以 PIT 停牌日历闭合， 本文件 §4 记录的「当时中断」仍是历史事实，不再回改正文。 |
| [`data/20261226-1835-delisted-replay-pit-suspension-calibration.md`](data/20261226-1835-delisted-replay-pit-suspension-calibration.md) | evidence | 2026-12-26 | — | 步骤 3 首轮重跑证据：95 只退市股真正进入时点还原回测，用 PIT 停牌日历修复 #91 中断； reference 组存档净值不变，dynamic 组累计收益由 +0.8526% 变为 -0.8167%； 不合成停牌 bar、不改引擎核心、不宣称 survivorship_bias_resolved。 |
| [`data/20261227-0616-baostock-daily-status-refresh.md`](data/20261227-0616-baostock-daily-status-refresh.md) | evidence | 2026-12-27 | — | 使用本机时间命名。沪深交易状态增量至 2026-12-25，实际采集为事后观察。 四日全市场回包存 raw，未改证券主档、温层、默认策略或历史订单。 |
| [`data/20261228-0012-csi300-price-coverage.md`](data/20261228-0012-csi300-price-coverage.md) | evidence | 2026-12-28 | — | 沪深 300 价格指数历史补缺及原记录一致性。仅用于回测后对照，不提供全收益或时点认证。 |
| [`data/20261228-0114-csi300-earliest.md`](data/20261228-0114-csi300-earliest.md) | evidence | 2026-12-28 | — | 事后对照用沪深 300 价格指数向前补 600 日，原 1,610 日全列摘要不变。单源历史不构成当时可见性认证。 |
| [`data/20261228-0116-stock-close-crosscheck.md`](data/20261228-0116-stock-close-crosscheck.md) | evidence | 2026-12-28 | — | 近期 12 个调仓次日的全市场独立回包抽查。52,030 个同价量额、无自身参考的键全部匹配上一交易日收盘，未写入行情。 |
| [`plans/20261119-1014-operations-recovery-and-index-consistency.md`](plans/20261119-1014-operations-recovery-and-index-consistency.md) | decision | 2026-11-19 | — | — |
| [`plans/20261119-1448-agent-recovery-and-evidence.md`](plans/20261119-1448-agent-recovery-and-evidence.md) | decision | 2026-11-19 | — | 智能体第四阶段：有限只读重试、精确确认身份查询、原产物绑定及受控恢复。 已整合第二/第三阶段稳定源；默认写关闭，生产全流程仍留到第五阶段。 |
| [`plans/20261120-0748-agent-result-evidence-and-full-flow.md`](plans/20261120-0748-agent-result-evidence-and-full-flow.md) | decision | 2026-11-20 | — | 智能体第五阶段：写后复查实际产物、事实/缺失/推断三分离、执行观察注入解释上下文， 以及前端结果证据面板与原页面详情入口。默认写关闭；真实模型与浏览器全流程验收留待最后执行。 |
| [`plans/20261120-1233-agent-skills-and-evidence-loop.md`](plans/20261120-1233-agent-skills-and-evidence-loop.md) | decision | 2026-11-20 | — | 借鉴Agent Skills渐进披露与观察反馈；首版仅加载随代码发布的指令和Markdown参考资料。 材料检查不认证研究目标、策略资格或持仓安全，不执行任意脚本。 |
| [`plans/20261120-1424-agent-streaming-and-query-default.md`](plans/20261120-1424-agent-streaming-and-query-default.md) | decision | 2026-11-20 | — | 普通提问默认查询与解释，新增真实SSE答复及实际工具过程；先规划仍单独选择。 取代第二阶段的默认先规划入口，权限、计划冻结与事实源合同继续适用。 |
| [`plans/20261120-1551-agent-chat-data-maintenance.md`](plans/20261120-1551-agent-chat-data-maintenance.md) | decision | 2026-11-20 | — | 普通聊天可提交维护计划，数据维护和研究写权限分开；批准、预检和逐项确认继续分离。 同步行情与因子复用既有日级闭环，部分失败保留实际产物与原因，不能视为全部问题已修复。 |
| [`plans/20261226-0754-survivorship-bias-fix-plan.md`](plans/20261226-0754-survivorship-bias-fix-plan.md) | plan | 2026-12-26 | — | 幸存者偏差修复方案。基于 2026-12-26 数据现状侦察：退市日期与状态事件已补入主档 （12-18 后），初判的「信达/东兴 2 条误标退市」经上交所公告核实为真实的吸收合并退市、 数据正确无需修复。数据库专家独立复核发现 P0 阻断：退市股历史日线全平台缺失 （回测窗口内 95 只退市股 bar 数为 0），时点还原候选池 inner join daily_bar， 补 delist_date 仍无法让退市股入池。金融行业专家独立复核（第二次运行成功）补齐 独立性缺口，另发现 4 项 P1：吸收合并权益转换未建模、LTD 截止口径、回补血缘与 复权口径、验收口径不足以为 true 的充分条件。方案已重构为前置数据回补 → 重跑 → 改真实判定，P0 与相关 P1 关闭前不得动工。2026-12-26 用户确认 P0-1「仅窗口内」 口径与 L0 ≥0.95 阈值并授权步骤 2 动工；4 项 P1 已收紧为可执行方案，按 「步骤 2 只做数据层、步骤 3/4 再闭合」处理，不阻断数据层回补。 |
| [`plans/20261226-0814-delisted-history-backfill-t2.md`](plans/20261226-0814-delisted-history-backfill-t2.md) | plan | 2026-12-26 | — | 步骤 2「回补退市股历史日线」的单独 T2 方案与评审材料。基于 2026-12-26 技术侦察： Tushare daily 端点 4/4 有界窗口实测可取到退市股历史 OHLCV，状态类端点被 provider_rejected； 回测读取的温层 2022-2024 分区 95 只窗口内退市股 0 行。数据库专家独立复核为「有条件通过」， 发现 P0-1（范围口径矛盾）、P0-2（温层重导出消费链未打通）及 P1-3~8。本版已按复核修正 基线数字、明确「仅窗口内」口径、补容量/写锁/恢复 runbook 与消费链打通方案。 架构师独立复核已完成（有条件通过，推荐选项 1 的限定形态），其 5 项 P0 澄清已落地； P0-2 消费链已实施闭合：`--release-tag` 参数化、复用 `WarmLayerStore.connect()` 生成的 三键去重视图、血缘校验扩至父链全部物理层、契约测试覆盖 95 只新增与重叠键逐字段比对； `BASELINE` 保持为 data_version/血缘锚、只做依赖链成员断言，父选择取当前 checkpoint。 2026-12-26 实测闭合：契约测试 4 项通过，真实温层默认发布 1 层/367 文件、 checkpoint 8 层/560 文件全量校验与血缘锚断言通过，  默认发布完整回放 #89-94 `check_control()` 逐日净值比对通过。动工前只读核实已完成：95 只 PIT 快照 24,404/24,404 全覆盖，但 LTD 与摘牌日差 1～81 日历日、温层涨跌停参考价全 NULL，证据见 `aiDoc/data/20261226-1656-delisted-window-pit-coverage-and-limit-exposure.md`。 P1-3 `delist_reason` 分类清单与回填策略已落地 `aiDoc/data/20261226-1700-delisted-reason-classification-and-backfill-policy.md` （95 只：吸收合并 2 / 主动 1 / 强制 92，逐只证据等级 + 抽样复核）。 2026-12-26 用户确认 P0-1「仅窗口内」口径与 L0 覆盖率阈值 ≥0.95 并授权动工； 上游 4 项 P1 已收紧为可执行方案，按「本步骤只做数据层」处理，不作为数据回补动工阻断。 |
| [`plans/20261226-1705-upstream-p1-tightening-for-steps-3-4.md`](plans/20261226-1705-upstream-p1-tightening-for-steps-3-4.md) | plan | 2026-12-26 | — | 步骤 3/4 上游金融专家 4 项 P1 的收紧方案：把换股权益转换、LTD 成交截止、 真判定验收充分性、回补口径承接写成可执行条款与判定契约；只归档方案与只读证据， 不改数据、代码、schema，不宣称 P0 或 P1 已关闭。 |
| [`plans/20261228-0940-training-ic-v1-optimization-plan.md`](plans/20261228-0940-training-ic-v1-optimization-plan.md) | plan | 2026-12-28 | — | 把 20261228-0940 独立复核的三档优化建议转成带验收门槛、T 分级与阻断项的执行计划。 本轮只交付门槛与文档层，不擅自改写运行时因子口径或回测假设（T2，需评审并关闭 P0 后动工）。 |
| [`relations/20261024-1427-research-database-split.md`](relations/20261024-1427-research-database-split.md) | decision | 2026-10-24 | — | 决策不变；文中「6 张表」现为 7 张，研究库另含 strategy.external_observation。 |
| [`relations/20261111-0300-intraday-snapshot-guard.md`](relations/20261111-0300-intraday-snapshot-guard.md) | decision | 2026-11-11 | — | — |
| [`relations/20261111-1458-multi-source-reconciliation-activation.md`](relations/20261111-1458-multi-source-reconciliation-activation.md) | decision | 2026-11-11 | — | — |
| [`relations/20261111-1810-industry-point-in-time-history.md`](relations/20261111-1810-industry-point-in-time-history.md) | decision | 2026-11-11 | — | — |
| [`relations/20261111-1855-alternative-data-scheduling-and-hot-money-board.md`](relations/20261111-1855-alternative-data-scheduling-and-hot-money-board.md) | decision | 2026-11-11 | — | — |
| [`relations/20261111-1930-six-family-pit-audit.md`](relations/20261111-1930-six-family-pit-audit.md) | evidence | 2026-11-11 | — | 六族均为另类数据/情绪族因子，与行业时点无关；审计台账仍是当前依据，文中测试基线数字（1,430 passed）是当日快照。 |
| [`relations/20261111-2050-alternative-history-backfill.md`](relations/20261111-2050-alternative-history-backfill.md) | decision | 2026-11-11 | — | — |
| [`relations/20261112-1005-tencent-quote-day-roll.md`](relations/20261112-1005-tencent-quote-day-roll.md) | decision | 2026-11-12 | — | — |
| [`relations/20261112-1341-local-storage-retention-and-cleanup.md`](relations/20261112-1341-local-storage-retention-and-cleanup.md) | decision | 2026-11-12 | — | 保留边界、清理清单与验收口径仍是当前依据；文中「项目级 AI 规则以 AGENT.MD 为准」的指针已过时，规则真源现为仓库根 AGENTS.md（AGENT.MD 只作兼容入口）。 文中因执行环境拒绝而留下的空目录 `backups/wal-fix-20261026/` 已于 2026-11-15 成功移除；`backups/` 下 16,852,538 字节的三份历史修复输入仍在位，仍按本文口径保留。 |
| [`research/20261020-2222-deducted-earnings-factor-optimization.md`](research/20261020-2222-deducted-earnings-factor-optimization.md) | decision | 2026-10-20 | — | — |
| [`research/20261024-1205-rebalance-frequency-net-return.md`](research/20261024-1205-rebalance-frequency-net-return.md) | evidence | 2026-10-24 | — | 调仓频率与净收益口径仍是当前结论；文中 P2 偏差源之「行业时点缺失」已于 2026-11-11 关闭，因子资格输入见 20261027-2122。 |
| [`research/20261024-1800-quantile-and-rolling-curve.md`](research/20261024-1800-quantile-and-rolling-curve.md) | decision | 2026-10-24 | — | — |
| [`research/20261027-2122-strategy-readiness-audit.md`](research/20261027-2122-strategy-readiness-audit.md) | evidence | 2026-10-27 | — | 资格审计仍是当前前置结论；其中行业时点一条已被 2026-11-11 申万区间交付取代。 |
| [`research/20261028-0157-quality-value-attention-strategy.md`](research/20261028-0157-quality-value-attention-strategy.md) | decision | 2026-10-28 | — | — |
| [`research/20261102-2152-factor-horizon-observation-gate.md`](research/20261102-2152-factor-horizon-observation-gate.md) | decision | 2026-11-02 | — | — |
| [`research/20261103-0313-factor-profile-evidence-identity.md`](research/20261103-0313-factor-profile-evidence-identity.md) | decision | 2026-11-03 | — | — |
| [`research/20261116-1508-backtest-research-comparison-preview.md`](research/20261116-1508-backtest-research-comparison-preview.md) | decision | 2026-11-16 | — | — |
| [`research/20261116-1606-backtest-comparison-baseline-deltas.md`](research/20261116-1606-backtest-comparison-baseline-deltas.md) | decision | 2026-11-16 | — | — |
| [`research/20261116-1619-backtest-strategy-contract-diff.md`](research/20261116-1619-backtest-strategy-contract-diff.md) | decision | 2026-11-16 | — | — |
| [`research/20261116-1716-backtest-comparison-links.md`](research/20261116-1716-backtest-comparison-links.md) | decision | 2026-11-16 | — | — |
| [`research/20261117-0116-portfolio-drift-coverage.md`](research/20261117-0116-portfolio-drift-coverage.md) | decision | 2026-11-17 | — | — |
| [`research/20261117-0751-portfolio-plan-schema-compatibility.md`](research/20261117-0751-portfolio-plan-schema-compatibility.md) | decision | 2026-11-17 | — | — |
| [`research/20261117-0933-portfolio-risk-budget-workflow.md`](research/20261117-0933-portfolio-risk-budget-workflow.md) | decision | 2026-11-17 | — | — |
| [`research/20261118-2017-dividend-scenario-and-sensitivity.md`](research/20261118-2017-dividend-scenario-and-sensitivity.md) | decision | 2026-11-18 | — | 三项目吸收方案 A2 的合成现金分红账本及 B 的既有运行敏感性比较首片。 不接入真实公司行为，不改写旧运行，不授予 PIT、收益或执行资格。 |
| [`research/20261118-2036-training-ic-statistical-diagnostics.md`](research/20261118-2036-training-ic-statistical-diagnostics.md) | decision | 2026-11-18 | — | 三项目吸收方案 C 的统计可信度首片：只为新 training_ic_v1 训练产物 当场记录逐日 RankIC 证据并计算固定 lag=1 HAC 与声明候选族 BH； 不回填旧产物，不改变选择、资格或执行。 |
| [`research/20261121-1421-volume-stability-opening-execution.md`](research/20261121-1421-volume-stability-opening-execution.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1450-etf-trend-challenger.md`](research/20261121-1450-etf-trend-challenger.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1539-etf-trend-early-stress.md`](research/20261121-1539-etf-trend-early-stress.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1559-etf-cash-floor-challenge.md`](research/20261121-1559-etf-cash-floor-challenge.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1616-etf-cash-floor-forward-comparison.md`](research/20261121-1616-etf-cash-floor-forward-comparison.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1625-etf-entry-window-challenge.md`](research/20261121-1625-etf-entry-window-challenge.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1634-etf-rebalance-cost-challenge.md`](research/20261121-1634-etf-rebalance-cost-challenge.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1643-etf-turnover-forward-comparison.md`](research/20261121-1643-etf-turnover-forward-comparison.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1717-equity-treasury-etf-allocation-challenge.md`](research/20261121-1717-equity-treasury-etf-allocation-challenge.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1728-treasury-etf-cash-budget-challenge.md`](research/20261121-1728-treasury-etf-cash-budget-challenge.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1738-treasury-etf-stress-limited-entry.md`](research/20261121-1738-treasury-etf-stress-limited-entry.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1750-boc-deposit-opportunity-cost.md`](research/20261121-1750-boc-deposit-opportunity-cost.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1758-deposit-equity-sleeve-challenge.md`](research/20261121-1758-deposit-equity-sleeve-challenge.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1805-deposit-equity-exit-challenge.md`](research/20261121-1805-deposit-equity-exit-challenge.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1813-equity-exit-liquidity-bound.md`](research/20261121-1813-equity-exit-liquidity-bound.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1821-equity-intraday-exit-challenge.md`](research/20261121-1821-equity-intraday-exit-challenge.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1830-etf-exit-deadline-budget.md`](research/20261121-1830-etf-exit-deadline-budget.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1837-etf-dividend-aware-exit-budget.md`](research/20261121-1837-etf-dividend-aware-exit-budget.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1845-etf-exit-cash-redeposit.md`](research/20261121-1845-etf-exit-cash-redeposit.md) | evidence | 2026-11-21 | — | — |
| [`research/20261121-1853-etf-deadline-redeposit-forward.md`](research/20261121-1853-etf-deadline-redeposit-forward.md) | decision | 2026-11-21 | — | — |
| [`research/20261121-1900-etf-entry-phase-and-overlap-audit.md`](research/20261121-1900-etf-entry-phase-and-overlap-audit.md) | evidence | 2026-11-21 | — | — |
| [`research/20261125-0936-single-slot-portfolio-exit-stress.md`](research/20261125-0936-single-slot-portfolio-exit-stress.md) | evidence | 2026-11-25 | — | — |
| [`research/20261128-1059-stock-condition-candidate-freeze.md`](research/20261128-1059-stock-condition-candidate-freeze.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1139-stock-condition-valuation-audit.md`](research/20261128-1139-stock-condition-valuation-audit.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1158-stock-price-tick-replay-audit.md`](research/20261128-1158-stock-price-tick-replay-audit.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1204-stock-band-source-and-single-lot-stress.md`](research/20261128-1204-stock-band-source-and-single-lot-stress.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1217-stock-candidate-cutoff-reconstruction.md`](research/20261128-1217-stock-candidate-cutoff-reconstruction.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1231-stock-continuous-price-touch-control.md`](research/20261128-1231-stock-continuous-price-touch-control.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1238-stock-conditional-window-challenge.md`](research/20261128-1238-stock-conditional-window-challenge.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1246-stock-technical-factor-increment.md`](research/20261128-1246-stock-technical-factor-increment.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1255-stock-valuation-first-comparison.md`](research/20261128-1255-stock-valuation-first-comparison.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1313-stock-vendor-valuation-coverage.md`](research/20261128-1313-stock-vendor-valuation-coverage.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1320-stock-second-buy-serial-risk.md`](research/20261128-1320-stock-second-buy-serial-risk.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1335-stock-common-equity-price-limits.md`](research/20261128-1335-stock-common-equity-price-limits.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1405-stock-path-coupled-drawdown.md`](research/20261128-1405-stock-path-coupled-drawdown.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1415-stock-second-entry-window.md`](research/20261128-1415-stock-second-entry-window.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1432-stock-causal-second-buy-replay.md`](research/20261128-1432-stock-causal-second-buy-replay.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1444-stock-historical-minutes-challenge.md`](research/20261128-1444-stock-historical-minutes-challenge.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1500-stock-historical-issuer-limit-audit.md`](research/20261128-1500-stock-historical-issuer-limit-audit.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1507-stock-replay-prior-version-gate.md`](research/20261128-1507-stock-replay-prior-version-gate.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1523-stock-september-remaining-issuer-audit.md`](research/20261128-1523-stock-september-remaining-issuer-audit.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1528-stock-replay-initial-selection-gate.md`](research/20261128-1528-stock-replay-initial-selection-gate.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1542-stock-replay-unclosed-exit-risk.md`](research/20261128-1542-stock-replay-unclosed-exit-risk.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1549-stock-historical-band-rounding-audit.md`](research/20261128-1549-stock-historical-band-rounding-audit.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1558-stock-forward-quote-read-witness.md`](research/20261128-1558-stock-forward-quote-read-witness.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1626-stock-archived-november-signal-audit.md`](research/20261128-1626-stock-archived-november-signal-audit.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-1652-stock-signal-lookback-challenge.md`](research/20261128-1652-stock-signal-lookback-challenge.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-2239-stock-signal-input-timing.md`](research/20261128-2239-stock-signal-input-timing.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-2253-stock-signal-lookback-paired.md`](research/20261128-2253-stock-signal-lookback-paired.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-2320-stock-signal-warmup-diagnostics.md`](research/20261128-2320-stock-signal-warmup-diagnostics.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-2331-stock-signal-sync-target-recheck.md`](research/20261128-2331-stock-signal-sync-target-recheck.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-2337-stock-forward-postclose-labels.md`](research/20261128-2337-stock-forward-postclose-labels.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-2342-stock-signal-first-touch-paths.md`](research/20261128-2342-stock-signal-first-touch-paths.md) | evidence | 2026-11-28 | — | — |
| [`research/20261128-2349-stock-short-window-minute-budget.md`](research/20261128-2349-stock-short-window-minute-budget.md) | evidence | 2026-11-28 | — | — |
| [`research/20261129-1109-stock-fixed-seat-budget.md`](research/20261129-1109-stock-fixed-seat-budget.md) | evidence | 2026-11-29 | — | — |
| [`research/20261129-1116-stock-affordable-rank-challenge.md`](research/20261129-1116-stock-affordable-rank-challenge.md) | evidence | 2026-11-29 | — | — |
| [`research/20261129-1123-stock-replacement-touch-timing.md`](research/20261129-1123-stock-replacement-touch-timing.md) | evidence | 2026-11-29 | — | — |
| [`research/20261129-1129-stock-single-slot-entry.md`](research/20261129-1129-stock-single-slot-entry.md) | evidence | 2026-11-29 | — | — |
| [`research/20261129-1136-stock-forward-single-slot-tenure.md`](research/20261129-1136-stock-forward-single-slot-tenure.md) | plan | 2026-11-29 | — | — |
| [`research/20261129-1144-stock-archive-cohort-coverage.md`](research/20261129-1144-stock-archive-cohort-coverage.md) | evidence | 2026-11-29 | — | — |
| [`research/20261203-0158-volume-drawdown-comparison.md`](research/20261203-0158-volume-drawdown-comparison.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0221-volume-stability-turnover-sensitivity.md`](research/20261203-0221-volume-stability-turnover-sensitivity.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0233-volume-stability-breadth-guard.md`](research/20261203-0233-volume-stability-breadth-guard.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0243-volume-stability-breadth-rotation.md`](research/20261203-0243-volume-stability-breadth-rotation.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0254-volume-stability-industry-cap.md`](research/20261203-0254-volume-stability-industry-cap.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0307-volume-stability-staggered-calendars.md`](research/20261203-0307-volume-stability-staggered-calendars.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0323-volume-stability-staggered-evidence.md`](research/20261203-0323-volume-stability-staggered-evidence.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0337-volume-stability-inverse-volatility.md`](research/20261203-0337-volume-stability-inverse-volatility.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0349-volume-stability-covariance-comparison.md`](research/20261203-0349-volume-stability-covariance-comparison.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0404-volume-stability-short-reversal.md`](research/20261203-0404-volume-stability-short-reversal.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0412-volume-stability-market-trend.md`](research/20261203-0412-volume-stability-market-trend.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0425-volume-stability-basket-width.md`](research/20261203-0425-volume-stability-basket-width.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0439-volume-stability-treasury-sleeve.md`](research/20261203-0439-volume-stability-treasury-sleeve.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0455-volume-stability-rebalance-interval.md`](research/20261203-0455-volume-stability-rebalance-interval.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0508-volume-stability-downside-sensitivity.md`](research/20261203-0508-volume-stability-downside-sensitivity.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0521-volume-stability-cost-aware-retention.md`](research/20261203-0521-volume-stability-cost-aware-retention.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0532-volume-stability-volatility-sizing.md`](research/20261203-0532-volume-stability-volatility-sizing.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0549-volume-stability-medium-relative-strength.md`](research/20261203-0549-volume-stability-medium-relative-strength.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0608-volume-stability-gold-treasury-diversification.md`](research/20261203-0608-volume-stability-gold-treasury-diversification.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0634-volume-stability-lookback-comparison.md`](research/20261203-0634-volume-stability-lookback-comparison.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0657-volume-stability-opening-band-and-risk-weight.md`](research/20261203-0657-volume-stability-opening-band-and-risk-weight.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0708-volume-stability-rebalance-tolerance.md`](research/20261203-0708-volume-stability-rebalance-tolerance.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0720-volume-stability-score-margin-retention.md`](research/20261203-0720-volume-stability-score-margin-retention.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0736-volume-stability-stock-exposure-attribution.md`](research/20261203-0736-volume-stability-stock-exposure-attribution.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0759-volume-stability-drawdown-signal-mix.md`](research/20261203-0759-volume-stability-drawdown-signal-mix.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0815-volume-stability-breadth-weighted-allocation.md`](research/20261203-0815-volume-stability-breadth-weighted-allocation.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0835-volume-stability-staged-rotation-headroom.md`](research/20261203-0835-volume-stability-staged-rotation-headroom.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0855-volume-stability-treasury-cash-sweep.md`](research/20261203-0855-volume-stability-treasury-cash-sweep.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0910-volume-stability-opening-buy-price-cap.md`](research/20261203-0910-volume-stability-opening-buy-price-cap.md) | evidence | 2026-12-03 | — | — |
| [`research/20261203-0925-volume-stability-holding-period-trailing-exit.md`](research/20261203-0925-volume-stability-holding-period-trailing-exit.md) | evidence | 2026-12-03 | — | — |
| [`research/20261210-0130-volume-stability-delayed-opening-buy.md`](research/20261210-0130-volume-stability-delayed-opening-buy.md) | evidence | 2026-12-10 | — | — |
| [`research/20261210-0142-volume-stability-opening-cap-forward.md`](research/20261210-0142-volume-stability-opening-cap-forward.md) | plan | 2026-12-10 | — | — |
| [`research/20261210-0158-volume-stability-opening-cap-signal-receipt.md`](research/20261210-0158-volume-stability-opening-cap-signal-receipt.md) | evidence | 2026-12-10 | — | — |
| [`research/20261217-1022-value-investing-growth-audit.md`](research/20261217-1022-value-investing-growth-audit.md) | decision | 2026-12-17 | — | 价值选股 @v3 的锁定阈值不变。内核 v3_1 修复证据缺口和阈值精度，四个研究截面只用于核对判定与归因。 |
| [`research/20261217-1430-value-investing-quarterly-review.md`](research/20261217-1430-value-investing-quarterly-review.md) | decision | 2026-12-17 | — | 价值选股报告新增行情时效及季度盈利复核。沿用已登记的第三版参数，风险提示不改变闸门和名单。数字为当日核查快照。 |
| [`research/20261217-1630-research-monitoring-and-execution-boundaries.md`](research/20261217-1630-research-monitoring-and-execution-boundaries.md) | decision | 2026-12-17 | — | P0、P1 只读研究口径和验收。明确 P4 成本版本与 P6 实盘授权边界。 |
| [`research/20261217-2019-portfolio-and-industry-monitoring.md`](research/20261217-2019-portfolio-and-industry-monitoring.md) | decision | 2026-12-17 | — | 组合监控和行业拥挤度读时研究，区分历史行业映射、流通市值、估算换手与严格口径。 |
| [`research/20261217-2047-backtest-impact-cost-and-attribution.md`](research/20261217-2047-backtest-impact-cost-and-attribution.md) | decision | 2026-12-17 | — | P4 冲击成本模型与 P5 Brinson 行业归因的只读实现口径、验收与边界。 仅诊断已完成成功回测的固定成交路径，不改变回测引擎、费用合同或策略参数。 |
| [`research/20261217-2056-trading-kill-switch.md`](research/20261217-2056-trading-kill-switch.md) | decision | 2026-12-17 | — | P6 自动交易执行链路第一步：风险熔断（kill switch）。盘点模拟盘现状后确认 风控→审批→执行→权益→台账链路已完备，唯一明确缺失的安全件是全局熔断； 本决定定义熔断模型、服务、接入点与验收，其余 P6 件（BrokerAdapter 扩展、 拆单、真实券商适配）按依赖顺序保留。 |
| [`research/20261217-2118-broker-adapter-extension.md`](research/20261217-2118-broker-adapter-extension.md) | decision | 2026-12-17 | — | — |
| [`research/20261217-2132-execution-algo-slicing.md`](research/20261217-2132-execution-algo-slicing.md) | decision | 2026-12-17 | — | — |
| [`research/20261217-2145-oms-matching-and-live-adapters.md`](research/20261217-2145-oms-matching-and-live-adapters.md) | decision | 2026-12-17 | — | P6 交易执行链路收尾三件套：OMS 订单状态机、模拟撮合器、券商适配层。 与既有 kill switch（20261217-2056）、BrokerAdapter 五接口（20261217-2118）、 执行算法拆单（20261217-2132）共同构成「像实盘一样自动交易」的完整链路。 真实订单默认关闭，需显式开关与逐单人工确认。 |
| [`research/20261218-0937-stock-training-universe-and-factor-dedup.md`](research/20261218-0937-stock-training-universe-and-factor-dedup.md) | decision | 2026-12-18 | — | 滚动训练按允许证券类型和板块过滤。自动选参在决定方向后归并同版本五日动量与反转的等价信号。六窗回放仅用于研究对照。 |
| [`research/20261218-1000-strategy-update-from-ima-quant-libraries.md`](research/20261218-1000-strategy-update-from-ima-quant-libraries.md) | analysis | 2026-12-18 | — | 对 Stock Master 与用户 IMA 订阅的 7 个量化知识库做逐层深度对比。上一份 `20261218-1000-strategy-update-from-ima-quant-libraries.md` 是概览性对照， 本文在其基础上按「因子体系 / 数据与防穿越 / 检验与准入 / 组合与风控 / 执行与容量 / 研究纪律」六层逐条比对，给出每层的「谁更深、缺什么、可借鉴什么」。 |
| [`research/20261218-1458-dynamic-stock-universe-replay.md`](research/20261218-1458-dynamic-stock-universe-replay.md) | evidence | 2026-12-18 | — | 研究库 #89–94 的同参数动态池情景对照。以当日可见行情重算训练与信号，保留原选参门槛。退市样本缺失、历史状态及分红结算仍未核实，仅供研究。 |
| [`research/20261218-1926-continuous-stock-replay.md`](research/20261218-1926-continuous-stock-replay.md) | evidence | 2026-12-18 | — | 在 #89–94 动态池六窗上分离账户延续、整手取整和排名留存的影响。旧样本仅供研究，退市行情、历史状态与实际结算仍缺证。 |
| [`research/20261226-0333-stock-risk-filter-comparison.md`](research/20261226-0333-stock-risk-filter-comparison.md) | evidence | 2026-12-26 | — | 只读研究。固定退市回补发布，在相同训练闸门、执行状态和推算价带下比较连续账户。 多次看过的历史样本不作前向认证，未改变正式策略。 |
| [`research/20261226-1212-stock-factor-diagnostics.md`](research/20261226-1212-stock-factor-diagnostics.md) | evidence | 2026-12-26 | — | 只读研究。固定四段动态股票池与训练闸门，按调仓日诊断排序、毛收益分层及风格暴露。 市值仅供后采敏感性分析。未证明历史可得性、可交易性或策略净收益改善。 |
| [`research/20261226-1950-stock-portfolio-horizon-replay.md`](research/20261226-1950-stock-portfolio-horizon-replay.md) | evidence | 2026-12-26 | — | 固定退市回补发布的 13 组历史探索。下一窗只锁定两份未过门槛的训练结果和研究规则。 使用本机日期命名，冻结时刻按上海时间另列。无可比前向收益，不改变正式策略。 |
| [`research/20261227-0103-stock-drawdown-attribution.md`](research/20261227-0103-stock-drawdown-attribution.md) | evidence | 2026-12-27 | — | 只读研究。对照固定 260 日候选在相同历史上的回撤、留存、市场宽度减仓和固定仓位。 未修改原训练门槛、下一窗冻结结果或默认账户。 |
| [`research/20261227-1112-stock-status-lineage.md`](research/20261227-1112-stock-status-lineage.md) | evidence | 2026-12-27 | — | 只读核对原始行情与事后状态。对照仅在最近四窗运行，状态冲突日没有成交或受阻尝试。 不修改历史行情、市场状态、默认执行策略和下一窗冻结结果。 |
| [`research/20261227-1125-stock-scope-exposure.md`](research/20261227-1125-stock-scope-exposure.md) | evidence | 2026-12-27 | — | 事后解释全市场与沪深目标账户的净收益差，并单独重放信号日预算对照。 四段独立计算，未更新默认策略、冻结训练结果或账户数据。 |
| [`research/20261228-0021-stock-gate-effects.md`](research/20261228-0021-stock-gate-effects.md) | evidence | 2026-12-28 | — | 四段连续账户的事后市场方向、训练门槛与持仓对照。每段重置一次，全部旧样本，不能视为独立验证。 |
| [`research/20261228-0037-grouped-stock-fallbacks.md`](research/20261228-0037-grouped-stock-fallbacks.md) | evidence | 2026-12-28 | — | 260 日沪深目标的训练拒绝处置与容量敏感性。三个拒绝窗只构成两段连续事件，全部为研究对照。 |
| [`research/20261228-0046-dual-stock-rankings.md`](research/20261228-0046-dual-stock-rankings.md) | evidence | 2026-12-28 | — | 两种期限的排序共同产生 20 个多头目标。四段历史已复用，风格切换仅四次实际改变目标，限制在研究层。 |
| [`research/20261228-0118-chinext-historical-limits.md`](research/20261228-0118-chinext-historical-limits.md) | decision | 2026-12-28 | — | 研究推导价带 v2 按创业板改革日和三只过渡证券区分适用比例，统一风险警示别名。已存双边价带和历史产物原样保留。 |
| [`research/20261228-0126-stock-calendar-ledger.md`](research/20261228-0126-stock-calendar-ledger.md) | decision | 2026-12-28 | — | 将四段目标接入一个 1,610 日账户，同时保留原窗口和固定交易日两套日历。行情按证券分批解码，持仓、现金与订单不分批。 |
| [`research/20261228-0127-stock-reset-comparison.md`](research/20261228-0127-stock-reset-comparison.md) | evidence | 2026-12-28 | — | 复现原报告六个独立账户后比较。双排序拼接收益 18.55%，加风格切换 21.48%。原始参考场景全部无成交。 |
| [`research/20261228-0136-stock-continuous-results.md`](research/20261228-0136-stock-continuous-results.md) | evidence | 2026-12-28 | — | 固定日历连续 1,610 日，v2 对照 +36.75%，双排序 +64.94%，风格版 +97.11%。固定日历最近 240 日风格版落后对照 10.51 个百分点。 |
| [`research/20261228-0940-training-ic-v1-independent-review.md`](research/20261228-0940-training-ic-v1-independent-review.md) | analysis | 2026-12-28 | — | 用户独立复核 training_ic_v1 滚动回测（2025-12-30～2026-12-25，240 交易日）后给出的完整评价与优化建议。 取代 20261226-0747-training-ic-v1-oos-review.md 中的问题清单与优化优先级口径； 该旧文档的业绩复核数据仍然有效，故标 partially_superseded。 |
| [`research/20261228-1054-training-ic-v2-implementation-and-replay.md`](research/20261228-1054-training-ic-v2-implementation-and-replay.md) | evidence | 2026-12-28 | — | training_ic_v2 选参口径落地（独立复核 B1/B2/B3）与门槛拒绝 30% 回退（B4）的实现、 契约测试与 recent 时段三组同驱动实跑对照。v1 逐字节冻结；产物仍 research_only， 不构成晋级依据。 |

## 一次性快照 `status: snapshot`（13 份）

| 文档 | 类型 | 截至 | 取代/去向 | 备注 |
| --- | --- | --- | --- | --- |
| [`data/20261016-0024-low-price-oversold-screen.md`](data/20261016-0024-low-price-oversold-screen.md) | evidence | 2026-10-16 | — | — |
| [`data/20261019-low-price-rebound-backtest.md`](data/20261019-low-price-rebound-backtest.md) | evidence | 2026-10-19 | — | — |
| [`data/20261218-1040-data-completion-audit.md`](data/20261218-1040-data-completion-audit.md) | analysis | 2026-12-18 | [`data/20261218-1417-factor-ic-evidence-backfill-complete.md`](data/20261218-1417-factor-ic-evidence-backfill-complete.md) | 数据补全盘点：精确核查 daily_bar / 估值温层 / 调整因子 / 因子 IC 证据的当前 覆盖状态，产出可执行的补数据清单。源自「优化方向」判断——项目方法论已远超 数据可支撑程度，第一杠杆是把证据地基喂饱，而非引入新算法。 其中 §0/§4「10 个因子有 IC 证据、其余 9 域 0 证据」的结论已因 2026-12-18 的 IC 证据全量补跑而过时（现已 51 个因子有证据）， 见取代文档；本文其余数据面（daily_bar/估值/调整因子）结论仍有效。 |
| [`data/20261222-1440-warm-coverage-recovery.md`](data/20261222-1440-warm-coverage-recovery.md) | evidence | 2026-12-22 | — | — |
| [`data/20261222-1536-warm-release-coverage-refresh.md`](data/20261222-1536-warm-release-coverage-refresh.md) | evidence | 2026-12-22 | — | — |
| [`plans/20261118-1435-frontend-backend-capability-gap-analysis.md`](plans/20261118-1435-frontend-backend-capability-gap-analysis.md) | analysis | 2026-11-18 | — | — |
| [`plans/20261218-1016-pbo-backtest-overfit-diagnostic-plan.md`](plans/20261218-1016-pbo-backtest-overfit-diagnostic-plan.md) | plan | 2026-12-18 | — | PBO（回测过拟合概率）诊断脚本的详细落地方案，已实施并验证。 实现：`app/services/backtest_overfit.py`（CSCV-PBO + block bootstrap 纯函数）、 `scripts/factors/backtest_overfit_probability.py`（CLI 只读入口）、 `tests/test_backtest_overfit.py`（9 项单测）。冒烟：volume_stability_20 版本间 PBO=0、difference 模式 p=0.4689 不显著，均只读不写库。 |
| [`research/20261024-1706-training-window-selection-first-run.md`](research/20261024-1706-training-window-selection-first-run.md) | evidence | 2026-10-24 | — | — |
| [`research/20261024-1822-pool-expansion-price-volume-ext.md`](research/20261024-1822-pool-expansion-price-volume-ext.md) | evidence | 2026-10-24 | — | — |
| [`research/20261027-2003-single-factor-stability-review.md`](research/20261027-2003-single-factor-stability-review.md) | evidence | 2026-10-27 | — | 文中「历史行业时点不足」的偏差已被 2026-11-11 交付关闭，其余偏差声明仍是本次快照的一部分。 |
| [`research/20261027-2027-exposure-budget-comparison.md`](research/20261027-2027-exposure-budget-comparison.md) | evidence | 2026-10-27 | — | — |
| [`research/20261116-2207-backtest-comparison-acceptance.md`](research/20261116-2207-backtest-comparison-acceptance.md) | evidence | 2026-11-16 | — | — |
| [`research/20261117-0310-portfolio-plan-discovery-acceptance.md`](research/20261117-0310-portfolio-plan-discovery-acceptance.md) | evidence | 2026-11-17 | — | — |

## 部分被取代 `status: partially_superseded`（42 份）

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
| [`research/20261228-1600-tiered-provisional-status-scenario.md`](research/20261228-1600-tiered-provisional-status-scenario.md) | evidence | 2026-12-28 | — | 仅推导价带版本由 v2 接替。下述状态逻辑和 v1 历史实跑记录保留。 分层 provisional 状态执行场景（tiered_provisional_status_v1）的定义、契约测试、金融专家 独立复核与 recent 时段实跑。实跑结论：该时段的 unknown 全部来自整段无观察的证券， 场景按设计零提级，tiered 与 adjacent 逐项相同；stored→adjacent 差距来自参考价而非状态。 产物 research_only，不构成晋级依据。 |
| [`strategy/20260922-1314-price-value-margin-strategy.md`](strategy/20260922-1314-price-value-margin-strategy.md) | decision | 2026-11-16 | [`research/20261217-1022-value-investing-growth-audit.md`](research/20261217-1022-value-investing-growth-audit.md) | 策略定义 @v3、锁定阈值和治理规则继续生效。内核修订号、完整窗口检查、成长路径归因与只读复查以 2026-12-17 修订为准。原实跑为历史快照。 |

## 已撤销 `status: withdrawn`（1 份）

| 文档 | 类型 | 截至 | 取代/去向 | 备注 |
| --- | --- | --- | --- | --- |
| [`relations/20261013-2207-storage-diagnosis-and-plan.md`](relations/20261013-2207-storage-diagnosis-and-plan.md) | plan | 2026-10-13 | [`relations/20261112-1341-local-storage-retention-and-cleanup.md`](relations/20261112-1341-local-storage-retention-and-cleanup.md) | 保留灾备副本、滚动备份、直接清理 WAL 与保留 30 份筛选快照的建议均已被撤销，不得作为当前口径引用。 |

合计 229 份带时间戳文档。
