---
doc_type: evidence
status: snapshot
as_of: 2026-12-29
note: 仅验收本机冻结研究代 20261226-v1，含恢复、重开、跨版本对账及默认入口回退。
---

# DuckLake 快照 131 迁移验收

[运行与恢复](20261229-0715-research-ducklake.md) · [纯股配对结果](../research/20261229-1205-lake-pure-results.md) · [T2 计划](../plans/20261229-0405-ducklake-holdings-selection-plan.md)

**本地隔离迁移完成。** DESKTOP-RT01DTB 上的 backend/data/research_lake/20261226-v1 保存 110 个事务批次，17 个主投影、4 个控制补录投影合计 95,393,494 行，另有审计账本。原库、压缩包和有效发布链保留，默认读取和交易配置不变。没有将湖目录注册给后台服务，不会自动追踪下一次发布。

## 来源、质量与边界

- Git 基线 23352fe2b30a5afdd609e3d75a13cd7c165b2783。启动前已有的计划、四份文档索引变动、backend/data.zip 均保留。实际执行在北京时间 2026-12-30 00:55 后。文档与产物前缀按执行电脑本地时间，日期为 2026-12-29。
- 温层头 20261226-1755-delisted-daily-backfill，父级 20261223-0926-checkpoint。18 份发布摘要纳入依赖。29 个物理层的 1,372 个文件按原有业务键及发布优先级解析。物理行含不同历史版本，不能与控制表或有效表简单求和。
- 按脚本显式指定的版本只读。主库控制视图保留 mask 逻辑，原始、订单、真实持仓、智能体、未证实估值历史及含前瞻收益的因子画像不入湖。因子运行表仅投影参数、状态、版本、来源等研究字段，大体积运行诊断与错误日志留原库。研究库只投影 #89–94 的 id、参数、状态和数据版本。
- 交易日历有截至 2026-12-31 的计划日期，不能当作已发生行情。回放只到 2026-12-25，未用 12 月 21 日截止的前复权价模拟成交。财报按公告日的范围只用于盘点，历史回放未把终版财报当成首次公布值。

| 来源 | 层数 | 文件数 | 物理行 | 字节 |
|---|---:|---:|---:|---:|
| factor.factor_value | 8 | 46 | 61,043,793 | 402,111,457 |
| fundamental.financial_statement | 5 | 141 | 722,843 | 54,417,083 |
| market.adjustment_factor | 7 | 448 | 15,554,086 | 73,527,271 |
| market.daily_bar | 9 | 737 | 13,112,946 | 356,003,039 |
| curated.prices_qfq | 1 | 2,150 | 10,611,926 | 400,527,605 |

前复权发布标识为 `f00314acaa06d11122d760b01dc72165f23da02a64988f03e87e6d812b6c33e5`。对照 lake.release 的可信活动版本逐文件复核。温层两份无逐文件 manifest 的历史因子发布为 20261121-094227-factor-research、20261024-selfevo3ext16，均核对检查点中的文件集合、大小、物理行和内容摘要。

## 逐表验收

各批次入湖前后按完整列顺序与类型做双向 EXCEPT ALL。拒绝空业务键和重复键，复开后核对各列空值、日期、总行数及全行摘要。分批使用交易日或财政年度，首尾区间不截断。表中空单元格是所有字段的空值次数之和，可能高于行数。所有来源键、字段精度和逐批空值明细在 READY.json 的 tables 下。业务键以表列表示。日期为主日期字段，其中证券为上市日，公司行动为除权日，财报为报告日，指标为原 report，运行记录为输入结束日。

