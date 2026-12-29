---
doc_type: decision
status: current
as_of: 2026-12-28
note: 只查指定版本的日线、换手和研究股本。采集占用主库时可核对已发布字段，不认证交易日或计算指标。
---

# 采集期间核对已发布的股票数据

返回[路线图](../plans/roadmap.md)。[只读入口](../../backend/scripts/research/stock_publication_gaps.py)在主库被占用时仍可使用。只打开指定版本的日线和研究股本文件。不会读取主库、研究库、原始批次或账户。不会联网、采集、发布或计算因子。

## 用法

在持有本批代码及已发布文件的 `backend/` 执行。代码还在独立工作树时，使用[并行工作树方法](20261228-1827-playbook-guide.md#并行工作树)中的通用只读调用方式。

```powershell
$r = .\.venv\Scripts\python.exe -B -m scripts.research.stock_publication_gaps --start-date 2026-07-31 --as-of 2026-12-25 --symbol 000001.SZ --symbol 600000.SH --symbol 600519.SH --release-tag 20261226-1755-delisted-daily-backfill | ConvertFrom-Json
$r | Select-Object status, reason, release, valuation_issue
$r.results | Select-Object symbol, status, published_bar_count, native_gaps, valuation_gaps
if ($r.results -and -not $r.valuation_issue) {
    $r.results[0].valuation_gaps.missing_valuation
}
```

- 必须显式指定已发布版本，起止日期都包括在内。一次最多 200 个自然日、20 只不同 A 股。结束日须已过上海时间 15 时 30 分。输入日期只用于区间过滤。
- 股本按[发布链核验](20261228-1921-valuation-layers.md)，与[百日参考价](20261228-1926-stock-reference-price.md)使用相同的单行换手率、同收盘、股本、市值和 UTC 观察时间检查。仅输出可核对的日期、缺失和冲突等证据，不给出价格指标。
- 不查交易日历、上市期、停牌事件、除权事件和历史首次可得性。若所有目标股票在同一天都缺日线，这个入口无法凭空发现该交易日。完整交易日缺口仍须等主库可读后复核。

## 字段解释

| 返回字段 | 含义 |
| --- | --- |
| `checked_dates` | 按证券和日期先选最新一层，再检查股票类型、来源、报价、成交量额、是否可疑及原始编号。通过的日线才用来核对换手与股本。 |
| `excluded_bars` | 重复、可疑、周末、不可行成交等不合格行。不能据此要求补采股本。 |
| `missing_raw_id_dates` | 日线原始行编号为空。不会伪造编号或据此认证原始记录。 |
| `absent_on_peer_dates` | 同批其他股票当日有通过检查的日线，本股没有日线记录。只是对照线索，无法单凭它判断停牌或缺采。 |
| `valuation_without_bar_dates` | 有研究股本记录但没有相应日线。未按股本推断开市日。 |
| `native_gaps` | 日线原生换手率缺失与无效分别列日，不自动填入股本代理。 |
| `valuation_gaps` | 整体版本可查时，再区分个股缺行、重复、同价核验失败、时钟异常等。 |
| `observed_after_own_settlement_dates` | 已核对股本的观测时间晚于各自交易日 15 时 30 分。不能证明其他日期满足历史可得条件。 |

检查 `status`、`reason` 和 `valuation_issue`。没有可检查日线时为 `blocked`，退出码为 1。部分字段有问题时为 `partial`。股本表未发布或清单异常时，股本日期检查返回空值，保留日线结果。即使 `ok` 也只表示对已出现的行完成核对。后两种状态退出码为 0。

## 现有版本样本

以 `20261226-1755-delisted-daily-backfill` 核对 000001.SZ、600000.SH 和 600519.SH。下表为每股的行数，区间重叠，不能加总。

| 起止日期 | 可查日线 | 无原始行编号 | 原生换手缺失 | 匹配股本 | 未发布匹配股本 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2026-06-15 至 2026-11-10 | 100 | 27 | 100 | 100 | 0 |
| 2026-07-31 至 2026-12-25 | 100 | 0 | 100 | 67 | 33 |

两次查询只创建内存连接，三股的有效股本观察均晚于所对应交易日的结算时点。后一区间首次缺行日期为 11 月 11 日，精确日期见命令输出。已有 28 日原件线索与 5 日未发现单日原件的范围参见[归档核验](20261228-1827-playbook-guide.md#复核股本缺口)。已发布缺失与尚未采集应分开处理。若采集已更新，请在版本发布后重新指定新标签核对。
