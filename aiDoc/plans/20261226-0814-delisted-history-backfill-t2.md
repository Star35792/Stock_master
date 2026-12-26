---
doc_type: plan
status: current
as_of: 2026-12-26
note: >-
  步骤 2「回补退市股历史日线」的单独 T2 方案与评审材料。基于 2026-12-26 技术侦察：
  Tushare daily 端点 4/4 有界窗口实测可取到退市股历史 OHLCV，状态类端点被 provider_rejected；
  回测读取的温层 2022-2024 分区 95 只窗口内退市股 0 行。数据库专家独立复核为「有条件通过」，
  发现 P0-1（范围口径矛盾）、P0-2（温层重导出消费链未打通）及 P1-3~8。本版已按复核修正
  基线数字、明确「仅窗口内」口径、补容量/写锁/恢复 runbook 与消费链打通方案。
  P0-1/P0-2/P1-3 闭合前不得动工。
---

# 步骤 2 专项 T2：退市股历史日线回补

> 上游：[幸存者偏差修复方案](20261226-0754-survivorship-bias-fix-plan.md)。
> 本文是其步骤 2 的单独 T2 评审对象，按 [决策与提交评审协议](decision-review-protocol.md) 组织。

## 1. 变更目标与分级

**T2**。触发条款：`raw -> market` 数据批量写入与温层重导出、数据契约与血缘、回测假设
（幸存者偏差口径）、外部数据源接入评估。

目标：让回测窗口（2022-01-01～2024-04-23）内退市的 **95 只股票**在 LTD 之前的历史日线进入
`raw.daily_bar` → `market.daily_bar` → 温层 Parquet，使 `dynamic_stock_universe.py` 的
`observed` 视图能真正取到价、时点还原候选池能纳入退市股。**本步骤只解决数据层 P0，不宣称
已消除幸存者偏差**（金融专家 P1 的权益转换、验收充分性仍待步骤 3/4 闭合）。

