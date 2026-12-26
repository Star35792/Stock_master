---
doc_type: evidence
status: current
as_of: 2026-12-26
note: >-
  步骤 2 数据回补从动工到验收的完整证据：P0-1「仅窗口内」与 L0 ≥0.95 由用户确认，
  backfill_delisted_daily 完成 95 只窗口内退市股的 raw/market/温层链路；
  实施中修复公共写锁的短事务删除行为，并把 31 日探测窗口优化为年度分段；
  新温层发布下回放暴露的个股停牌日历缺口属上游步骤 3 的 P1，本步骤不改回测口径；
  该缺口后续由 20261226-1835-delisted-replay-pit-suspension-calibration.md 以 PIT 停牌日历闭合，
  本文件 §4 记录的「当时中断」仍是历史事实，不再回改正文。
---

# 窗口内退市股历史日线回补：执行与验收证据

> 上游：[步骤 2 专项 T2](../plans/20261226-0814-delisted-history-backfill-t2.md)、
> [幸存者偏差修复方案](../plans/20261226-0754-survivorship-bias-fix-plan.md)、
> [步骤 3/4 上游 P1 收紧方案](../plans/20261226-1705-upstream-p1-tightening-for-steps-3-4.md)。
> 数据依据：[PIT 覆盖与涨跌停暴露](20261226-1656-delisted-window-pit-coverage-and-limit-exposure.md)、
> [95 只分类清单](20261226-1700-delisted-reason-classification-and-backfill-policy.md)。

## 1. 授权、口径与门禁处理

2026-12-26 用户明确「P0-1 和 L0 阈值按建议先定，直接开工」，故：

- **P0-1 定为「仅窗口内」**：每只从 `max(list_date, 2022-01-01)` 到逐只 LTD 代理，
  不做全历史回补；理由见专项方案 §1（全历史约 20,642 窗口 / 234,331 行，超出验收目标）。
- **L0 覆盖率阈值定为 ≥0.95**，分母 = 95 只（含 `000780.SZ` 无可交易日清单样本），
  逐只给缺失原因；与项目既有覆盖率闸门同量级。
- 上游金融专家 4 项 P1 已由 [收紧方案](../plans/20261226-1705-upstream-p1-tightening-for-steps-3-4.md)
  写成可执行条款，按「步骤 2 只做数据层、步骤 3/4 再闭合」处理，用户授权覆盖原
  「P0 与 4 项 P1 未关闭前不动工」门禁；**本步骤不宣称幸存者偏差已消除**，
  `survivorship_bias_resolved` 仍为 false。

## 2. 实施内容

### 2.1 新增回补脚本

`backend/scripts/ingest/backfill_delisted_daily.py`，三个模式：
`--plan`（只读取清单/窗口统计）、`--collect`（唯一联网与写入模式）、
`--verify`（只读验收报告）。按 `AGENTS.md` 从 `backend/` 以
`-m scripts.ingest.backfill_delisted_daily` 运行。

- 清单与逐只 LTD 代理、PIT 状态在启动时由只读 DuckDB 连接一次读入内存，
  不落第二份事实；分类从 [95 只清单](20261226-1700-delisted-reason-classification-and-backfill-policy.md)
  表格解析，脚本不复制分类事实。
- **每只每年一段（365 自然日）** 由 `request_for()` 构造 Tushare `daily` 请求，
  复用 `app.services.delist_probe.capture/records/_trade` 的响应校验与
  手/千元 → 股/元单位换算；`records`/`capture` 以显式 `max_rows` 参数放行年度响应，
  默认 128 行的探测器契约不变。
- raw 契约：`dataset=delist_daily_backfill` 的 `raw.import_batch` +
  `raw.vendor_snapshot`，含 `observed_at_utc`、`response_sha256`、
  `publication_scope=raw_only`、`pit_verified=false`、
  **`source_adjust_flag='none'`** 源复权声明与
  `delist_reason`/`delist_subtype`/`evidence_level`/`source_ref` 标签。
  成功快照按 `(dataset, snapshot_date, row_hash)` 复用，失败单独留痕限次重试。
- 发布：同一短事务内写 `raw.daily_bar` 与 `market.daily_bar`，
  走 `DailyBarRepository.upsert_from_raw` 的 `manual_fixed` 保护，
  只 INSERT/upsert、不 CTAS；`selected_raw_id` 指向同批次 raw 行。
- PIT 映射：只写 `security_status_event` 中 `normal`/`st` 的交易日，
  `is_suspended=false`、`special_treatment_status` 分别为 `normal`/`st`；
  `suspended` 与状态缺失日跳过并计数；`trade_date > ltd_proxy` 直接抛错。
  `pre_close` 原样保留，`limit_up`/`limit_down` 保持 NULL。
