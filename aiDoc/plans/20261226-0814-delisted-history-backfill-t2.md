---
doc_type: plan
status: current
as_of: 2026-12-26
note: >-
  步骤 2「回补退市股历史日线」的单独 T2 方案与评审材料。基于 2026-12-26 技术侦察：
  Tushare daily 端点 4/4 有界窗口实测可取到退市股历史 OHLCV，suspend_d/stock_st/stk_limit
  端点被 provider_rejected；回测读取的温层 2022-2024 分区 95 只窗口内退市股 0 行。
  评审通过后动工，不关闭本步骤 P0 不得进入步骤 3/4。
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

## 2. 技术现状侦察（2026-12-26，只读）

### 2.1 回测实际读取的行情事实源

| 项 | 现状 |
| --- | --- |
| 回测父发布 | `data/warm/exported/20261021-1800/market/daily_bar`（`PARENT`，manifest `release_tag=20261021-1045`） |
| 父发布整体 | 10,668,757 行，2016-07-25～2026-10-19，367 个 Parquet 分区，385.8 MB，按 `trade_year`/`trade_month` 分区 |
| `verified_files()` 校验范围 | 仅 `trade_year=202[234]/**/*.parquet`，逐个 SHA-256 与 manifest 比对 |
| 2022-2024 分区 | 1,450,349 行、5,315 只股票、2022-01-04～2024-12-31 |
| **窗口内 95 只退市股** | **0 行、0 只**（回测实际读取的分区层级确认，与数据库专家结论一致） |
| 主库 `market.daily_bar` | 536,985 行，股票日线最早仅 2025-12-30（`hithink_finance`），历史行情不在主库 |
| 基线 `export_summary.json` | `excluded_symbols: 4473`，`exclusion_bias` 明确「红利支付者与停牌股被系统性排除，结果不代表全市场」 |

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

请求约束（`history_request`）：单个 `[0-9]{6}\.(SH|SZ)` 符号、最多 31 日历日、
`MAX_BYTES=64_000`、单次 `items ≤ 128`、响应需 `parse_float=str` 保 Decimal 文本。
按 95 只 × 约 2.3 年 ≈ 每只约 28 个 30 日窗口 ≈ **约 2,600～2,900 次请求**，
需考虑频限、失败重试与断点续采。

### 2.3 PIT 状态与公司行为来源

- `market.security_status_event`：345 退市 + 785 ST + 2,600 停牌，覆盖 2016-10-26 起
  ⊇ 回测窗口，是 PIT 状态唯一事实源；因 Tushare 状态端点被拒，**回补的
  `is_suspended`/`special_treatment_status` 必须按此表的 PIT 快照给出**，不得用当前值回填。
- `market.corporate_action` / `raw.corporate_action`：公司行为；`dynamic_stock_universe.py`
  的 `invalid_rights` 视图依赖 `action_type='rights_issue'` 的条款完整性，**退市股 actions
  须与日线同期回补**，否则 ASOF 倍率错、序列断裂并降低入池数 Y。
- `market.adjustment_factor`：复权因子；回补按 `adjust_type='none'` 的可信未复权日线，
  消费端 `adjustments` 表按除权日前收盘与条款计算 Decimal 倍率（`dynamic_stock_universe.py:77-121`）。

### 2.4 现有写侧机制

- `duckdb_write_lock`（`app/utils/duckdb_write_lock.py`）：现有写锁。
- `raw.import_batch` / `raw.vendor_snapshot`：留痕（来源、`request_params`、
  `response_sha256`、`observed_at_utc`、`publication_scope=raw_only`、`pit_verified=false`）。
- 温层发布/导出：`backend/app/lake/`、`scripts/lake/`、`verified_files()` 的 manifest 校验。
- **已知运维风险**：工作记忆记录 `daily_loop cleanup` 的 `_cleanup` 用 `shutil.rmtree` 删退役
  `prices_qfq` 目录会触发宿主 >50 文件批量删除守卫（`SAFE_DELETE_BULK_CONFIRM_REQUIRED`），
  进程 SystemExit、`except OSError` 抓不住；`build_prices_qfq_from_db` 已跳过 compaction 规避，
  但 `finalize_prices_qfq_publish` 漏了。**温层重导出前必须复核此路径**，否则可能留下
  dangling `partial` job_log 与孤儿目录。

## 3. 实施方案（本 T2 评审通过后执行）

### 3.1 范围与清单

