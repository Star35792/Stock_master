---
doc_type: decision
status: current
as_of: 2026-12-28
note: 价格指数的原点矩、开盘上下幅度及稳健趋势。仅观察历史窗口，未验证收益或交易条件。
---

# 价格指数的变化分布与趋势

返回[路线图](../plans/roadmap.md)。[单日入口](../../backend/scripts/research/index_distribution.py)复用[指数读价](20261228-1756-index-range.md)。按本机已结算的开市日截取最近 60 日，默认沪深 300，可重复指定已核准的宽基价格指数。价格指数不含全收益红利再投。

## 查询

从已整合代码、持有数据的 `backend/` 分别执行。仍用独立分支时，见[并行工作树方法](20261228-1827-playbook-guide.md#并行工作树)。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.research.index_distribution --as-of 2026-12-25 --symbol 000300.SH --main-market
.\.venv\Scripts\python.exe -B -m scripts.research.index_distribution --as-of 2026-12-25 --symbol 000300.SH --release-tag 20261226-1755-delisted-daily-backfill
```

- 主库模式在同一只读事务中取参考资料与日线。温层模式只在主库读参考资料，释放连接后按指定版本和修订层读日线。两种来源互斥，不拼接。首轮高低点回归仍用原 618 日窗口。
- 证券身份、日历、状态、价格与来源编号均须有效。跨沪深的宽基检查两市日历，其余指数按所属市场检查。既有相邻交易日指针与窗口内开市日必须一致，拒绝重复、周末或明确跨缺口的链接。首尾外侧仅检查指针方向及工作日，不取窗口外行情。日历和行情同时缺失且所有相关指针均为空时，无法区分缺日与正常休市，不按工作日猜测补齐。
- `calendar_sha256` 和 `inputs_sha256` 绑定本次日历证据。按分项查看 `blocking_dates`、`calendar_shortfall` 与 `consecutive_shortfall`。不能用更早的价格替换缺口。若当日或较短窗口仍可描述，长窗缺失时保留可用分项。各输入来源在 `accepted_sources` 列示。

## 计算

| 字段 | 定义 |
| --- | --- |
| `raw_moments_20` | [高阶矩研究](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/C-择时类/指数高阶矩择时/py/指数高阶矩择时.ipynb)的 2 至 7 阶原点矩。21 个相邻收盘点位得到 20 个简单变化率 r，分别取 r 的 k 次幂的算术平均。不去均值、不标准化、不年化。奇数阶保留符号。 |
| `range_today` 和 `range_mean_60` | [单向幅度研究](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/C-择时类/基于相对强弱下单向波动差值应用/py/基于相对强弱下单向波动差值应用.ipynb)中，上行幅度为（高 − 开）÷ 开，下行幅度为（开 − 低）÷ 开，差为上行减下行。给出当日和 60 日算术平均，各日先用自己的开盘点位计算。 |
| `siegel_20` | [稳健回归](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/C-择时类/ICU均线/src/icu_ma.py)固定本地 20 日，按日序号 0 至 19。每个点分别与其余 19 点求斜率中位数，再对 20 个中位数取中位数。截距为收盘点位减去日序号乘总斜率后的中位数。末点为截距加 19 倍斜率，使用当日行情，不预测下一日。 |

价格用万分之一点整数运算，斜率、差值和原点矩按有理数计算，展示用 48 位十进制精度。同值序列的变化与斜率为零。合成检查覆盖共同漏日、单所冲突、常数、极端值、旧版回归摘要与主库温层隔离。这里没有参数搜索、阈值、仓位或交易结论。首次可得性未证。
