---
doc_type: decision
status: current
as_of: 2026-12-28
note: 用前十四个完整交易日估计沪深个股五分钟波动带。十五日归档入口只核对缺口，未接入计算。
---

# 沪深股票五分钟波动带

返回[路线图](../plans/roadmap.md)。参考 QuantsPlaybook [同一时刻的绝对变化及双边界](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/SignalMaker/noise_area.py#L86-L135)。采用沪深普通股的整分价格与完整五分钟区间。上游示例涉及 ETF，价格精度和标记时刻与此处不同。原滚动计算含当日，本实现把估计严格截在前一个交易日。

## 先查缺口

在持有数据与代码的 `backend/` 执行，分离工作树参见[并行工作树](20261228-1827-playbook-guide.md#并行工作树)。主库忙时留待空闲后重试。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.research.intraday_coverage --sessions 15 --as-of 2026-11-20 --symbol 601997.SH --symbol 601998.SH --release-tag 20261226-1755-delisted-daily-backfill
```

[只读归档核验](../../backend/scripts/research/intraday_coverage.py)沿用[原件对账与补采入口](20261228-1845-intraday-correlation.md#查已有数据)。原有 10 日默认值及 20 日显式检查不变。15 日最多 8 股，每日 48 个区间。看 `calendar_shortfall`、`missing_archive`、`daily_gap_dates`、`scale_break_dates`、`reconcile_dates` 及逐日差异。读库阻断时覆盖未知。即使全部 `matched` 也没有分钟行情发布证明。未补采，不用日线伪造分钟价格。

## 计算前提

[独立计算](../../backend/scripts/research/intraday_noise.py)的 `diagnose` 只接收调用方已核实的独立交易日历、15 个 `DailyAnchor`、720 个 `MinuteBar` 和上海时区的事后核验时间。沿用[区间与日锚核验](../../backend/scripts/research/intraday_volume_impact.py)，首桶结束在 09:35，午后首桶结束在 13:05。前后交易日须相邻，由调用方举证整段无除权断点、价格分段相同，全日四价、成交股数与金额能逐日对齐。分钟和日线各自来源一致。未提供可信发布分钟层时只用[合成样本](../../backend/tests/test_intraday_noise.py)。

- 每个时刻的宽度取前 14 日同一桶收盘价除以各自当天首桶开盘价，减一，取绝对值后等权平均。保留精确分子和分母。第 15 天的报价、收盘及成交量均不参与宽度估计。
- 较高的今开与昨收乘以一加宽度为上界，较低的乘以一减宽度为下界。逐桶收盘位置在展示舍入前比较，严格越界、相等和双界重合分开。非正下界会令该桶双界及位置留空，记录 `blocked_intervals`。按可用波动带数给出 `ok`、`partial` 或 `blocked`。
- 成交均价使用目标日自开盘到该桶末的累计成交额除以累计股数，午休不重置。带宽失效时独立保留成交均价。展示最多 48 位有效数字。
- 核验时间、输入摘要、历史数据最后观察时间与晚到标记用于排查修订。整天结算后才核对，`history_observed_after_open` 为假也无法证明盘中已可用。未推断交易者、持仓、执行价格、未来分布或收益。
