---
doc_type: index
status: current
as_of: 2026-12-28
note: 第三轮研究导航，汇总九项观察、精度修正、发布缺口、归档核对与十次代码提交。
---

# QuantsPlaybook 第三轮研究入口与待补数据

返回[路线图](../plans/roadmap.md)，或查阅[第一轮](20261228-1827-playbook-guide.md)和[第二轮](20261228-1943-playbook-round-two.md)。沿用 [QuantsPlaybook 的固定版本](https://github.com/hugo2046/QuantsPlaybook/tree/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39)。本轮在 `research/playbook-20261228` 增加九项研究观察，另有一次精度修正。各项均限单日或单季诊断。未进行回测、参数寻优、策略晋级或交易。

## 先看数据是否齐全

在原工作树的 `backend/` 运行以下 PowerShell。适用于代码仍然位于同级的 `stock_master_playbook` 工作树、数据和虚拟环境仍在原工作树的情况。这个例子只读[指定发布版本](20261228-1939-stock-publication-gaps.md)，采集进行中也能运行。行业 ETF 入口保留原工作树的归档校验模块。

```powershell
$code = (Resolve-Path -LiteralPath '..\..\stock_master_playbook\backend').Path
$playbook = @'
import runpy, sys
from pathlib import Path
root = Path(sys.argv.pop(1)).resolve(strict=True)
entry = sys.argv.pop(1)
if entry in ('industry_rotation', 'industry_participation', 'industry_liquidity'):
    import scripts.research
    scripts.research.__path__ = [str(root / 'scripts' / 'research'), *scripts.research.__path__]
else:
    sys.path.insert(0, str(root))
runpy.run_module('scripts.research.' + entry, run_name='__main__')
'@
$release = '20261226-1755-delisted-daily-backfill'
$stocks = @('--symbol', '000001.SZ', '--symbol', '600000.SH', '--symbol', '600519.SH')
$r = & .\.venv\Scripts\python.exe -B -c $playbook $code stock_publication_gaps --start-date 2026-09-28 --as-of 2026-12-25 @stocks --release-tag $release | ConvertFrom-Json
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

本机核对时 `control_database_opened` 为假。指定版本中，三只股票在这段区间各有 60 个已发布日线日期，原生换手均缺 60 日，股本均缺 33 日。第一个缺股本日期为 2026-11-11，最后一个为 2026-12-25。其余 27 日虽有匹配记录，均晚于相应结算。把查询区间改为 2026-08-11 至 2026-11-10，各有 60 日股本匹配，仍全部迟见。两段统计的核对摘要见[已发布文件核对](20261228-2051-turnover-distribution.md)。

这只能确认指定发布链的覆盖。清单异常、未发布与未采集要分开处理。新版本可用时先换掉 `$release` 再复查，已经发布或已归档但尚未核对的记录不应重复采集。需要查原件时参见[股本核查与补采入口](20261228-1827-playbook-guide.md)。本轮未补采或改动发布链。

## 按问题选择入口

| 想核对什么 | 模块与输入 | 结果边界 | 本地提交 |
| --- | --- | --- | --- |
| [个股波动与同组均值](20261228-1958-stock-peer-volatility.md) | `stock_peer_volatility`，2 至 20 股 | 逐项比较收盘、日内、隔夜的 20 期变化。无法确定方向时留空 | `70c18c4` |
| [五分钟波动带](20261228-2002-intraday-noise.md) | `intraday_noise`，完整 15 日各 48 桶 | 用前 14 日同一桶估计宽度。保留纯计算，归档核查单独进行 | `e2b59bb` |
| [股票同步性与截面偏离](20261228-2005-stock-peer-network.md) | `stock_peer_network`，3 至 20 股，21 日 | 两类中心度独立判断，常数、完全同向、全组无差异分别说明 | `fe583da` |
| [股票组内离散度](20261228-2015-stock-peer-dispersion.md) | `stock_peer_dispersion`，3 至 20 股，61 日 | 60 组逐日观测，报告绝对偏差及二次拟合，不推断跟随行为 | `bdc7a0f` |
| [宽基价格指数趋势](20261228-2020-index-trend.md) | `index_trend`，按窗口读取已结算收盘 | 分列低延迟趋势线、Hull 均线、滞后均线和连续涨跌段 | `ca4afca` |
| [基金重仓权重差](20261228-2023-fund-overweight.md) | `fund_overweight`，一季披露及指定日估值 | 保留纯计算。两边各自使用完整分母，不将未披露当作零持仓 | `11bbee5` |
| [换手变化与分段收益](20261228-2029-stock-peer-turnover.md) | `stock_peer_turnover`，2 至 20 股，最多 22 日 | 原生和代理不拼接，隔夜只配前一日换手变化 | `8383bfb` |
| [行业 ETF 量价关系](20261228-2036-etf-activity.md) | `industry_liquidity`，固定 12 只基金 | 5 日量额波动、11 个收盘的期限差、20 日量价相关，按窗判缺 | `a558f77` |
| [换手加权收盘分布](20261228-2051-turnover-distribution.md) | `stock_turnover_distribution`，1 至 20 股，60 日 | 逐股核对相对收盘的均值、方差、偏度与峰度，不能反推持仓成本 | `77cf6a4` |

另见[展示精度](20261228-2045-ratio-precision.md)（`1d6fa41`）。第三轮相应分数与有理数开方直接按有效数字舍入。展示值相等不保证比较时相等。空间中心度仍涉及多次开方与近似求和。

### 排除的做法

离散度回归每天只记一组观测，不把同一天的因变量复制到成分股上扩大行数。行业 ETF 不采用收盘逼近最高价时会无界放大的比值。指数均线只使用已经出现的收盘。缺失的分钟价格、持仓和换手分母不从日线反推。原项目中的排名、择时、收益结果没有转入默认策略。

## 主库空闲后核对单日

继续使用上面的 PowerShell 变量。以下四条命令相互独立，可以按需选用。若写入进程还在运行，留待空闲时核对。锁冲突不表示缺少行情。每条只核对一次观察或一段归档覆盖，均不发起采集。

```powershell
& .\.venv\Scripts\python.exe -B -c $playbook $code stock_peer_turnover --as-of 2026-12-25 @stocks --release-tag $release
& .\.venv\Scripts\python.exe -B -c $playbook $code stock_turnover_distribution --as-of 2026-11-10 @stocks --release-tag $release
& .\.venv\Scripts\python.exe -B -c $playbook $code intraday_coverage --sessions 15 --as-of 2026-11-20 --symbol 601997.SH --symbol 601998.SH --release-tag $release
& .\.venv\Scripts\python.exe -B -c $playbook $code industry_liquidity --as-of 2026-12-25
```

- 股票组和指数使用发布日线与只读主库内的日历、状态等证据。标签固定发布文件，不能冻结主库的历史版本。查看 `status`、各项缺口及输入摘要。组内比较不会为凑样本临时删股。股本代理仅作研究估计，不把迟见记录回填成当时已知。
- 分钟入口仅对照已有原件与日线。即使账面相符，仍须有可信的分钟行情及无除权断点的证明，才可把分钟记录交给波动带计算。需要核对原件时见[分钟对账与补采说明](20261228-1845-intraday-correlation.md#查已有数据)。
- 行业 ETF 使用原有固定基金篮子和已核实的事件、份额与行情归档，版本与日线发布标签分开。缺少证据时保留原因。
- 基金重仓暂时只留[合成输入示例](../../backend/tests/test_fund_overweight.py)。还需核实披露版本、公布与首次观察时间、组合与份额归属、参考日成分和流通市值。未接入采集、选股或持仓。

以上入口均未验证历史时点可得性、幸存者偏差及真实可交易性。单次诊断和合成样例不能评价收益。
