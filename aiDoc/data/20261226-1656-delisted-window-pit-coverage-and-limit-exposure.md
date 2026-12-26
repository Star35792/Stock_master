---
doc_type: evidence
status: current
as_of: 2026-12-26
note: >-
  步骤 2 动工前的只读核实证据：95 只窗口内退市股在 2022-01-01～2024-04-23 的
  security_status_event PIT 快照 24,404/24,404 全覆盖；但最后可交易日 LTD 与
  delist_date 相差 1～81 日历日，按摘牌日作回补上界会把停牌空窗写成可交易 bar；
  温层 2022-2024 分区 limit_up/limit_down 全为 NULL，依赖 pre_close 推导。
---

# 退市窗口 PIT 状态覆盖与涨跌停参考价暴露（只读核实）

> 上游：[步骤 2 专项 T2 方案](../plans/20261226-0814-delisted-history-backfill-t2.md)、
> [幸存者偏差修复方案](../plans/20261226-0754-survivorship-bias-fix-plan.md)。
> 本文只记录 2026-12-26 的只读核实结果，**不改动任何数据、schema 或回放逻辑**。

## 1. 触发与口径

金融行业专家独立复核要求「95 只在 LTD 前 PIT 状态覆盖完整性为**未验证**，须在动工前
抽样核实」；专项方案的「明确不做」要求「只读量化窗口内退市股在涨跌停参考价缺口的暴露
并声明」。本文改为对 95 只做**全量**核实（不只是抽样），并同时量化温层参考价缺口。

口径与数据来源（全部只读）：

- 清单：`market.security` 中 `delist_date BETWEEN '2022-01-01' AND '2024-04-23'` 的 95 只
  （SH 34 / SZ 61，`list_date` 无 NULL，无 BJ）。
- 期望交易日：`market.trading_calendar` 的 `exchange='SH' AND is_open`，落在每只
  `[max(list_date, 2022-01-01), delist_date)` 区间。
- PIT 状态：`market.security_status_event` 按 `(symbol, trade_date, status)` 去重；该表
  11,218,823 行，`source_name='baostock'` / `source_type='api'`，覆盖 2016-10-26 起。
- 温层：`data/warm/exported/20261021-1800/market/daily_bar/trade_year=202[234]/**/*.parquet`
  （108 文件、3,750,375 行、5,486 只、130.5 MB），以 DuckDB `read_parquet` 只读扫描。
- 主库：`data/stock_master.duckdb` READ_ONLY；全程无落盘、无写事务、无第二份数据副本。

## 2. 核实结果

### 2.1 PIT 状态覆盖：100%，无缺口

| 项 | 值 |
| --- | --- |
| 期望 PIT 快照（95 只 × 交易日） | **24,404** |
| 实际覆盖 | **24,404（100%）** |
| 缺失行 / 有缺失的股票数 | **0 / 0** |
| 覆盖状态分布 | `st` 14,233、`normal` 7,285、`suspended` 2,886，区间内无 `delisted` |
| `delisted` 状态首日 | 比 `delist_date` **晚 1～3 个日历日**（95 只一致） |

结论：`security_status_event` 足以按 PIT 提供回补 bar 的 `is_suspended` 与
`special_treatment_status`，专项方案 §2.3、§3.3 的「不得用当前值回填」具备事实源，
此项 P1 的**覆盖完整性**可以关闭。区间取 `< delist_date` 不会漏掉摘牌前状态，
也不会把摘牌后 `delisted` 状态误当成窗口内可交易日。

> 与方案 §2.2 采集估算 **24,499 行** 的口径差异（95 行）：本文期望快照按
> `[max(list_date, 2022-01-01), delist_date)` 与实际 `status_event` 交易日集合计算；
> 采集估算按 SH 开市日逐只截断求和。两者口径不同，动工前应以逐只清单实算确定请求数，
> 不把任一估算当作精确上界。

### 2.2 真正截止是 LTD，不是摘牌日（关键风险）

以「`delist_date` 之前最后一个 `normal` / `st` 状态交易日」作为 LTD 代理（可交易日，
`suspended` 不可成交）：