| 数据集 | 主键字段 | 有效行 | 排除 | 起点 | 终点 | 空单元格 |
|---|---|---:|---:|---|---|---:|
| factor.factor_definition | name, version | 672 | 0 | 2026-07-24 | 2026-12-18 | 57 |
| factor.factor_run | id | 3,624 | 0 | 2026-07-24 | 2026-12-21 | 2,456 |
| factor.factor_value | symbol, trade_date, factor_name, factor_version | 50,176,045 | 0 | 2024-05-06 | 2026-12-21 | 14,474,528 |
| fundamental.financial_indicator | symbol, report, ability, indicator_name | 513,619 | 0 | 2023-4 | 2026-2 | 13,696 |
| fundamental.financial_statement | symbol, statement_type, period, fiscal_year, fiscal_period | 217,367 | 0 | 2022-09-15 | 2026-11-13 | 0 |
| fundamental.financial_statement_revision | symbol, statement_type, period, fiscal_year, fiscal_period, revision_no | 160,061 | 0 | 2024-01-27 | 2026-11-13 | 0 |
| market.adjustment_factor | symbol, trade_date, adjust_type, source_name, version | 11,559,524 | 0 | 2012-05-28 | 2026-12-21 | 20,652,353 |
| market.corporate_action | symbol, ex_date, action_type, source_name | 58,106 | 0 | 1991-02-26 | 2026-12-25 | 348,636 |
| market.daily_bar | symbol, trade_date, adjust_type | 10,655,888 | 571 | 2012-05-28 | 2026-12-25 | 103,564,184 |
| market.index_constituent_snapshot | snapshot_date, index_symbol, member_symbol | 120,343 | 0 | 2026-09-18 | 2026-09-18 | 120,343 |
| market.prices_qfq | symbol, trade_date | 10,611,926 | 0 | 2012-05-28 | 2026-12-21 | 10,611,926 |
| market.security | symbol | 8,080 | 0 | 1990-12-10 | 2026-12-25 | 29,592 |
| market.security_industry_history | symbol, effective_from | 11,963 | 0 | 1990-12-19 | 2026-11-10 | 5,585 |
| market.security_status_event | symbol, trade_date, status, source_name | 11,241,099 | 0 | 2016-10-26 | 2026-12-25 | 43,699,534 |
| market.trading_calendar | exchange, trade_date | 8,687 | 0 | 2012-05-28 | 2026-12-31 | 4,267 |
| market.valuation_snapshot | symbol, trade_date, source_name | 44,514 | 0 | 2026-09-18 | 2026-12-21 | 174,243 |
| strategy.backtest_run | id | 6 | 0 | — | — | 0 |
| tail.adjustment_factor | symbol, trade_date, adjust_type, source_name, version | 0 | 0 | — | — | 0 |
| tail.daily_bar | symbol, trade_date, adjust_type | 1,970 | 0 | 2017-11-20 | 2025-12-29 | 15,760 |
| tail.factor_value | symbol, trade_date, factor_name, factor_version | 0 | 0 | — | — | 0 |
| tail.financial_statement | symbol, statement_type, period, fiscal_year, fiscal_period | 0 | 0 | — | — | 0 |

- 先按版本合并再排除 571 条可疑指数日线，不允许控制面旧价复活。冻结 10,655,888 行，单列 1,970 条额外键。与当前 WarmLayerStore 的日线 10,657,858、复权因子 11,559,524、因子值 50,176,045、财报 217,367 行逐批双向比对，四组均无差异。控制面 42,853,738 个因子值没有重复相加。
- 原始价 DECIMAL(18,4)，成交额和成交量 DECIMAL(24,4)，前复权价 DECIMAL(38,14)，因子 DECIMAL(24,10)，财报 JSON 及带时区的时间字段均保留。缺失来源字段按空值保留，不补零。冻结日线有 10,339,969 行缺上下限字段，股价限幅需要另审。因子有 7,237,264 行缺 run_id，旧因子依靠版本和发布文件追溯。因子表覆盖 572 个交易日，2026-11-24 至 12-01 区间无值，原视图亦为空，未进行插值。
- 实测先迁 8,080 条证券，主动停批，快照 5 重开核对并拒绝写入。快照 102 已提交 83 批时，factor_run.metadata 的大 JSON 触发 3.2 GiB 内存上限。核实该字段占 14,889 个附加存储块，属控制运行日志。限定为研究投影，仅对未提交且零行的临时目标表移除诊断列，保留原始库全部列。续跑至快照 131。迁移命令再执行只核验，不重写已封存数据。
- 216 个数据文件共 1,643,397,057 字节，目录库 9,187,328 字节，两者约 1.54 GiB。旧四组温层物理文件 886,058,850 字节，旧前复权 400,527,605 字节，旧控制 Parquet 278,293,534 字节，另有主库和研究库，覆盖范围不同。保留原件产生净增空间，不主张节省磁盘。D 盘可用空间从 306,988,412,928 字节到封存时 305,020,026,880 字节，期间还有并行测试和临时文件。没有连续采样盘峰值。
- 目录事务时间按本机时钟为 07:09:28 至 07:22:07，含停批、诊断与恢复。source.json 到 READY.json 约 793 秒。READY 中 299.322 秒是最后一次恢复命令计时，不是全程。5 份独立回放与报告压缩归档合计 5,710,065 字节。