- 清单：`market.security` 中 `delist_date BETWEEN '2022-01-01' AND '2024-04-23'` 的 95 只，
  按 `delist_reason` 分类（强制退市 / 主动退市 / 吸收合并退市）供步骤 3 使用。
- 区间：每只 `list_date` 至 **LTD（最后交易日）**；硬约束
  `max(trade_date) < delist_date`（更宜 < LTD）并断言，防退市后信息混入。
- 北交所符号：`history_request` 只接受 SH/SZ；BJ 符号（如 `833874.BJ`、`833994.BJ`，
  12-18 文档记载的旧代码）单独列为不可覆盖清单，显式记录缺失原因。

### 3.2 采集（只进 raw）

- 复用 `delist_probe.py` 的 `history_request` / `fetch_history` 与 `probe_delist_history.py`
  的分批捕获、幂等与 `verify` 留痕模式；新增一个 `--collect-daily` 模式或独立脚本
  `scripts/ingest/backfill_delisted_daily.py`，逐符号 30 日窗口滚动请求 `daily`。
- 每次请求落 `raw.import_batch` + `raw.vendor_snapshot`：**来源、请求参数（含 `fields`）、
  `observed_at_utc`、`response_sha256`、`row_hash`、`publication_scope=raw_only`**；
  并显式记录**源复权参数声明**（Tushare `daily` 为未复权口径），防「冒名 none 双重复权」。
- 断点续采：按 `(symbol, 窗口起止)` 记录已成功批次，失败（`provider_rejected`/`URLError`）
  单独登记并限次重试，不静默跳过；`MAX_BYTES` 与 `items ≤ 128` 校验沿用。

### 3.3 发布到 market（幂等、受控）

- `raw.daily_bar` → `market.daily_bar` 走既有跨源对账口径；`adjust_type='none'`、
  `quality_status` / `is_suspended` / `special_treatment_status` 按 PIT 事实（不是当前值）。
- **与既有 8 只新退市股 bar（起点 2026-08-14）幂等去重**，避免触发
  `dynamic_stock_universe.py:71-74` 的 ambiguous bar 断言。
- `actions`/`invalid_rights` 同期回补；同一业务键用 `ON CONFLICT DO UPDATE` 或拆事务
  （工作记忆：DuckDB 同事务 delete+insert 同键会报 Duplicate key）。
- 核心价格/金额保持 `DECIMAL`/定点，不用 float。

### 3.4 温层重导出与血缘分离

- 重导出 `trade_year=202[234]` 分区前先复核 `finalize_prices_qfq_publish` 的 cleanup 守卫风险；
  新发布用**新 release tag**，与 `20261021-1800` / 12-18 基线分离血缘，
  `control_digest`/manifest SHA-256 随之更新并单独记录。
- **不改写既有发布**；旧发布保留为对照基线，新发布仅供步骤 3 的时点还原重跑使用。
- 抽样分区核对行数与 manifest SHA-256；`verified_files()` 的校验逻辑相应指向新发布或
  在步骤 3 中以参数化方式切换（不硬改旧回放的 `PARENT`）。

## 4. 验收口径

1. **raw 层**：约 2,600～2,900 次请求的批次留痕完整（成功/失败/重试原因可查），
   `response_sha256`/`row_hash` 可复核，源复权参数与 `observed_at_utc` 有记录。
2. **market 层**：95 只窗口内退市股在 `market.daily_bar` 有 bar，给出**清单覆盖率阈值**与
   逐只缺失原因；`max(trade_date) < delist_date`（更宜 < LTD）断言通过；与既有 8 只无重复键；
   PIT 状态未用当前值回填；`actions`/`invalid_rights` 同期到位。
3. **温层**：新发布分区行数与 manifest SHA-256 核对通过，血缘与 12-18 基线可区分，
   旧发布未被改写；`verified_files()` 对新发布校验通过。
4. **不改变既有回测结论**：12-18 基线与 #89-94 存档净值不被本次数据回补修改。

## 5. 评审材料（T2 固定报告模板）

- **变更目标与分级**：T2，见 §1。
- **触发原因**：幸存者偏差修复方案步骤 2 的 P0 阻断（退市股历史日线全平台缺失），
  数据库专家独立复核结论明确要求「新增前置步骤：回补退市股历史日线（含温层重导出），本身属 T2」；
  金融专家独立复核要求回补口径满足复权留痕、PIT 状态、上界断言、血缘分离。
- **当前阶段与近期优先级**：roadmap「研究可信基线维护 / 选股与持仓管理能力增强」下，
  属数据层修复，先于因子评估重构与组合风控。
