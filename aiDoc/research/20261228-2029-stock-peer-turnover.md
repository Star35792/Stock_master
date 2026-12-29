---
doc_type: decision
status: current
as_of: 2026-12-28
note: 分开核算原生换手和流通 A 股代理。隔夜只配前一日变化，缺失与未发布分别列出。
---

# 换手变化与分段收益的同伴比较

返回[路线图](../plans/roadmap.md)。在[波动率比较](20261228-1958-stock-peer-volatility.md)之外，独立核对 QuantsPlaybook 的[逐日换手翻转定义](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/个股动量效应的识别及球队硬币因子/FactorZoo/SportBetting.py#L212-L248)。比较同一天的个股换手变化与固定样本均值，观察较高和较低活跃度分别对应哪些已经发生的价格变化。不与波动率指标合成，不将事后资料作为历史交易依据。

在持有数据与代码的 `backend/` 执行，分离工作树参见[并行工作树](20261228-1827-playbook-guide.md#并行工作树)。主库忙时留待空闲后重试。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.research.stock_peer_turnover --as-of 2026-12-25 --symbol 000001.SZ --symbol 600000.SH --symbol 600519.SH --release-tag 20261226-1755-delisted-daily-backfill
```

## 读数和缺口

- [只读计算](../../backend/scripts/research/stock_peer_turnover.py)取 2 至 20 只固定 A 股，复用[固定股票组与日线要求](20261228-1958-stock-peer-volatility.md#怎么核对)。最近 20 个目标日各算一次简单变化。收盘到收盘、开盘到收盘两项取当日换手率减前日换手率，需 21 日。隔夜用前一日减前两日，需 22 日。末次变化的日期可在 `last_turnover_date` 核对。时序滞后只针对变动日期，不能保证代理分母在当时已观测。
- 每日组内等权平均包含本股。换手变化高于均值记 +1，低于记 −1，相等记 0。先将每日符号乘当天对应变化，再对 20 日求算术平均，显示原均值、带符号均值及三类天数。中间结果按分数直接比较，日线输入须满足整分整股和成交可行性。未知除权会中断跨越该日的价格比较。
- `native` 使用温层日线百分数除以 100。 `turnover_proxy` 使用当日成交股数除以同日流通 A 股股数。复用[股本校验](../../backend/scripts/research/stock_reference_price.py)，核同一发布链、人民币不复权收盘、流通股数、总股数、流通市值及观察时间。两路互不补位。代理是估计，分母变化本身也能推动代理值变化。
- `inputs` 分股列价格、原生和代理缺口，`proxy_late_dates` 标出晚于各日结算的观察。股本清单失败时 `valuation_issue` 说明原因，`proxy_gaps` 留空，不能推断具体缺采日。各分量的 `missing_return_dates` 和 `unusable_change_targets` 均按受影响的目标日列出。任一成员在该项不全时整组该项留空。所有项可用、部分可用和无可用项分别为 `ok`、`partial` 和 `blocked`。
- [合成测试](../../backend/tests/test_stock_peer_turnover.py)覆盖错期、并列、退化、疑似除权、无效清单、错价、改版、读源隔离和部分可用。没有历史成分、当时可得性或交易资格证明。

## 采集并行时

只查[固定发布版本](20261228-1939-stock-publication-gaps.md)，无需打开主库。使用 `stock_publication_gaps --start-date 2026-11-26` 替换上文模块名并保留其余参数。第二段改起止日期。下表为同一版本的本机只读核对，每行的数量都是单股数量。只统计已发布日期，未确认完整交易日历或公司行为，未从这些记录直接生成研究指标。

| 已发布日期范围 | 每股合格日线 | 原生换手缺失 | 对齐股本 | 晚于当日结算 | 三股核查摘要前 12 位，依命令顺序 |
| --- | ---: | ---: | ---: | ---: | --- |
| 2026-11-26 至 12-25 | 22 | 22 | 0 | 无匹配 | 06f82b8b6f1d、7ea10de2b40e、0e32dc79c262 |
| 2026-10-12 至 11-10 | 22 | 22 | 22 | 22 | 7e0aa0b39097、fde6da657bcf、20e17ca65974 |

两段都没有缺原件编号的行或被排除的日线。第一段的股本在该版本中全部缺失，不能由此断定原件缺失。已有[归档核查与补采说明](20261228-1827-playbook-guide.md)仍有效，本轮未执行采集或发布。