## 性能与路径一致性

同机连续三次、两线程，各查询的行数与内容摘要一致。按原版在前、湖版在后的顺序测量。缓存、并行回归和磁盘活动可能影响结果。此处只报观察值。

| 查询 | 行数 | 原路径中位秒 | DuckLake 中位秒 | 观察倍率 |
|---|---:|---:|---:|---:|
| 2025 全年未复权可信日线 | 1,306,083 | 1.5524 | 0.0839 | 18.50 倍 |
| 2026-12-14 至 18 因子值 | 4,305,445 | 1.3985 | 0.1432 | 9.77 倍 |
| 2025 全年证券状态 | 1,325,137 | 0.1208 | 0.0234 | 5.16 倍 |

对照程序内部三阶段耗时。未计入进程启动、湖文件运行前后哈希核验和结果压缩，不是端到端墙钟。

| 阶段 | 原路径秒 | DuckLake 秒 | 变化 |
|---|---:|---:|---:|
| 历史档与行情回执 | 523.10 | 526.81 | +0.71% |
| 重新构建选股面板 | 1049.63 | 1163.70 | +10.87% |
| 账户回放 | 445.89 | 389.54 | -12.64% |
| 三阶段合计 | 2018.61 | 2080.06 | +3.04% |

- 选股面板占用时间最多。独立查询和账户回放较快，三阶段合计慢约 3.04%。没有据此将湖设为默认读源。三个对照与两个候选同批回放重复使用已核面板，账户阶段另耗 586.86 秒。
- 原路径与湖路径均复现 20261228-1830 纯股原件中的 old、inc_stocks、exit_daily。每组 7 个区间 × 160 户，合计 3,360 条记录。25 个行情批次、控制证据、排名、全账户输出相同。逐户有序摘要覆盖 1,288,131 个已完成账户收盘，核对持仓数量与盯市、现金、股息、补税、费用、应收、待成交、成交、拒单及失败。试验每段 800 户中的 480 户对照也完全相同。全体采用有序摘要，逐笔明细仅限保留的代表账户。
- 第一次比较中 JSON 数组与内存元组在第一个账户不等，导致 0737 回放安全退出。统一为列表后保留逐项相等检查，0811 完整重跑通过。未产生 0737 试验结果。正常退出和故意传错版本后均恢复原读取，控制摘要和 2,210 日证券状态相同。回退测试覆盖控制与状态，未做故障后第三次全时段回放。

## 固定文件证据

前三项本机原件均在迁移前后比对 SHA-256 和文件大小。数据文件逐个摘要在 READY.json。湖目录和压缩归档均在 backend/data/ 下，压缩包 data.zip 在 backend/，不解压、不覆盖。