| 项 | 值 |
| --- | --- |
| 有 LTD 的股票 | **94 / 95** |
| `delist_date - LTD` | min 1 / max **81** / 平均 16.38 日历日 |
| 间隔 > 30 天 | 21 只（见下） |
| LTD 之后仍为 `suspended` 的状态日 | **1,036 个**（分布在 94 只） |
| 无 LTD 的特例 | `000780.SZ`（2022-01-24 摘牌，窗口内 15 个交易日全 `suspended`） |

间隔 > 30 天的 21 只（symbol / delist_date / LTD / 间隔日历日）：

| symbol | delist_date | LTD 代理 | gap |
| --- | --- | --- | --- |
| 002503.SZ | 2023-08-11 | 2023-05-22 | 81 |
| 000616.SZ | 2023-08-23 | 2023-06-13 | 71 |
| 002504.SZ | 2023-08-21 | 2023-06-12 | 70 |
| 000671.SZ | 2023-08-16 | 2023-06-09 | 68 |
| 000732.SZ | 2023-08-04 | 2023-06-02 | 63 |
| 002113.SZ | 2023-08-11 | 2023-06-12 | 60 |
| 002002.SZ | 2024-03-18 | 2024-01-18 | 60 |
| 000587.SZ | 2023-04-03 | 2023-02-02 | 60 |
| 000918.SZ | 2023-07-28 | 2023-05-31 | 58 |
| 000666.SZ | 2023-10-26 | 2023-08-31 | 56 |
| 000667.SZ | 2023-07-14 | 2023-05-25 | 50 |
| 002118.SZ | 2023-08-04 | 2023-06-15 | 50 |
| 002740.SZ | 2024-03-04 | 2024-01-19 | 45 |
| 000540.SZ | 2023-06-30 | 2023-05-18 | 43 |
| 000150.SZ | 2023-06-09 | 2023-04-27 | 43 |
| 000046.SZ | 2024-02-07 | 2023-12-27 | 42 |
| 600077.SH | 2023-07-25 | 2023-06-13 | 42 |
| 600393.SH | 2023-07-18 | 2023-06-08 | 40 |
| 002013.SZ | 2023-03-17 | 2023-02-07 | 38 |
| 601258.SH | 2023-06-30 | 2023-05-24 | 37 |
| 600122.SH | 2023-06-26 | 2023-05-26 | 31 |

（另有 `000780.SZ` 无可交易 LTD，需单列不可覆盖清单。）

**结论**：金融专家 P1「LTD 才是真截止」在本窗口内是**可量化的实质风险**，不是理论提醒。
若按 `delist_date` 作回补上界，最长 81 天、合计 1,036 个停牌状态日会被写成可交易 bar，
形成新的可交易性偏差。回补上界断言应逐只取 LTD 代理（或经外部公告核实的 LTD），
且 `000780.SZ` 一类全程停牌样本应显式列为「无可交易日、不入池」，不能静默补零价 bar。
这与专项方案 §3.1「`max(trade_date) < delist_date`（更宜 < LTD）」方向一致，
但把「更宜」升级为**必做**：动工时须生成逐只上界清单并在 market 与 Parquet 双侧断言。

### 2.3 涨跌停参考价缺口：温层历史全 NULL，靠 `pre_close` 推导

| 数据集 | 行数 | `limit_up` / `limit_down` 非空 | 缺口 |
| --- | --- | --- | --- |
| 温层 2022-2024 分区 | 3,750,375（5,486 只、108 文件） | **0** | **3,750,375（100%）** |
| 其中 `trade_date <= 2024-04-23`（回测窗口） | 2,830,857 | 0 | 2,830,857（100%） |
| 主库 `market.daily_bar`（近期行情） | 536,985 | 227,477 | 309,508（57.6%） |

专项方案记载的「涨跌停 27.3 万行缺口」与主库近期口径同量级；**历史温层不是部分缺口，
而是整段缺失**。消费链并未静默放行：

- `app/market/price_limit.py::derive_price_limits` 从 bar **自身的 `pre_close`**（不是上一行
  `close`，避免除权日错价）按板块/ST/日期规则推导，模块 docstring 明确「列从未填充、
  推导值是研究假设而非交易所报价」；`pre_close` 缺失或非正返回 `(None, None)`，
  并声明「调用方不得把 None 解读为无限制」。
