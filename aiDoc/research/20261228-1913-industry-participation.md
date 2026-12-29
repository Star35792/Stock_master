---
doc_type: decision
status: current
as_of: 2026-12-28
note: 固定十二只行业基金的均线参与度、近期新高与个体凸显度。仅作事后观察。
---

# 行业基金参与度与收益凸显度

返回[路线图](../plans/roadmap.md)。沿用[行业 ETF 相对轮动](20261228-1716-playbook.md)的固定上海市场十二只基金、归档凭据和交易日历，独立计算单个收盘时点的分布。基金是事后选定的存续代理，不能代表全市场、行业成分股或当时可选的全部基金。未核实历史可得性和可交易性。

## 指标口径

- 从[扩散指标](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/C-择时类/扩散指标/py/扩散指标.ipynb)提取超过阈值的成员占比。使用按既有分红再投资和份额变化处理的总回报序列，分母始终为 12。分别统计当日严格超过含当日 20 日、60 日算术均值的只数。另用 21 个收盘比较当日与此前 20 日最高收盘，最高点排除当日。等于阈值的成员列在 `ties` 中，仍计入分母。
- 参考[凸显度定义](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/凸显理论STR因子/凸显度因子.ipynb)。每个交易日用十二只基金的简单总回报算术均值 b 作参照。对每只基金的近 20 个回报 r，计算 |r − b| ÷ (|r| + |b| + 0.1)。回报为小数。逐只基金在其自身的 20 日时间序列内按上述数值从大到小排序。[示例实现](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/凸显理论STR因子/scr/core.py)中按日对证券做横截面排名的写法与此时间维度不一致，未采用。
- 名次 k 从 1 到 20，原始权重为 0.7 的 k 次方。并列时等分其占用名次的总权重，再将全部权重归一到和为 20。加权均值减简单均值，等于权重与回报的总体协方差。所有权重相同则为零。日收益与中间计算使用精确分数，展示采用 36 位有效数字。

## 只读复核

在持有本批代码和原数据库的 `backend/` 执行[命令](../../backend/scripts/research/industry_participation.py)。并行工作树须保留数据归属校验，不能在新工作树初始化库。

```powershell
$report = .\.venv\Scripts\python.exe -B -m scripts.research.industry_participation --as-of 2026-12-25 | ConvertFrom-Json
$report | Select-Object status, reason, diagnostics_sha256
$report.windows
$report.salience_20.members
```

1. 先校验整份冻结凭据，再从截至观察日的窗口取值。`market_sha256`、`evidence_sha256` 标识整体来源，逐窗保存交易日和日变化摘要。后续日期不参与计算。
2. `windows` 按 20、21、60 个收盘独立核对。窗口内任一基金缺失或停牌，整个窗口留空，列出日期和基金。不会缩小分母，也不补零。全部可用为 `ok`，部分可用为 `partial`，两者退出码均为 0。须检查窗口状态及各指标空值。全部不可用或凭据异常返回 `blocked`，退出码为 1。
3. 2026-12-25 的现有冻结样本三个窗口完整。高于 20 日均值 4 只，高于 60 日均值 3 只，超过此前 20 日最高收盘 1 只，各项无相等成员。凸显度有 12 行。诊断摘要为 `e5eae7b81465847c55edc9e401ef22f3ec64f077c0bcf2b14b321807d9eabb8e`。

[合成测试](../../backend/tests/test_industry_participation.py)覆盖并列权重、事件、缺日、停牌、归档时间异常和原轮动入口兼容。此处不输出交易信号或持仓建议。
