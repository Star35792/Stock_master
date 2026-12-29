---
doc_type: decision
status: current
as_of: 2026-12-28
note: 五分钟样本只核对既有归档。冲击分组只验算合成样本，待可信分钟数据发布后再接入。
---

# 五分钟归档缺口与高冲击成交均价

返回[路线图](../plans/roadmap.md)和[来源约束](../data/20261227-2359-source-ingestion-events-and-status.md#17-历史交易状态及分钟行情样本)。借鉴 [QuantsPlaybook 的日内价量分组](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/聪明钱因子模型的2.0版本/notebook/聪明钱因子模型的%202.0%20版本.ipynb)。本地仅衡量开收价变动相对成交量的大小，无法识别机构或交易者的身份。

## 现在可用的检查

在持有资料的 `backend/` 执行[只读核对](../../backend/scripts/research/intraday_coverage.py)。每次最多 8 只沪深股票，以上海时间已结算的交易日为终点，向前取含当日的 10 个开市日。日历不够在 `calendar_shortfall` 单列。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.research.intraday_coverage --as-of 2026-11-20 --symbol 601997.SH --symbol 601998.SH --release-tag 20261226-1755-delisted-daily-backfill
.\.venv\Scripts\python.exe -B -m scripts.research.intraday_coverage --as-of 2026-01-27 --symbol 601398.SH --symbol 600887.SH --release-tag 20261226-1755-delisted-daily-backfill
```

1. [采集侧核对器](../../backend/scripts/ingest/baostock_minute_inventory.py)只查本地 `stock_execution_evidence` 的五分钟样本。先从请求与回包两侧查找候选，再校验唯一批次与快照、请求参数、时钟、原文摘要、时段和单位。每只股票每天严格 48 个结束标签，上午 09:35 至 11:30，下午 13:05 至 15:00。周末、已知半日或相邻开市日指针冲突时拒绝。最多 240 条候选收据，单份规范报文上限 64,000 字节。跨午休不补段，失败、孤立收据或多版不择优。
2. [成交可行性检查](../../backend/scripts/ingest/price_volume_bounds.py)按整股、整分给开收两笔及尚未覆盖的极值各预留至少一股，余量与余款须能在区间内配平。只有一个成交价时，成交额必须等于该价格乘以股数。采集侧只向本次对账传递回执和日汇总。释放主库连接后与[固定温层日线](20261228-1806-stock-candles.md)核对开、高、低、收、股数、成交金额，逐项要求相等。日线中途换源标为 `mixed_daily_sources`，即使逐日吻合也需对账。报告不输出原始报文或分钟序列，不能认定条件单实际触发或成交。
3. `missing_archive` 列未找到单日请求与回包的日期。先排除 `daily_gap_dates` 中的日线缺口和停牌，核查 `scale_break_dates` 中的公司行为。已有记录失败、重复或金额与价格不符时看 `reconcile_dates` 及逐日 `reason`、`mismatches`，不视为未采。库忙或清单异常时整个检查阻断，不报缺采。
4. 后续原件入口为[现有采集器](../../backend/scripts/ingest/collect_baostock_execution_evidence.py)，参数为 `--frequency 5`、`--symbol`、相同的 `--start-date` 与 `--end-date`。此入口会联网和写原始批次，本次未执行。补齐后重跑上面对应的只读命令。即使全部 `matched`，也仅证明这次比对一致，`minute_data_published=false` 保持不变。

## 本地单次检查

当前共发现 14 个成功的五分钟批次，单股最多 5 个，尚无连续十日样本。上述两次观察共查 40 个证券日，35 个无分钟原件，5 个有原件且均有金额差异。601998.SH 的 11 月 20 日另有最低价差异，600887.SH 的 1 月 27 日另有最高价差异。与[既有两份核查](../data/20261228-1439-fixed-sell-evidence.md)和[时点证据](../data/20261125-1006-stock-decision-time-evidence.md)分开留存，未回写市场记录。

## 缺数据时保留的计算

[纯函数](../../backend/scripts/research/intraday_volume_impact.py)当前仅接合成测试。它没有从上述原件或外部接口读取数据的入口。正式接入仍需可信分钟行情、独立交易日历、各日可信日线及连续无除权的价格区段，且须核实成交量以股、成交额以元计。仅提供字段或自报可信状态不能证明来源已获接纳。

- 10 日 × 48 段。相邻日须与前一交易日字段一致，分钟和日线各自使用一致来源，两组来源可以不同。逐日四价、股数与成交额严格对账，拒绝无成交、缺段、乱序和跨价格区段。日锚依据[日线契约](../data/daily-bar-contract.md)要求所选原始记录在各日 15:30 或之后入账。分钟观察不能早于段末，两者都不得晚于核验时刻。
- 按（收盘 ÷ 开盘 − 1）的平方除以成交股数从高到低排序。取累计成交量的前 20%。同分为一组，达到边界时对全组股数及金额按同一比例分摊。保留权重的精确分子、分母。全体同分时只给全体均价，不给分组比值。
- 均价为实额除以股数。高冲击组均价除以全体均价得到比值。分摊意味着组内按比例估算，没有逐笔或可成交含义。若观察时间晚于末日结算会另行标明。历史可得性未证，禁止用于选股、账户或交易。