- **受影响模块和文档**：`backend/app/data_sources/delist_probe.py`、
  `backend/scripts/ingest/probe_delist_history.py`（或新增回补脚本）、`backend/app/lake/`、
  `backend/scripts/lake/`、`backend/app/repositories/market/daily_bar.py`；
  `aiDoc/data/source-ingestion-policy.md`、`aiDoc/data/quality-validation-and-repair.md`、
  新增 `aiDoc/data/` 回填策略文档、`aiDoc/plans/roadmap.md`、本方案与上游方案。
- **评审触发条件与选择理由**：`raw -> market` 批量写入 + 温层重导出 +
  外部数据源 → **数据库专家独立复核必选**（容量、写锁、事务、失败恢复、Parquet 峰值占用）；
  触及退市样本时点资格与复权口径 → **金融行业专家独立复核必选**；
  涉及跨层事实源变更 → 建议架构师复核导出/回放契约。上游方案的两角色独立复核结论
  （数据库专家 P0、金融专家 4 项 P1）已作为本步骤的既定评审输入，不再重复得出。
- **独立复核结论**：本步骤的独立复核在动工前按上条补齐；上游两角色结论已齐备
  （见上游方案「独立复核结论」节）。
- **主代理自查及独立性缺口**：本次侦察为主代理只读自查；本步骤动工前需按上条完成
  触发式独立复核，缺口不得静默放行。
- **金融硬检查**：
  - `raw -> market` 血缘：通过（沿用 `import_batch`/`vendor_snapshot` 留痕 + 跨源对账）。
  - 公告/采集/首次可得/信号生效时间：有条件通过；回补系事后抓取，须以
    `security_status_event` 的 PIT 快照与 LTD 上界断言防未来函数。
  - 复权、公司行为、停牌涨跌停、上市退市、历史成分、幸存者偏差：有条件通过；
    换股合并权益转换未建模属**上游步骤 3 的 P1**，本步骤只按 `delist_reason` 分类留痕，
    不宣称无偏。
  - 核心金额精度：通过（沿用 DECIMAL / `parse_float=str`）。
  - 回测费用/容量/不可成交：本步骤不进入回测，沿用既有声明。
  - 结果可复现：通过（新 release tag + manifest SHA-256 + 批次哈希）。
  - 模拟推演人工确认：不适用（不触发交易/订单）。
- **P0/P1 阻断项**：
  - P0：退市股历史日线缺失（本文即关闭方式）；关闭前不得进入步骤 3/4。
  - P1：`finalize_prices_qfq_publish` cleanup 守卫风险（重导出前复核）；
    Tushare 状态端点 `provider_rejected`（改由 `security_status_event` 提供 PIT 状态）；
    约 2,900 次请求的频限与 URLError 重试策略；BJ 符号不在 `history_request` 支持范围；
    源复权参数声明与血缘分离。
- **P2 优化建议（最多 3 条）**：
  1. 回补脚本与 `probe_delist_history.py` 的捕获/留痕逻辑收敛为共享模块，避免两套口径。
  2. 对 95 只做 `delist_reason` 分类的独立复核抽样（吸收合并 vs 强制退市各 2 只）。
  3. 温层新发布的行数/哈希对账做成可重复的只读校验脚本，供步骤 3 直接复用。
- **测试与验证**：见 §4；另需回归 `test_doc_status_index.py`、受影响 ingestion/lake 测试，
  按 `AGENTS.md` 用 `uv run --project backend python scripts/ci_check.py --scope backend`
  （本机用 `backend/.venv/Scripts/python.exe` 或备用解释器直跑）。
- **文档同步**：新增 `aiDoc/data/` 回填策略与血缘证据文档；更新
  `aiDoc/data/source-ingestion-policy.md`（外部源与质量状态）、`aiDoc/plans/roadmap.md`、
  上游方案步骤 2 状态；重跑 `scripts/doc_status_index.py` 并 `--check`。
- **明确不做**：不改因子准入闸门、策略内核参数、`a_share_cost_v1`、schema/迁移；
  不改写既有温层发布与 12-18 基线；不处理涨跌停参考价缺口（另一独立 P0），
  但须只读量化窗口内退市股在该缺口的暴露并声明；不建模换股合并权益转换
  （上游步骤 3 的 P1，本步骤只留分类）；不宣称幸存者偏差已消除。
- **最终结论**：**修正后提交 / 评审通过后动工**。P0 关闭后仍需上游步骤 3/4 闭合
  金融专家 4 项 P1，方可让 `survivorship_bias_resolved=true`。