**范围口径（[P0-1](#5-评审材料t2-固定报告模板) 裁决）**：采用**「仅窗口内」**——每只从
`max(list_date, 2022-01-01)` 至 LTD，不回补上市首日以来的全历史。理由：回测六窗最早训练起点
为 2022-05-05，因子最长回看 61 日（`HISTORY`），2022-01-01 起步已留足预热余量；全历史口径
（1990~2020 起）将达约 20,642 个窗口 / 234,331 行，是窗口内口径的 7~10 倍，属超出当前
验收目标的过度采集，与 `AGENTS.md` 单份数据/受控目录约束不符。

## 2. 技术现状侦察（2026-12-26，只读；数字经数据库专家复核修正）

### 2.1 回测实际读取的行情事实源

| 项 | 现状 |
| --- | --- |
| 回测父发布 | `data/warm/exported/20261021-1800/market/daily_bar`（`PARENT`，manifest `release_tag=20261021-1045`） |
| 父发布整体 | 10,668,757 行，2016-07-25～2026-10-19，367 个 Parquet 分区，385,765,118 B（385.8 MB），按 `trade_year`/`trade_month` 分区 |
| `verified_files()` 校验范围 | 仅 `trade_year=202[234]/**/*.parquet`，**108 个文件**逐个 SHA-256 与 manifest 比对（含 `data_0`/`data_1`/`data_2`，非仅 `data_0`） |
| 2022-2024 分区 | **3,750,375 行、5,486 只、130.5 MB、108 文件**；其中 `trade_date <= 2024-04-23` 为 2,830,857 行；`quality_status` 全 trusted |
| **窗口内 95 只退市股** | **0 行、0 只**（108 文件层级确认，与数据库专家结论一致） |
| 主库 `market.daily_bar` | 536,985 行，股票日线最早仅 2025-12-30（`hithink_finance`），历史行情不在主库 |
| 主库/温层容量 | 主库 14.7 GB（13.6 GiB，25.0 GiB 总块、free_blocks 11,006）、D 盘可用 301 GB、无 `.wal`（已 checkpoint）、研究库 39.1 MB |
| 基线 `export_summary.json` | `excluded_symbols: 4473`，`exclusion_bias` 明确「红利支付者与停牌股被系统性排除，结果不代表全市场」 |

> 修订说明：初版「1,450,349 行 / 5,315 只」系单层 glob 只命中 36 个 `data_0.parquet` 所致，
> 已按 108 文件直读更正为 3,750,375 行 / 5,486 只（[P1-4](#5-评审材料t2-固定报告模板)）。

结论：**幸存者偏差刻在温层 Parquet 分区**，主库只是近期行情。回补的主战场是温层重导出，
不是主库 `market.daily_bar` 补几行。

### 2.2 数据源可得性（关键可行性证据）

`backend/app/data_sources/delist_probe.py` 已定义 Tushare 四端点有界历史请求
（`daily` / `stk_limit` / `stock_st` / `suspend_d`），`probe_delist_history.py --collect`
为现成探测入口（只写 raw）。`raw.vendor_snapshot` / `raw.import_batch` 中
`delist_history_probe` 的实测结果：

| 端点 | 结果 | 说明 |
| --- | --- | --- |
| `daily` | **4/4 窗口成功**，共 58 行 | 002089.SZ(2024-03~04)、600695.SH(2022-05~06)、600555.SH(2022-06~07)、603996.SH(2022-04~05)，均在回测窗口附近，`items` 含完整 OHLCV、`pre_close`、`vol`、`amount` |
| `suspend_d` / `stock_st` / `stk_limit` | **11 次 `provider_rejected`** | Tushare 权限/积分不足 |
| 网络 | 6 次 `URLError` | 需重试与退避 |

样例（`002089.SZ` 退市整理期）：`["002089.SZ","20240417","0.24","0.26","0.23","0.24","0.24","875470.02","22037.976"]`
——**Tushare `daily` 可取到退市股退市前行情，数据可得性成立**。
探测留痕实测：成功 payload 1,499~1,702 B（均值 1,646 B）、失败 210~245 B、
`request_params` 360~378 B。

请求约束（`history_request`）：单个 `[0-9]{6}\.(SH|SZ)` 符号、最多 31 日历日、
`MAX_BYTES=64_000`、单次 `items ≤ 128`、响应需 `parse_float=str` 保 Decimal 文本。
**按「仅窗口内」口径**：95 只 × 平均约 13 个 31 日窗口 ≈ **1,242～1,286 次请求**
（按 `max(list_date, 2022-01-01)` 至 `delist_date` 逐只计）；对应约 **24,499 行**
（窗口内 557 个 SH 开市日，按各只退市日截断求和；min 15 / max 554 / 均 258 行）。
> 修订说明：初版「约 2,600～2,900 次请求」误按每只完整 2.3 年计、未对 `delist_date` 截断，
> 已更正。全历史口径（20,642 窗口 / 234,331 行）见 §1 裁决，不采用。

### 2.3 PIT 状态与公司行为来源

- `market.security_status_event`：**11,218,823 行**，345 退市 + 785 ST + 2,600 停牌
  （去重股票数），覆盖 2016-10-26 起 ⊇ 回测窗口，是 PIT 状态唯一事实源；因 Tushare 状态
  端点被拒，**回补的 `is_suspended`/`special_treatment_status` 必须按此表的 PIT 快照给出**，
  不得用当前值回填。其覆盖完整性为**未验证**项（[P1](#5-评审材料t2-固定报告模板)）。
- `market.corporate_action` / `raw.corporate_action`：公司行为；`dynamic_stock_universe.py`
  的 `invalid_rights` 视图依赖 `action_type='rights_issue'` 的条款完整性，**退市股 actions
  须与日线同期回补**，否则 ASOF 倍率错、序列断裂并降低入池数 Y。
- `market.adjustment_factor`：复权因子；回补按 `adjust_type='none'` 的可信未复权日线，
  消费端 `adjustments` 表按除权日前收盘与条款计算 Decimal 倍率（`dynamic_stock_universe.py:77-121`）。

### 2.4 现有写侧机制与幂等约束

- `duckdb_write_lock`（`app/utils/duckdb_write_lock.py:45-60`）：OS advisory 锁，文件
  `data/duckdb_write.lock`。`probe_delist_history.py:46-49` 每符号窗口取锁一次（timeout=10）、
  `_session` 在锁内开关连接、`db.begin()` 提交即释放，`:42-43` 请求间 `sleep(1.25)`。
  → **约 1,286 次请求的 `sleep` 下限约 27 分钟，含频限/重试可能数小时**；与
  `backfill_*.py`（timeout=120）及日常 `daily_loop` 争同一把锁，timeout=10 易超时，
  需分批与错峰。
- `raw.daily_bar` 1,012,382 行、**无唯一索引且已有 224,307 个重复业务键**；
  `market.daily_bar` 唯一索引 `ix_market_daily_bar_symbol_date_adjust`；
  `ix_slim_raw_import_batch_batch_no` 唯一。序列现值 `raw_daily_bar_id_seq`=11,726,479 /
  `market_daily_bar_id_seq`=69,418,778（远超行数），列默认值含 `nextval`、`now()`、
  `quality_status='suspect'`。→ **Parquet `COPY SELECT *` 不携带序列/默认值/唯一索引，
  不得 CTAS 重建**；`daily_bar.py:363-385` 已有 `on_conflict_do_update(symbol,trade_date,
  adjust_type)` + `manual_fixed` 保护；`industry_history_collection.py:354-424` 是「两步两事务
  规避 DuckDB 同事务 delete+insert 的 Duplicate key」的现成范式。
- 温层链路：`WarmLayerStore` 的 `WARM_TABLE_KEYS[('market','daily_bar')]` 三键、
  `table_globs():364-435` 沿父链追加 glob、`connect():592-639` UNION ALL +
  `QUALIFY row_number()...__release_rank` 去重、`_MAX_RELEASE_DEPTH=16`；
  `export_warm_layer.py:121-133` 是 `COPY (SELECT * FROM 表)` 全表重导出，
  `:273-292` 校验父链完整、`:364-369` `finally: shutil.rmtree(release_path)` + `except OSError`。
- **但 `replay_dynamic_stock_pool.py:50,51,95,111` 硬编码 `PARENT`/`BASELINE`、
  `prepare():95` 断言 `base_release_tag == PARENT.parents[1].name`、直接
  `con.read_parquet(list(files))`，不走 `WarmLayerStore`** —— 这是 [P0-2](#5-评审材料t2-固定报告模板)
  的核心，新发布下回放既读不到新增 bar 也读不到父层历史。
- 现成恢复工具（初版未引用）：`recover_duckdb_wal.py`、`reconcile_legacy_running_jobs.py`、
  `repair_index_consistency.py`；ATTACH + CHECKPOINT 口径见 `aiDoc/memory/README.md:66-68`。
- 当前残留状态：`raw.import_batch` success 20007 / partial 196 / failed 88 / **running 2**
  （`ca_akshare_20261030020233_1adf409e` 自 2026-10-29）；`metadata.job_log` **running 6**
  （均 2026-11 daily_loop/factor_pipeline）、partial 46（最近 2026-12-22
  `baostock_status_publication`）。
- **cleanup 守卫定位修正**：`finalize_prices_qfq_publish`（`curated.py:416-427` →
  `_cleanup():593-596` `shutil.rmtree` + `except OSError`）属
  `data/warm/curated/prices_qfq`（`settings.py:72` `data_lake_root="data/warm"`），与
  `data/warm/exported/` 温层发布**不同路径**，**对本步骤不直接阻断**（对并行 `daily_loop`
  仍是真风险）；本步骤的直接失败清理风险是 `export_warm_layer.py:364-369`。
  守卫本身为工作记忆（2026-10-26）记录，**未验证当前是否仍启用**。

## 3. 实施方案（P0-1/P0-2/P1-3 闭合后执行）

### 3.1 范围与清单

- 清单：`market.security` 中 `delist_date BETWEEN '2022-01-01' AND '2024-04-23'` 的 95 只
  （SH 34 / SZ 61、无 BJ、`list_date` 无 NULL）。
- 区间：**仅窗口内** —— 每只 `max(list_date, 2022-01-01)` 至 **LTD（最后交易日）**；
  硬约束 `max(trade_date) < delist_date`（更宜 < LTD）并断言，防退市后信息混入。
- **`delist_reason` 落点（P1-3）**：`market.security` 无该列、全库亦无该列，而本文明确
  不改 schema。故分类**不改表**，改为在 `aiDoc/data/` 回填策略文档中以可复核清单记录
  （强制退市 / 主动退市 / 吸收合并退市），并在 raw 批次的 `request_params` 附分类标签；
  若步骤 3 需要机读字段，另提 T2 schema 评审，不在本步骤扩范围。
- 北交所符号：`history_request` 只接受 SH/SZ；BJ 符号（如 `833874.BJ`、`833994.BJ`，
  12-18 文档记载的旧代码）单独列为不可覆盖清单，显式记录缺失原因（本清单实测无 BJ）。

### 3.2 采集（只进 raw）

- 复用 `delist_probe.py` 的 `history_request` / `fetch_history` 与 `probe_delist_history.py`
  的分批捕获、幂等与 `verify` 留痕模式；新增 `--collect-daily` 模式或独立脚本
  `scripts/ingest/backfill_delisted_daily.py`，逐符号 31 日窗口滚动请求 `daily`。
- 每次请求落 `raw.import_batch` + `raw.vendor_snapshot`：**来源、请求参数（含 `fields`）、
  `observed_at_utc`、`response_sha256`、`row_hash`、`publication_scope=raw_only`**；
  并显式记录**源复权参数声明**（Tushare `daily` 为未复权口径），防「冒名 none 双重复权」。
- 断点续采：键 `(symbol, 窗口起止, batch_no)`；失败（`provider_rejected`/`URLError`）
  单独登记并限次重试，不静默跳过；`MAX_BYTES` 与 `items ≤ 128` 校验沿用。
- **写锁策略**：短事务（每窗口一锁、提交即释放），与 `daily_loop`/`backfill_*` 错峰；
  `sleep(1.25)` 与 timeout=10 的冲突需实测评估，必要时提高 timeout 或分片执行。

### 3.3 发布到 market（幂等、受控）

- `raw.daily_bar` → `market.daily_bar` 走既有 `on_conflict_do_update` 口径；
  `adjust_type='none'`、`quality_status` / `is_suspended` / `special_treatment_status`
  按 PIT 事实（不是当前值）。
- **只 INSERT/upsert，不 CTAS 重建**（避免丢序列/唯一索引/列默认值）；若必须重建，
  先列 `duckdb_sequences()` 现值、`information_schema.columns.column_default` 与索引重建清单。
- 同一业务键按 `industry_history_collection.py:354-424` 的**两步两事务**规避 DuckDB
  同事务 delete+insert 的 Duplicate key（初版「或拆事务」表述不够具体，已收紧）。
- 与既有 8 只新退市股 bar（起点 2026-08-14）**实测交集为空**（P2-9），保留唯一键断言即可，
  不额外做去重逻辑。
- `actions`/`invalid_rights` 同期回补；核心价格/金额保持 `DECIMAL`/定点，不用 float。

### 3.4 温层重导出、血缘分离与消费链打通（P0-2）

- 新发布用**新 release tag**，作为**父链上的 delta 修订**（非并存的第二份全量事实），
  与 `20261021-1800` / 12-18 基线分离血缘；`export_warm_layer.py:273-292` 校验父链完整、
  16 层上限（`_MAX_RELEASE_DEPTH`）须核对。用 `--include-table market.daily_bar` 限制
  导出范围（delta 约 56 万行 ≈ 20 MB），避免 7 表 snapshot 峰值达数 GB。
- `_replace_directory(retain_retired=True)` 的 retired 目录属临时伴生物，须按
  `AGENTS.md` 清理约束收尾并留痕；失败清理走 `export_warm_layer.py:364-369`，
  若触发宿主批量删除守卫，按 `AGENTS.md:39` **报告阻断、不绕过**。
- **不改写既有发布**；旧发布 108 文件 SHA-256 全量不变，保留为对照基线。
- **消费链打通（P0-2 必做）**：`replay_dynamic_stock_pool.py` 的 `prepare():95` 断言
  `base_release_tag == PARENT.parents[1].name`、`verified_files()` 与 `control_digest`
  血缘均绑定旧发布，仅改 `PARENT` 不够。步骤 3 消费机制二选一（评审裁决后固定）：
  1. 改 `prepare()` 走 `WarmLayerStore.table_globs()` / `connect()`（UNION ALL +
     `__release_rank` 三键去重 + 父链合并），并参数化 `verified_files()` 与 `BASELINE`；
  2. 或自实现等价的三键去重 + 父链合并，契约测试证明「新发布下回放能读到 95 只 bar
     且父层历史不丢，去重后行数 = 父层 + 新增」。
  无论哪种，`prepare():95` 的 `base_release_tag` 断言与 `control_digest` 血缘处理须显式说明。

### 3.5 容量、峰值、写锁与失败恢复 runbook（P1-5）

| 项 | 实测/估算 |
| --- | --- |
| 可用空间 | D 盘 301 GB；主库 13.6 GiB / 25.0 GiB 总块、free_blocks 11,006；无 `.wal`（已 checkpoint） |
| 新增 raw 行 | 约 24,499 行（仅窗口内口径） |
| 留痕增量 | 约 1,286 次 × 1.65 KB ≈ **2.1 MB** JSON + import_batch ≈ 0.5 MB（相对 `vendor_snapshot` payload 986 MB 约 +0.3%） |
| 温层净增 | 约 24,499 行 = 2022-2024 分区的 **0.65%**、父发布 0.23%，按 36 B/行 ≈ **0.9 MB** |
| 发布峰值 | `--include-table market.daily_bar` delta 约 56 万行 ≈ **20 MB**；7 表 snapshot（参考 `20261222-1540-coverage-refresh` 的 `factor.factor_value` 42,853,738 行）可达数 GB → **禁止** |
| 写锁 | 约 1,286 次短事务、单次持锁毫秒~秒级；`sleep(1.25)` 下限约 27 分钟，含频限/重试可能数小时；与 `daily_loop` 争同一锁 |
| 中断恢复 | 只读核对 `(symbol, 窗口起止, batch_no)` 成功批次、`response_sha256` 与行数；用 `recover_duckdb_wal.py`（WAL 不可回放时 ATTACH 无损回放，不删 WAL）、`reconcile_legacy_running_jobs.py --list`、`repair_index_consistency.py`；残留 running/partial job_log **只用只读分类**，不改审计状态推断副作用已回滚 |

## 4. 验收口径

1. **raw 层**：约 1,242～1,286 次请求的批次留痕完整（成功/失败/重试原因可查），
   `response_sha256`/`row_hash` 可复核，源复权参数与 `observed_at_utc` 有记录；
   重复跑同窗口不增 raw 行、`batch_no` 唯一。
2. **market 层**：95 只窗口内退市股在 `market.daily_bar` 有 bar，给出**清单覆盖率阈值**与
   逐只缺失原因；`max(trade_date) < delist_date`（更宜 < LTD）在 market 与 Parquet 双侧断言
   通过；PIT 状态未用当前值回填；`actions`/`invalid_rights` 同期到位；唯一键断言无冲突。
3. **温层**：新发布分区行数与 manifest SHA-256 核对通过，血缘与 12-18 基线可区分，
   旧发布 108 文件 SHA-256 全量不变；`verified_files()` 对新发布校验通过。
4. **消费链（P0-2）**：新发布下回放能读到 95 只 bar 且父层历史不丢
   （三键去重后行数 = 父层 + 新增）；`prepare():95` 断言与 `control_digest` 血缘处理有证据。
5. **不改变既有回测结论**：12-18 基线与 #89-94 存档净值不被本次数据回补修改。

## 5. 评审材料（T2 固定报告模板）

- **变更目标与分级**：T2，见 §1。
- **触发原因**：幸存者偏差修复方案步骤 2 的 P0 阻断（退市股历史日线全平台缺失），
  数据库专家独立复核结论明确要求「新增前置步骤：回补退市股历史日线（含温层重导出），本身属 T2」；
  金融专家独立复核要求回补口径满足复权留痕、PIT 状态、上界断言、血缘分离。
- **当前阶段与近期优先级**：roadmap「研究可信基线维护 / 选股与持仓管理能力增强」下，
  属数据层修复，先于因子评估重构与组合风控。
- **受影响模块和文档**：`backend/app/data_sources/delist_probe.py`、
  `backend/scripts/ingest/probe_delist_history.py`（或新增回补脚本）、`backend/app/lake/`、
  `backend/scripts/lake/export_warm_layer.py`、`backend/app/repositories/market/daily_bar.py`、
  `backend/scripts/research/replay_dynamic_stock_pool.py`（P0-2 消费链）；
  `aiDoc/data/source-ingestion-policy.md`、`aiDoc/data/quality-validation-and-repair.md`、
  新增 `aiDoc/data/` 回填策略文档、`aiDoc/plans/roadmap.md`、本方案与上游方案。
- **评审触发条件与选择理由**：`raw -> market` 批量写入 + 温层重导出 +
  外部数据源 → **数据库专家独立复核必选**（容量、写锁、事务、失败恢复、Parquet 峰值占用，
  协议 `decision-review-protocol.md:63`）；触及退市样本时点资格与复权口径 → **金融行业专家
  独立复核必选**；P0-2 涉及事实源/跨层契约 → 建议架构师复核导出/回放契约。
- **独立复核结论**：
  - **数据库专家（已完成，结论：有条件通过，P0-1/P0-2/P1-3 闭合前不得动工）**。
    实测：主库 14.7 GB、D 盘 301 GB 可用、无 `.wal`、温层 385.8 MB，**容量不构成阻断**；
    `raw.daily_bar` 无唯一索引且有 224,307 个重复业务键；唯一索引
    `ix_market_daily_bar_symbol_date_adjust`；序列现值远超行数、列默认值含 `nextval`/`now()`；
    `market.security` 无 `delist_reason`；与 8 只新退市股交集为空；
    `daily_bar.py:363-385` 现成 upsert、`industry_history_collection.py:354-424` 两步两事务范式；
    `WarmLayerStore` 三键去重/父链合并现成，但回放不走它。
    **P0-1** 容量/范围口径矛盾（§2.2 的 2,900 请求 vs §3.1 全历史 20,642 窗口）→ 本版
    已裁决「仅窗口内」并重算（§1、§2.2、§3.5）。**P0-2** 温层重导出消费链未打通 → 本版
    已补 §3.4 二选一消费机制与契约测试。**P1-3** `delist_reason` 无落点 → 本版改为
    `aiDoc/data/` 清单 + raw 标签，不改 schema。**P1-4** 基线数字 → 已更正 375 万行。
    **P1-5** 协议 §63 缺项 → 已补 §3.5 容量/峰值/写锁/恢复 runbook。**P1-6** cleanup
    守卫定位偏差 → 已改指 `export_warm_layer.py:364-369` 并说明 `finalize_prices_qfq_publish`
    非本步骤链路。**P1-7** 幂等/序列/默认值 → 已明确只 INSERT/upsert、不 CTAS、两步两事务。
    **P1-8** dangling 状态 → 已列键、限次重试、只读分类与恢复工具。**P2-9** 8 只重叠空集，
    幂等风险被高估，保留唯一键断言即可。**P2-10** 旧发布为父链必需，不违反单份数据，
    但新发布须明确为 delta 修订、retired 目录收尾留痕。
  - **金融行业专家（上游方案已完成）**：4 项 P1（吸收合并权益转换未建模、LTD 截止、
    验收充分性、回补口径风险）已作为本方案既定输入；本步骤只做数据层，不闭合上述 P1。
  - **架构师**：P0-2 消费链打通涉及事实源/跨层契约，动工前建议补一次独立复核。
- **主代理自查及独立性缺口**：本版侦察与修正为主代理只读自查（含 108 文件直读复核
  375 万行、95 只 0 行、1,286 请求 / 24,499 行估算）；数据库专家独立复核已完成，
  金融专家上游已完成；**架构师复核为建议项、尚未执行**，列为 P1 缺口，不静默放行。
- **金融硬检查**：
  - `raw -> market` 血缘：通过（沿用 `import_batch`/`vendor_snapshot` 留痕 + 跨源对账）。
  - 公告/采集/首次可得/信号生效时间：有条件通过；回补系事后抓取，须以
    `security_status_event` 的 PIT 快照与 LTD 上界断言防未来函数；95 只在 LTD 前
    PIT 覆盖完整性为**未验证**，须在动工前抽样核实。
  - 复权、公司行为、停牌涨跌停、上市退市、历史成分、幸存者偏差：有条件通过；
    换股合并权益转换未建模属**上游步骤 3 的 P1**，本步骤只在 `aiDoc/data/` 清单留分类，
    不宣称无偏。
  - 核心金额精度：通过（沿用 DECIMAL / `parse_float=str`）。
  - 回测费用/容量/不可成交：本步骤不进入回测；容量与峰值见 §3.5。
  - 结果可复现：通过（新 release tag + manifest SHA-256 + 批次哈希）。
  - 模拟推演人工确认：不适用（不触发交易/订单）。
- **P0/P1 阻断项**：
  - **P0-1（已闭合口径裁决）**：范围二选一，已定「仅窗口内」并重算容量表。
  - **P0-2（待实施闭合）**：温层重导出消费链未打通；§3.4 已给二选一机制与契约测试，
    但需实际改 `prepare()`/`verified_files()` 并通过验收 4 才算闭合。
  - **P1-3（待用户决策/实施确认）**：`delist_reason` 无 schema 落点，本版改为文档清单 +
    raw 标签；若步骤 3 需机读字段另提 T2。
  - P1：Tushare 状态端点 `provider_rejected`（改由 `security_status_event` 提供 PIT 状态）；
    约 1,286 次请求的频限与 URLError 重试策略、写锁争用；BJ 符号不在支持范围；
    源复权参数声明与血缘分离；架构师复核（建议项）未执行。
  - P1（金融专家，上游）：吸收合并权益转换未建模、验收充分性，属步骤 3/4。
- **P2 优化建议（最多 3 条）**：
  1. 回补脚本与 `probe_delist_history.py` 的捕获/留痕逻辑收敛为共享模块，避免两套口径。
  2. 对 95 只做 `delist_reason` 分类的独立复核抽样（吸收合并 vs 强制退市各 2 只）。
  3. 温层新发布的行数/哈希对账做成可重复的只读校验脚本，供步骤 3 直接复用。
- **测试与验证**：见 §4；契约测试含「新发布下回放能读到 95 只 bar 且父层历史不丢
  （三键去重后行数 = 父层 + 新增）」「旧发布 108 文件 SHA-256 全量不变」「断点续采重复跑
  同窗口不增 raw 行、batch_no 唯一、response_sha256 稳定」「上界断言双侧」「PIT 状态/
  quality_status 不用当前值回填抽样」；另需回归 `test_doc_status_index.py`、受影响
  ingestion/lake 测试，按 `AGENTS.md` 用 `uv run --project backend python scripts/ci_check.py
  --scope backend`（本机用 `backend/.venv/Scripts/python.exe` 或备用解释器直跑）。
- **文档同步**：新增 `aiDoc/data/` 回填策略与血缘证据文档（补容量/峰值/写锁/恢复 runbook、
  `delist_reason` 分类落点，满足 `decision-review-protocol.md:63`）；更新
  `aiDoc/data/source-ingestion-policy.md`、`aiDoc/plans/roadmap.md`、上游方案步骤 2 状态；
  重跑 `scripts/doc_status_index.py` 并 `--check`。
- **明确不做**：不改因子准入闸门、策略内核参数、`a_share_cost_v1`、schema/迁移；
  不改写既有温层发布与 12-18 基线；不做全历史回补（§1 裁决）；不做 7 表 snapshot 全量
  重导出；不处理涨跌停参考价缺口（另一独立 P0），但须只读量化窗口内退市股在该缺口的
  暴露并声明；不建模换股合并权益转换（上游步骤 3 的 P1）；不宣称幸存者偏差已消除。
- **最终结论**：**修正后提交 / 有条件通过**。数据库专家复核为「有条件通过」，
  本版已闭合 P0-1 口径裁决与 P1-3~8 的方案层修正；**P0-2 消费链打通须实际实施并通过
  验收 4 才闭合**，架构师复核建议动工前补齐。P0 关闭后仍需上游步骤 3/4 闭合金融专家
  4 项 P1，方可让 `survivorship_bias_resolved=true`。