- `WarmResearchReadRepository.enrich_bar_price_limits` 在回放 `market_inputs()` 中逐 bar 调用；
  `replay_dynamic_stock_pool.py::_check_baseline_limits` 对 `(None, None)` 只累加
  `missing_limits` 计数并进报告，不把该 bar 当作已核验可成交。

**对回补的硬要求**：Tushare `daily` 端点实测含 `pre_close`（专项方案 §2.2 的 4/4 窗口
含完整 OHLCV、`pre_close`、`vol`、`amount`），回补必须原样保留该字段；否则新增约
24,499 行的涨跌停推断退化为 `(None, None)`，`missing_limits` 上升、可成交性核验出现空档。
本步骤不引入交易所涨跌停报价，属既有口径延续，**不新增系统性偏差**，但验收报告须显式
声明「回补 bar 的 `limit_up`/`limit_down` 为 NULL、涨跌停边界由 `pre_close` 推导」。

## 3. 可复算查询（不复制第二份数据）

按 `AGENTS.md` 单份数据约束，本文只保留聚合结论与高风险样本，全量 95 只上界清单由下列
只读 SQL 在动工时现算，不落盘为另一份事实：

```sql
-- 期望 PIT 快照与覆盖
WITH d AS (
  SELECT symbol, list_date, delist_date FROM market.security
  WHERE delist_date BETWEEN '2022-01-01' AND '2024-04-23'
), cal AS (
  SELECT trade_date FROM market.trading_calendar
  WHERE exchange='SH' AND is_open AND trade_date BETWEEN '2022-01-01' AND '2024-04-23'
), exp AS (
  SELECT d.symbol, c.trade_date FROM d JOIN cal c
    ON c.trade_date >= greatest(d.list_date, DATE '2022-01-01')
   AND c.trade_date < d.delist_date
), ev AS (
  SELECT DISTINCT symbol, trade_date, status FROM market.security_status_event
  WHERE trade_date BETWEEN '2022-01-01' AND '2024-04-23'
)
SELECT count(*) AS expected,
       count(*) FILTER (WHERE ev.status IS NOT NULL) AS covered
FROM exp LEFT JOIN ev USING (symbol, trade_date);

-- 逐只 LTD 代理与上界
WITH d AS (
  SELECT symbol, delist_date FROM market.security
  WHERE delist_date BETWEEN '2022-01-01' AND '2024-04-23'
), ev AS (
  SELECT DISTINCT symbol, trade_date, status FROM market.security_status_event
  WHERE trade_date BETWEEN '2022-01-01' AND '2024-04-23'
)
SELECT d.symbol, d.delist_date, max(e.trade_date) AS ltd_proxy,
       d.delist_date - max(e.trade_date) AS gap_days
FROM d LEFT JOIN ev e ON e.symbol=d.symbol AND e.trade_date < d.delist_date
                     AND e.status IN ('normal','st')
GROUP BY 1, 2 ORDER BY gap_days DESC NULLS LAST;
```

## 4. 对剩余阻断项的影响

- **已关闭**：95 只在 LTD 前 PIT 状态覆盖完整性（全量核实 100%）；涨跌停参考价缺口的
  只读暴露量化与声明口径。
- **新增必做（数据回补动工前）**：逐只 LTD 上界清单与双侧断言；`000780.SZ` 式全程停牌
  样本的单列说明；`pre_close` 保留与 `missing_limits` 声明进入验收。
- **仍未关闭**：P0-1 范围口径最终确认、`delist_reason` 分类清单落点（专项方案 P1-3）、
  上游金融专家 4 项 P1（吸收合并权益转换、LTD 截止建模、验收充分性、回补口径风险）。
  本证据文档为其中「LTD 截止」提供了量化依据，但不代替步骤 3/4 的建模与判定改造。
- **明确不做**：不改数据/状态事件/schema、不改回放与因子逻辑、不宣称幸存者偏差已消除、
  不把 LTD 代理冒充交易所公告确认的最后交易日（代理来自本地状态事件，
  与外部公告口径可能仍有差异，动工前宜对高 gap 样本做外部核实）。
