---
doc_type: index
status: current
as_of: 2026-12-30
note: >-
  由 scripts/doc_status_index.py 生成。索引日期取全部原文中最近的核实日。
---
# 现行文档 · 数据、规划及其他主题

返回[文档状态索引](20261115-1649-doc-status-index.md)。本页共 43 份。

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
| [`data/20261227-2359-source-ingestion-events-and-status.md`](data/20261227-2359-source-ingestion-events-and-status.md) | decision | 2026-12-27 | — | 收录导入策略第 14–19 节的分字段补证与回补口径，实测覆盖仅代表各次核验时点。 |
| [`data/20261228-0012-csi300-price-coverage.md`](data/20261228-0012-csi300-price-coverage.md) | evidence | 2026-12-28 | — | 沪深 300 价格指数历史补缺及原记录一致性。仅用于回测后对照，不提供全收益或时点认证。 |
| [`data/20261228-0114-csi300-earliest.md`](data/20261228-0114-csi300-earliest.md) | evidence | 2026-12-28 | — | 事后对照用沪深 300 价格指数向前补 600 日，原 1,610 日全列摘要不变。单源历史不构成当时可见性认证。 |
| [`data/20261228-0116-stock-close-crosscheck.md`](data/20261228-0116-stock-close-crosscheck.md) | evidence | 2026-12-28 | — | 近期 12 个调仓次日的全市场独立回包抽查。52,030 个同价量额、无自身参考的键全部匹配上一交易日收盘，未写入行情。 |
| [`data/20261228-0310-csi300-total-return-contract.md`](data/20261228-0310-csi300-total-return-contract.md) | decision | 2026-12-28 | — | 独立发布 H00300 历史收盘，仅供事后研究。固定原件、交易日历、价格对照、逐日来源和金额精度。执行结果另记。 |
| [`data/20261228-0354-stock-band-masking.md`](data/20261228-0354-stock-band-masking.md) | evidence | 2026-12-28 | — | 最近 240 日的 v2 降仓账户，遮盖有成对价带的 8,436 个证券日。仅检查推算与已存记录是否一致，不能证明缺价日可交易。 |
| [`data/20261228-0535-stock-receipt-coverage.md`](data/20261228-0535-stock-receipt-coverage.md) | evidence | 2026-12-28 | — | 近期百万基准 299 个推算成交证券日已有另源日线，282 个全匹配。仅核对事后证据。 |
| [`data/20261228-1217-industry-etf-evidence.md`](data/20261228-1217-industry-etf-evidence.md) | evidence | 2026-12-28 | — | 12 只沪市行业 ETF 固定样本。双源核对与内存重放已验证。 本文不表示已在业务主库写入原件，也不授予执行权限。 |
| [`data/20261229-0715-research-ducklake.md`](data/20261229-0715-research-ducklake.md) | decision | 2026-12-29 | — | — |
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
| [`plans/20261229-0405-ducklake-holdings-selection-plan.md`](plans/20261229-0405-ducklake-holdings-selection-plan.md) | plan | 2026-12-29 | — | — |
| [`relations/20261024-1427-research-database-split.md`](relations/20261024-1427-research-database-split.md) | decision | 2026-10-24 | — | 决策不变；文中「6 张表」现为 7 张，研究库另含 strategy.external_observation。 |
| [`relations/20261111-0300-intraday-snapshot-guard.md`](relations/20261111-0300-intraday-snapshot-guard.md) | decision | 2026-11-11 | — | — |
| [`relations/20261111-1458-multi-source-reconciliation-activation.md`](relations/20261111-1458-multi-source-reconciliation-activation.md) | decision | 2026-11-11 | — | — |
| [`relations/20261111-1810-industry-point-in-time-history.md`](relations/20261111-1810-industry-point-in-time-history.md) | decision | 2026-11-11 | — | — |
| [`relations/20261111-1855-alternative-data-scheduling-and-hot-money-board.md`](relations/20261111-1855-alternative-data-scheduling-and-hot-money-board.md) | decision | 2026-11-11 | — | — |
| [`relations/20261111-1930-six-family-pit-audit.md`](relations/20261111-1930-six-family-pit-audit.md) | evidence | 2026-11-11 | — | 六族均为另类数据/情绪族因子，与行业时点无关；审计台账仍是当前依据，文中测试基线数字（1,430 passed）是当日快照。 |
| [`relations/20261111-2050-alternative-history-backfill.md`](relations/20261111-2050-alternative-history-backfill.md) | decision | 2026-11-11 | — | — |
| [`relations/20261112-1005-tencent-quote-day-roll.md`](relations/20261112-1005-tencent-quote-day-roll.md) | decision | 2026-11-12 | — | — |
| [`relations/20261112-1341-local-storage-retention-and-cleanup.md`](relations/20261112-1341-local-storage-retention-and-cleanup.md) | decision | 2026-11-12 | — | 保留边界、清理清单与验收口径仍是当前依据；文中「项目级 AI 规则以 AGENT.MD 为准」的指针已过时，规则真源现为仓库根 AGENTS.md（AGENT.MD 只作兼容入口）。 文中因执行环境拒绝而留下的空目录 `backups/wal-fix-20261026/` 已于 2026-11-15 成功移除；`backups/` 下 16,852,538 字节的三份历史修复输入仍在位，仍按本文口径保留。 |
