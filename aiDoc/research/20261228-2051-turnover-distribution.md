---
doc_type: decision
status: current
as_of: 2026-12-28
note: 按后续换手折减 60 日收盘价权重，两种换手各自列缺口，仅供事后观察。
---

# 最近 60 个收盘价相对末日的分布

返回[路线图](../plans/roadmap.md)。参照 QuantsPlaybook 的[窗口配置](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/筹码因子/scr/factor_expr.py#L71-L81)、[换手权重](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/筹码因子/scr/distribution_of_chips.py#L30-L44)和[四项统计](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/筹码因子/scr/turnover_coefficient_ops.py#L19-L51)。用这组读数检查过去价格相对末日的高低、离散和不对称程度。第二轮的[百日参考价](20261228-1926-stock-reference-price.md)另用成交额除以成交量。两种计算都不能确认真实持仓成本、实际换手人群或获利盘。

## 单日核对

在同时持有代码和已发布数据的 `backend/` 执行。代码在另一工作树时参见[并行工作树](20261228-1827-playbook-guide.md#并行工作树)。主库被占用时，只执行下节的发布核对。

```powershell
$r = .\.venv\Scripts\python.exe -B -m scripts.research.stock_turnover_distribution --as-of 2026-12-25 --symbol 000001.SZ --release-tag 20261226-1755-delisted-daily-backfill | ConvertFrom-Json
$r | Select-Object status, reason, start, calendar_shortfall, valuation_issue
$r.inputs
$r.panels.'000001.SZ'
```

- [只读入口](../../backend/scripts/research/stock_turnover_distribution.py)接受 1 至 20 只不同的 A 股，逐股独立计算。取交易日历上最近 60 个整日，首日只提供起点收盘，其后需 59 个完整的跨日变化。用[分段价格](20261228-1841-stock-session-returns.md)中的公司行为调整关系，把每个收盘换算到末日价格尺度。令 `s_i = 1 − 可比收盘_i / 末日收盘`，历史价格较低时为正，末日为零。停牌、成交不自洽、价格断档或中间除权无法解释时保留缺口，不跨日拼接。
- 按[同日匹配规则](20261228-2029-stock-peer-turnover.md#读数和缺口)分开使用日线原生换手百分数除以 100 和成交股数除以流通 A 股股数的代理值。各自要求 60 个完整的 0 至 1 之间的值，包括两端。即使末日已全换手，也不跳过先前缺口。若清单无法核验，股本项说明清单问题，不编造逐日缺失。
- 设换手比例为 `t_i`，日权重为 `t_i × ∏(1 − t_j)`，乘积只用晚于 i 的日子。权重和记为 `weight_mass`，窗口外残留量为 `residual_weight`，两者按未舍入值相加为 1。窗口内按权重和归一化，另列非零权重天数。留存仅是一种假设，同一份额可能反复交易。
- `arc` 为加权均值。记围绕该均值的第 k 阶加权中心矩为 Mₖ，取固定倍数 c = 60/59。依次输出 `vrc = c × M₂`、`src = c × M₃ / vrc^(3/2)` 和 `krc = c × M₄ / vrc²`。沿用上游的固定倍数，不宣称不等权下无偏，峰度不减 3。先用分数计算，偏度按三阶矩符号与平方比的平方根确定，最后取 [24 位有效数字](20261228-2045-ratio-precision.md)。
- 零总权重记 `zero_weight_mass`，四项均空。零离散记 `zero_dispersion`，只保留均值和零方差。可用、部分可用和不可用分别标 `ok`、`partial`、`blocked`。逐股证据见 `inputs`，包括各类缺口、原件编号缺失、迟见日期、价格与股本摘要。研究输出未证明历史可得性、可交易性或无幸存偏差，不生成买卖、持仓或业绩判断。

## 两段已发布文件核对

使用[发布缺口入口](20261228-1939-stock-publication-gaps.md)，版本为 `20261226-1755-delisted-daily-backfill`，9 层日线、4 层股本。按 `000001.SZ`、`600000.SH`、`600519.SH` 顺序，数量均为每股。下表统计的是已发布记录。仅使用内存查询与指定发布文件，没有读取主库日历、推断原件是否存在或以这些行直接计算四项统计。

| 查询区间 | 日线 | 缺原生换手 | 同日股本匹配 | 晚于当日结算 | 三股输入摘要前 12 位 |
| --- | ---: | ---: | ---: | ---: | --- |
| 2026-09-28 至 12-25 | 60 | 60 | 27 | 27 | fa8599defe25、08c6e5732d2d、0e27a36e7cb9 |
| 2026-08-11 至 11-10 | 60 | 60 | 60 | 60 | f82e99aacb63、27e4c10d4114、bb5b629338ca |

两段都没有被排除的日线或缺失的日线原件编号。第一段中 9 月 28 日至 11 月 10 日的股本均迟见，11 月 11 日至 12 月 25 日的 33 个已发布日期未匹配股本。新版本发布后再按原范围核对。补采前可先查[现有归档](20261228-1827-playbook-guide.md)，本次未取用外部数据。

[合成验证](../../backend/tests/test_stock_turnover_distribution.py)覆盖权重先后、偏度两种方向、峰度口径、现金分红、两路冲突、改版、截止日和日历异常。