- 断点续采：`done` 精确匹配已完成请求 key，`done_intervals` 把历史短窗口请求
  合并成区间，用 `fully_covered()` 跳过已被完全覆盖的年度窗口（幂等、不重复写）。
- 契约测试 `backend/tests/test_backfill_delisted_daily.py` 覆盖分类清单、
  年度窗口请求与 LTD 上界、PIT 状态与字段口径、幂等复用、越过 LTD 拒绝、
  停牌/缺失状态跳过、历史短窗口覆盖合并；`test_delist_probe.py` 增补
  `max_rows` 显式上限的公共契约测试。

### 2.2 公共写锁的结构修复（实施中触发的 P0）

首次全量采集约 4 分钟后被宿主拦截退出：
`[safe-delete][SAFE_DELETE_BULK_CONFIRM_REQUIRED] {"count":50,"threshold":50,"scope":"turn",
"targets":[".../data/duckdb_write.lock"]}`。根因是
`app/utils/duckdb_write_lock.py` 每次 `duckdb_write_lock` 退出都
`path.unlink(missing_ok=True)` 删除诊断 PID 文件，而回补按「每窗口一个短事务」
取锁，累计 50 次删除即触发守卫。按 `AGENTS.md` 工程规则「同一类可机械识别的错误
反复出现时，优先改进代码结构」处理，**未用分片规避删除计数、未用改名或脚本包装绕过拦截**：

- 释放时改为覆盖写 `0\nos_lock_v1\n` 标记，文件常驻、不再产生删除操作；
- `.guard` 的 OS advisory 互斥与「绝不按年龄抢占活锁」完全不变，
  `_legacy_holder_alive()` 仍以第二行 `os_lock_v1` 认定现代持有者已释放；
- `tests/test_duckdb_write_lock.py` 的 5 处 `assert not lock.exists()`
  同步改为断言释放标记；`aiDoc/memory/README.md` 的「强杀后残留锁」条目更正口径。

T2 评审简表（公共工具改动）：

| 项 | 结论 |
| --- | --- |
| 触发原因 | 公共写锁在短事务负载下频繁删除诊断 PID 文件，触发宿主批量删除守卫并中断数据回补 |
| 项目现状 | 步骤 2 数据层修复进行中；锁为全项目写入互斥的公共工具，`.guard` 语义不可变 |
| 证据 | 守卫日志（count=50/threshold=50/scope=turn）、`duckdb_write_lock.py` 原 `unlink`、锁契约测试 |
| 风险等级 | T2（公共工具与测试契约），但改动限于「释放时覆盖写而非删除」，不改变互斥与抢占规则 |
| 阻断项 | 无遗留；不删除文件后守卫不再触发 |
| 验证结果 | `test_duckdb_write_lock.py` 8 项 + `test_backfill_delisted_daily.py` 8 项通过，ruff 通过 |
| 文档同步 | `aiDoc/memory/README.md` 更正、`aiDoc/data/source-ingestion-policy.md` §19、本证据文档、roadmap |

### 2.3 年度分段优化（用户质疑后的口径修正）

首次全量采集以 31 日窗口运行到 200/1138 窗口被用户取消。用户质疑「退市了不是就没有
交易了吗、是不是在关心退三板」，核实结论与优化：

- **不采退市后数据**：上界是逐只 LTD，脚本按 `[0-9]{6}.(SH|SZ)` 校验，
  三板代码不进清单；`000780.SZ` 窗口内 15 个交易日全 suspended、无可交易 LTD，
  列入 `unreachable_symbols`。补的是**退市之前、它们在回测六窗 #89-94 当时还活着**
  的行情，正是时点股票池漏掉它们造成的幸存者偏差。
- **慢的原因是复用了探测器窗口**：`app/data_sources/delist_probe.py:24` 的
  `history_request()` 硬编码 `<=30` 天（为「退市后是否还有数据」探测设计），
  95 只被切成 1,194 个窗口；每窗口 1.25s 频限 sleep + 一次短事务 ≈ 4.8s，
  全量约 90 分钟。只读试探证明 `daily` 一次可取 2022-01-01～2024-04-23 整段
  （88 行、无报错），`MAX_BYTES=64_000` 仍作硬兜底。
- 改为年度分段后 **计划窗口降至 150**（94 只可达），`--plan` 显示已覆盖 35、
  待采 115；续采 697 秒（约 11.6 分钟）完成，EXIT=0、115/115 窗口成功、
  16,089 行响应 / 16,088 行发布 / 1 行 suspended 跳过。

## 3. 验收结果（2026-12-26 全链路）

### 3.1 数据与血缘

`--verify` 报告（只读）：