| 文件 | SHA-256 |
|---|---|
| stock_master.duckdb | `6938b27fbd1952a6e18326c819336e10e9e4e10be18f6a5bd67ddabbdcd051c7` |
| research.duckdb | `088ff2da74b7bd087effa1928d45e4f13463a66686ba14335ca4e617ebb96f6b` |
| ../data.zip | `54b381dd221f22da19fa2618d31e9501104dd3e079ab24b919767c5c260b9e72` |
| research_lake/20261226-v1/source.json | `081d6ef70ad392366ce07ef579e49ffdcf652986267d35dc26613d3ad09d1b6d` |
| research_lake/20261226-v1/catalog.ducklake | `0793437926d23de60d3f9143dc023c445cf4fc05be9220a97970a7f0f8b3c293` |
| research_lake/20261226-v1/READY.json | `c947a565267ead7145f2bddd1acf8051176220ea3b6aa975a63f1663d2c2c2fc` |
| research_lake/20261226-v1/reconcile.json | `8001f66f9d311a38247512372185bfb87331239e9b13def9695b083610f3d441` |
| backtests/20261229-0703-lake-source.json.gz | `3ca273f55eabfd2be0f4624b682abbb75dc10b0f7ab1ab06c73fb2320d4161b4` |
| backtests/20261229-0811-lake-control.json.gz | `abe254f154d7092ff6d5a526dfe9fe400cf3047f20a5709bf4c5364e75b50530` |
| backtests/20261229-0811-lake-trial.json.gz | `e077d67f0a3d56cf4909bc12f267b2749d2d524c733d2b05775cbf20342ffc93` |
| backtests/20261229-0811-lake-pairs.json.gz | `3eb71db91c808e6cfcf10a4ce66e570914d7b8ebbd7450e393a731c9beebcf20` |
| backtests/20261229-0811-lake-pairs-v2.json.gz | `873061699d8bce04671293d045588c16dbc8c2417f8501a19c5331b61c20d6f1` |

## 风险复核

T2 触发项为研究数据归属、双入口同版、金融时点和交易风险。架构、存储、金融独立复核均未发现阻断本轮离线验收的 P0。复核意见与修复如下。

1. 目录末端版本、数据路径、事务账本与就绪表统计均复核，快照降为 130 或行数加一会拒绝读取。未就绪、内容变化和来源漂移不静默回退到混合版本。
2. 研究报告登记三个输入档的独立摘要，并核对 7 段对照、试验前缀、计划、费表和不晋级标志。新版配对同时保留全户和同户最差值，双费率使用共同完成起点。独立复算 280 层无结论变化。
3. 当前仅准许离线复核，不删除原件、不接入默认交易流程。时点覆盖、存续偏差、开盘竞价容量、涨跌停带来源以及真正未用过的样本仍待验证。完整检验边界见[纯股结果](../research/20261229-1205-lake-pure-results.md)。

## 回归验证与现场清点

- 从 backend/ 使用现有虚拟环境运行 `uv run --extra dev python ../scripts/ci_check.py --scope backend`。最终 Ruff 通过，pytest 7,646 项通过、3 项跳过、32 条警告，未失败，测试耗时 922.99 秒。独立运行研究晋级门返回 REJECT 0/8、退出码 1，符合研究限制。文档索引共 433 份，已复核一致。
- 首次全门被季报采集中的 7 处既有静态检查问题阻断。仅拆长行、去掉未使用的 json 导入，显式保留 batched 的 strict=False。随后 4 条年报更正日测试仍拦截旧接口，修正合成目录和凭据签名以覆盖真实的 screened_directory 调用，不降低生产校验，也保留原 4 条时间断言。后续加固测试覆盖中断续跑、旧快照、统计篡改、归档替换、共同起点、模拟成交费用和错价等。
- 最终核验后只清理本次已结束的 .pytest_tmp/ci、lake-0713、lake-1201 和 lake-1204 合成测试目录，合计 1,304,494,252 字节。D 盘清理后可用 305,324,134,400 字节。未删除发布数据、锁、审计材料或任何原件。未提交或推送 Git 变更。
