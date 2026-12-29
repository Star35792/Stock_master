---
doc_type: decision
status: current
as_of: 2026-12-28
note: 百日换手衰减参考价。原生换手率和已发布股本代理分别计算，保留逐日缺口与观察时间。
---

# 百日换手衰减参考价

返回[路线图](../plans/roadmap.md)。参考[处置效应研究的参考价格](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/处置效应因子/py/资本利得突出量CGO与风险偏好_重置.ipynb)，仅描述一个已结算收盘相对过去成交均价的位置。无法从换手率识别投资者的买卖顺序、持有期限、心理价位或账户盈亏。

## 只读入口

持有本批代码和数据时在 `backend/` 执行[查询](../../backend/scripts/research/stock_reference_price.py)。并行工作树另见[操作方式](20261228-1827-playbook-guide.md#并行工作树)。每次指定 1 至 20 只不同 A 股。

```powershell
$r = .\.venv\Scripts\python.exe -B -m scripts.research.stock_reference_price --as-of 2026-11-10 --symbol 000001.SZ --symbol 600000.SH --symbol 600519.SH --release-tag 20261226-1755-delisted-daily-backfill | ConvertFrom-Json
$r | Select-Object status, reason, start, as_of, calendar_shortfall, valuation_layers
$r.results | Select-Object symbol, status, adjustment_dates, missing_raw_id_dates
$r.results[0].native
$r.results[0].turnover_proxy
```

## 计算

1. 观察日指最后一个纳入计算的交易日，即参考文献中下一次决策前的最后一个收盘。不预设下一交易日，也不把计算结果算作当日收盘前可得。取截至当日的 100 个连续完整交易日。停牌、断档和异常价格不跨越，窗口不满时保留 `calendar_shortfall`。
2. 用[成交一致性检查](20261228-1858-stock-activity.md)后的每日实际成交额除以成交股数，得到人民币元计的成交均价。按[公司行为规则](20261228-1726-stock-path.md)把较早交易日的均价换至末日价格尺度。逐次使用事件前收盘和事件参数，不使用窗口后的事件。无法辨认除权条件时两路均阻断。
3. 从新到旧处理。初始留存比例为 1，每日权重为该日换手率乘当前留存比例，然后把留存比例乘以一减该日换手率。最新日只使用自身换手率。每个权重只受其后交易日衰减。即使最后一日换手率为 100%，仍要求全窗输入完整。
4. `reference_cny` 为各日均价按以上权重加总后除以权重和 `weight_mass`。权重和等于一减最终留存比例 `residual_weight`。权重和为零时结果为空。`close_relative` 为末日收盘除以参考价减一。两种比率均以小数表示，乘积和归一化按精确分数计算，最多显示 24 位有效数字。

## 分开读两路结果

- `native` 只读取可信未复权日线的 `turnover_rate` 百分数除以 100。缺字段、空值、非十进制或越界的数值均不可用。合法范围为 0 至 1。逐日缺项在 `gaps.missing_turnover_pct`。已有[原生换手证据入口](../../backend/scripts/ingest/collect_turnover_evidence.py)会联网写原件，不会直接发布日线，本轮未执行。
- `turnover_proxy` 使用成交股数除以同一版本下东方财富的 `research.valuation_history.free_shares_a`。严格检查[版本清单](20261228-1921-valuation-layers.md)。按证券、日期先确定生效层，重复或异常值不回退。要求同收盘、股数为正整数、成交股数不超过流通股本、流通股本不超过总股本，收盘乘流通股本须与流通市值精确相等。
- 股本记录必须为历史未认证数据。UTC 时间须符合原采集器的序列化格式，不早于当日上海时间 15 时 30 分，不晚于核验时刻。`latest_observed_at` 取通过校验的最晚股本观察时间。`observed_after_close` 比较它与**窗口末日**的 15 时 30 分。即使为假也不能证明逐日当时可得。
- 任一路缺数据就保留日期和原因，不在两路之间拼接。股本清单异常只阻断代理，不能推定缺采。查 `native.status` 与 `turnover_proxy.status`，不可只看顶层退出码。`partial` 也返回 0，全部阻断返回 1。缺少可空原始编号的日期另列。行情摘要包括原生换手的类型和拒绝情况，代理另有股本证据摘要。
- 新版本发布后，另指定相应 `--release-tag` 复核。未发布的单日原件仅通过[独立归档检查](20261228-1745-archived-shares.md)对账，不能补进此计算。[区间采集与发布脚本](../../backend/scripts/ingest/eastmoney/collect_valuation_history.py)不由本入口调用。

在 2026-11-10 收盘的单次核验中，000001.SZ、600000.SH、600519.SH 均从 6 月 15 日开始有 100 个交易日，原生换手率各缺 100 日，三股代理分项均有值。最晚观察时间为 `2026-11-10T18:50:12.347150+00:00`，已晚于当日收盘。所有结果只供事后研究。
