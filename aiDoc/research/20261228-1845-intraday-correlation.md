---
doc_type: decision
status: current
as_of: 2026-12-28
note: 本机仅查分钟归档覆盖。五分钟相关系数的均值、波动和趋势使用合成数据验证，无因子发布。
---

# 五分钟价量相关性和二十日缺口

返回[路线图](../plans/roadmap.md)和[十日冲击分组](20261228-1816-intraday-impact.md)。参考[高频价量相关性研究](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/高频价量相关性，意想不到的选股因子/CPV因子.ipynb)，取逐日价量关系的三个原始统计量。研究中的精细分钟频率不能与本地五分钟口径直接比较。未做市值中性化、反转剔除、截面标准化或组合，不输出完整 CPV。

## 查已有数据

[归档入口](../../backend/scripts/research/intraday_coverage.py)默认 10 日，显式传 `--sessions 20` 才查 20 日。在持有本批代码和数据的 `backend/` 执行，或使用[并行工作树方法](20261228-1827-playbook-guide.md#并行工作树)。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.research.intraday_coverage --sessions 20 --as-of 2026-11-20 --symbol 601997.SH --symbol 601998.SH --release-tag 20261226-1755-delisted-daily-backfill
.\.venv\Scripts\python.exe -B -m scripts.research.intraday_coverage --sessions 20 --as-of 2026-01-27 --symbol 601398.SH --symbol 600887.SH --release-tag 20261226-1755-delisted-daily-backfill
```

1. 最多 8 只股票、20 个开市日。交易日历不足在 `calendar_shortfall` 给出，禁止延长区间来跳过中间的停牌或缺日。按[原核验规则](20261228-1816-intraday-impact.md#现在可用的检查)校验上海时区 48 个结束标签、价格与总量、原件时点及来源。240 份候选及单份 64,000 字节上限未改。主库只读失败时整项阻断，缺口未知。
2. 按证券查看 `missing_archive`、`daily_gap_dates`、`scale_break_dates`、`reconcile_dates` 和逐日差异。缺原件日还需排除无可用日线、证券停牌及并行任务。原有[单日原件采集入口](../../backend/scripts/ingest/collect_baostock_execution_evidence.py)保留，参数为 `--frequency 5`、`--symbol`、同日的 `--start-date` 和 `--end-date`。它会联网并写入原件，本轮未执行。
3. 默认 10 日与显式 10 日结果和摘要保持一致。20 日摘要绑定相应窗口。即使 `matched`，也只代表本次逐日核对一致。原件不能送入计算，不会用日线拆分生成分时数据。仍需要独立接纳的可信分钟行情。

## 已保留的计算

[独立算法](../../backend/scripts/research/intraday_correlation.py)只接受另行提供的输入，当前仅作合成测试。复用[日锚和分段验证](../../backend/scripts/research/intraday_volume_impact.py)，要求 20 个相邻全日、同一价格区段、960 段齐全，分钟与每日四价、股数、金额严格一致。每段的观察不得早于段末，日锚不得早于各自交易日 15 时 30 分，均须不晚于本次核验时刻。事后观察单列，不证明当时可得。

- 每日用 48 段的收盘价（分）和成交量（股）计算 Pearson 相关系数。用整数中心积和有理数求相关系数平方，按中心积恢复正负号。日内价格或成交股数不变时，该日系数无定义，逐日列入 `degenerate_dates` 和 `zero_variance_fields`，三项汇总留空。
- 完整 20 日给出系数均值、样本标准差（分母 19）和按开市日序号 1 至 20 的含截距最小二乘斜率。20 日系数相同可给零波动和零斜率。开方使用 192 位十进制精度，汇总使用展示前的系数，最终展示最多 48 位有效数字。从展示值重算可能遗漏很小的变化。
- 合成样本覆盖极值、常量、时间错位、成交额差异和不足 20 日等边界。独立验证完整 8 股 × 20 日的归档检查和 241 份候选阻断。保留 `neutralized=false`、`complete_cpv=false` 和 `execution_eligible=false`。
