---
doc_type: decision
status: current
as_of: 2026-12-28
note: 第二轮研究索引。列出采集期间可用的只读入口、证据、留待补齐的字段和十个代码提交。
---

# QuantsPlaybook 第二轮研究入口与待补数据

返回[路线图](../plans/roadmap.md)及[第一轮使用说明](20261228-1827-playbook-guide.md)。按[同一参考版本](https://github.com/hugo2046/QuantsPlaybook/tree/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39)挑选可以逐项验算的问题，按本地交易单位、发布版本和可用时点实现。只做单个收盘日的研究诊断与数据核验，未运行回测。代码在 `research/playbook-20261228`。

## 采集期间先查已发布数据

主库正被占用时使用[发布缺口查询](20261228-1939-stock-publication-gaps.md)。在原工作树的 `backend/` 打开 PowerShell，代码与数据仍分处两个同级工作树时，可直接执行以下整段。只调用本机解释器、温层文件和内存数据库，不获取写锁、不访问网络。行业 ETF 入口单独沿用持有原数据库的采集模块，保留其归属校验。

```powershell
$code = (Resolve-Path -LiteralPath '..\..\stock_master_playbook\backend').Path
$playbook = @'
import runpy, sys
from pathlib import Path
root = Path(sys.argv.pop(1)).resolve(strict=True)
entry = sys.argv.pop(1)
if entry in ('industry_rotation', 'industry_participation'):
    import scripts.research
    scripts.research.__path__ = [str(root / 'scripts' / 'research'), *scripts.research.__path__]
else:
    sys.path.insert(0, str(root))
runpy.run_module('scripts.research.' + entry, run_name='__main__')
'@
$release = '20261226-1755-delisted-daily-backfill'
$stocks = @('--symbol', '000001.SZ', '--symbol', '600000.SH', '--symbol', '600519.SH')
$r = & .\.venv\Scripts\python.exe -B -c $playbook $code stock_publication_gaps --start-date 2026-07-31 --as-of 2026-12-25 @stocks --release-tag $release | ConvertFrom-Json
$r | Select-Object status, reason, release, valuation_issue, control_database_opened | Format-List
$summary = foreach ($row in $r.results) {
    [pscustomobject]@{
        symbol = $row.symbol
        status = $row.status
        checked = $row.checked_dates.Count
        native_missing = if ($row.checked_dates) { ($row.native_gaps.missing_turnover_pct | Measure-Object).Count }
        shares_missing = if ($row.checked_dates -and -not $r.valuation_issue) { ($row.valuation_gaps.missing_valuation | Measure-Object).Count }
    }
}
$summary | Format-Table -AutoSize
if ($r.results -and -not $r.valuation_issue) {
    $r.results[0].valuation_gaps.missing_valuation
}
```

- 在指定版本上，三只股票各有 100 条可查日线，各缺 100 条原生换手率和同一组 33 条已发布股本。上述命令显示每只股票的数量以及第一只的明细。可进一步查看各自的 `excluded_bars`、`native_gaps` 和 `valuation_gaps`。股本清单异常时，股本列留空。
- 新版本发布后只替换 `$release` 重新核对。全部股票同时缺失的交易日无法由这个查询发现，不能把日线条数当作连续交易日证明。分支已整合至数据所在工作树时，改用各专题的 `-m scripts.research.模块名` 命令。

## 本轮提交与用途

| 提交 | 入口与说明 | 本次核对 |
| --- | --- | --- |
| `3fc0663` | [隔夜与日间变化](20261228-1841-stock-session-returns.md) | 截至 2026-12-25，三股各 61 个收盘，9 个有序对含 3 个自身对照。两个方向各有 60 个配对观察，未把缺失当零。 |
| `5f2c089` | [五分钟价量相关性](20261228-1845-intraday-correlation.md) | 保留 20 日均值、波动和斜率的独立计算。仅合成样本通过，真实归档只对账，不生成完整 CPV。 |
| `95bfbeb` | [指数分布与趋势](20261228-1851-index-distribution.md) | 沪深 300 分开核对主库和指定温层的 60 日样本。输出 2 至 7 阶原点矩、当日及 60 日上行与下行幅度、20 日重复中位数拟合值。 |
| `c229264` | [股票振幅与成交均价偏差](20261228-1858-stock-activity.md) | 样本三股均可做 60 日振幅分组和五日均价偏差。600519.SH 的长窗跨过 12 月 18 日的公司行为，受影响部分留空。 |
| `3eb1c38` | [三年营收与净资产收益率](20261228-1900-annual-revenue.md) | 000651.SZ、600338.SH、600519.SH 的 2023 至 2025 年主源能算两段同比、斜率和复合增速。600000.SH 按金融行业规则排除。 |
| `0ee7131` | [行业 ETF 参与度与凸显度](20261228-1913-industry-participation.md) | 12 月 25 日固定 12 只基金中，4 只高于 20 日均值，3 只高于 60 日均值，1 只高于此前 20 日最高收盘。仅描述固定篮子。 |
| `3ea138b` | [股本发布链核验](20261228-1921-valuation-layers.md) | 旧链和检查点都对应相同的四层。验证声明、分区、日期、行数和有依据的内容摘要，拒绝未声明目录覆盖旧层。 |
| `d1c616f` | [百日换手衰减参考价](20261228-1926-stock-reference-price.md) | 11 月 10 日样本只有股本代理可算。12 月 25 日窗口两种输入均不完整。股本记录均为事后观察，不能推断实际账户成本。 |
| `0ac7cfb` | [单笔金额与成交笔数](20261228-1931-trade-size-bounds.md) | 修正最少笔数下的 64 次误拒。2,058 组手工可复现的小样本全部符合整股、整分穷举结果。没有接入推算的成交笔数。 |
| `9006a4f` | [采集期间的缺口查询](20261228-1939-stock-publication-gaps.md) | 只看已发布行。其他股票的无效记录不会作为缺日期的依据。 |

## 尚缺的输入

1. **股本与换手率**。上述 33 日表示该版本没有可用股本。按[此前的原件核验](20261228-1827-playbook-guide.md#复核股本缺口)，其中 28 日已有可核对的单日原件。未找到相应单日原件的是 2026-11-11、12-22、12-23、12-24、12-25。还须排除区间采集和后续版本。已保留复核、候选日期及采集入口，未执行补采。已核原件未混入百日价格，代理不填原生换手率。
2. **逐日成交笔数**。五个日线分项不依赖笔数。单笔金额另需目标 20 日的真实笔数和首个目标日的前收。按 `trade_size_20.required_dates` 对照。不能用成交股数、分钟条数或账户成交数替代。
3. **年报**。三家非金融公司仅有主源分项，保留 `unconfirmed`。未接纳独立第二来源，债务期限等分项仍有缺口，公开五分合计保持空值。
4. **五分钟原件**。以四只股票各 20 个交易日为例，80 个证券日中，75 个未找到单日归档，另 5 个需要对账，没有逐日完全一致的样本。分钟输入未获独立接纳。详见[核验字段与原件入口](20261228-1845-intraday-correlation.md#查已有数据)。

| 证券 | 检查区间 | 未找到归档 | 需对账的交易日及差异 |
| --- | --- | ---: | --- |
| 601997.SH | 2026-10-26 至 11-20 | 18 | 11-19、11-20 成交额 |
| 601998.SH | 2026-10-26 至 11-20 | 19 | 11-20 最低价与成交额，另有公司行为 |
| 601398.SH | 2025-12-29 至 2026-01-27 | 19 | 01-23 成交额 |
| 600887.SH | 2025-12-29 至 2026-01-27 | 19 | 01-27 最高价与成交额 |

前两只股票的核对窗口还存在日线来源变化。分开看 `missing_archive`、`reconcile_dates`、`mixed_daily_sources` 和 `scale_break_dates`。表中只计一次证券日。两组样本只说明这次覆盖，不能外推到全市场。

## 主库可读后按需检查

保留首段 PowerShell 变量，每次选一条。下面均为只读入口。若报库忙，本次可用性未知，不能据此增加缺采数。

```powershell
& .\.venv\Scripts\python.exe -B -c $playbook $code stock_session_returns --as-of 2026-12-25 @stocks --release-tag $release
& .\.venv\Scripts\python.exe -B -c $playbook $code stock_activity --as-of 2026-12-25 @stocks --release-tag $release
& .\.venv\Scripts\python.exe -B -c $playbook $code stock_reference_price --as-of 2026-11-10 @stocks --release-tag $release
& .\.venv\Scripts\python.exe -B -c $playbook $code stock_path_snapshot --as-of 2026-12-25 @stocks --release-tag $release --review-archived-shares
& .\.venv\Scripts\python.exe -B -c $playbook $code index_distribution --as-of 2026-12-25 --symbol 000300.SH --main-market
& .\.venv\Scripts\python.exe -B -c $playbook $code index_distribution --as-of 2026-12-25 --symbol 000300.SH --release-tag $release
& .\.venv\Scripts\python.exe -B -c $playbook $code industry_participation --as-of 2026-12-25
& .\.venv\Scripts\python.exe -B -c $playbook $code financial_quality_audit --as-of 2026-12-25 --symbol 000651.SZ --symbol 600338.SH --symbol 600519.SH --symbol 600000.SH
& .\.venv\Scripts\python.exe -B -c $playbook $code intraday_coverage --sessions 20 --as-of 2026-11-20 --symbol 601997.SH --symbol 601998.SH --release-tag $release
& .\.venv\Scripts\python.exe -B -c $playbook $code intraday_coverage --sessions 20 --as-of 2026-01-27 --symbol 601398.SH --symbol 600887.SH --release-tag $release
```

检查返回的状态、分项原因、日期和输入摘要。`partial` 可能返回退出码 0。固定温层版本不冻结主库参考表或后续归档。当前均为研究诊断，不用作收益证明、历史首次可得性证明或交易依据。