| 项 | 结果 |
| --- | --- |
| 范围 / 分母 / 覆盖 | 94 只可达 + `000780.SZ` 不可达；94/95 = **0.989474 ≥ 0.95**，L0 通过 |
| market / raw 行数 | 各 **21,518** 行，`sources=['tushare']` |
| `pre_close` 保留 | 全部 21,518 行非空；`limit_up`/`limit_down` 填充 0（`missing_limits` 声明） |
| PIT 映射 | `suspended_rows=0`、`st_rows=14,233`（与 PIT 快照 st 分布一致） |
| 上界 | `market_ltd_bound_ok=true`，逐只 `max(trade_date) <= LTD` |
| 批次 / 快照 | 404 个 `success` 批次、404 个快照、404 个不同 `row_hash`；响应 21,540 行 / 接受 21,539 行 |

### 3.2 温层 delta 重导出与消费链

`--include-table market.daily_bar --base-release-tag 20261223-0926-checkpoint`
发布 **`20261226-1755-delisted-daily-backfill`**：558,503 行、177 个 Parquet 文件、
`export_summary.json all_ok=true`、`校验通过: 源表 558503 行 == Parquet 558503 行`。
`latest_release_tag` 自动指向新 tag；`release_lineage` 为 2 层（新 tag + checkpoint），
`table_globs` 9 个物理层，`verified_files()` **737 个文件** manifest SHA-256 全通过，
`warm_daily_bar_view()` 含 UNION ALL + `__release_rank` 三键 QUALIFY，
`check_baseline_anchor()` 通过。

**三键对比（父层历史不丢、新增键精确）**：

| 视图 | 2022-2024 行数 | 只数 |
| --- | --- | --- |
| checkpoint 父链 | 2,745,045 | 5,266 |
| 新发布 | 2,766,563 | 5,360 |

父层键在新视图中 **0 缺失**，新视图相对父链 **新增 21,518 个键**（恰等于回补行数），
且新增键全部来自 `tushare` 回补批次。相对 `20261021-1800` 基线（2,830,857 行 / 5,421 只）
行数较少，是因为专项方案 §3.4 要求的**血缘分离**：新发布走 checkpoint 链，
`20261021-1800` 是另一条并存的对照基线，不参与新链合并；旧发布文件未改写。

### 3.3 回放与回归

- **默认发布回归**：`replay_dynamic_stock_pool`（默认 `20261021-1800`）EXIT=0，
  #89-94 `check_control()` 逐日净值比对通过，三组 `equity_sha256` 与存档一致
  （`ca53cb3b…` / `2ae509cf…` / `9717d59a…`）。
- **新发布消费链**：`--release-tag 20261226-1755-delisted-daily-backfill` 回放
  #89、#90 跑通且 `check_control()` 通过；**#91 在 2023-05-05 中断**：
  `missing trusted held-position bar on open date 2023-05-05: 600767.SH`。诊断见 §4，
  属研究侧回测假设缺口，本步骤不改回测引擎、不合成停牌 bar。
- **全量测试**：2721 passed / 3 skipped；首次运行有 1 项
  `test_doc_status_index.py::test_index_is_generated_from_frontmatter` 因新增本证据文档
  未重建索引而失败，重建索引 + `--check` 后该测试与 43 项相关测试全部通过（44 passed）。
  ruff 全后端通过。

## 4. 明确不做与已知缺口

- 不改 `market.security` / `corporate_action` schema，不新增 `delist_reason` 机读列；
  不做全历史回补、不做 7 表 snapshot 全量重导出、不改写既有发布。
- 不建模换股权益转换（步骤 3 的 P1）、不改 `survivorship_bias_resolved` 硬编码。
- **新发布回放 #91 中断的根因（上游步骤 3 的 P1，不是本步骤数据缺陷）**：
  `600767.SH`（退市运盛，`delist_date=2023-06-29`）是 95 只之一，已回补 333 行到
  LTD 2023-06-20；2023-05-05 的 PIT 状态为 `suspended`（4/28～6/29 共 25 个停牌状态日），
  回补按设计不写停牌 bar。但 `WarmResearchReadRepository.load_execution_calendar()`
  按交易所全局日历生成执行日、不排除个股停牌日，`app/backtest/engine.py:363` 的
  `missing trusted held-position bar` 因此报错。补齐退市股后它们首次入池，才暴露这一
  既有回测假设；修补需改执行日历/成交截止口径（T2，见
  [步骤 3/4 收紧方案](../plans/20261226-1705-upstream-p1-tightening-for-steps-3-4.md)
  的 P1-2「LTD 成交截止」与 P1-3 验收三层计数），本步骤不擅自改回测口径、
  也不以合成停牌 bar 掩盖缺口。
- **已知缺口**：95 只在回补窗口内 `market.corporate_action` 为 0 行，不能证明历史上
  无除权除息；消费端 `adjustments` 倍率对这些标的恒为 1 属未验证假设。
- B/C 级证据（2023 年 43 只强制退市、`603555.SH`）按级声明，不得当 A 级机读使用。
- LTD 代理来自本地状态事件而非交易所公告；高 gap 样本仍待外部核实升级。
