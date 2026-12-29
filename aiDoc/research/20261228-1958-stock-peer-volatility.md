---
doc_type: decision
status: current
as_of: 2026-12-28
note: 只在指定股票组内比较 20 日样本波动。缺成员时阻断对应时段，保留其他时段与来源缺口。
---

# 同伴组内的波动率与分段收益

返回[路线图](../plans/roadmap.md)。取自 QuantsPlaybook 的[波动率翻转定义](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/个股动量效应的识别及球队硬币因子/FactorZoo/SportBetting.py#L186-L210)与[截面符号](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/个股动量效应的识别及球队硬币因子/FactorZoo/SportBetting.py#L8-L38)。[本地实现](../../backend/scripts/research/stock_peer_volatility.py)只描述一个已结算日和固定股票组。待检验问题是波动率差异能否解释同样平均涨跌下的不同表现。未采用上游的换手混合、分组持有或调参。

在持有数据与代码的 `backend/` 执行，分离工作树参见[并行工作树](20261228-1827-playbook-guide.md#并行工作树)。主库忙时留待空闲后重试。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.research.stock_peer_volatility --as-of 2026-12-25 --symbol 000001.SZ --symbol 600000.SH --symbol 600519.SH --release-tag 20261226-1755-delisted-daily-backfill
```

## 怎么核对

- 输入 2 至 20 只不同的 A 股，按代码排序。[公共窗口](../../backend/scripts/research/stock_peer_window.py)复用[分段取价](20261228-1841-stock-session-returns.md#复核)，校验全日交易日历和上市区间。只消费已发布的不复权日线，跨日用公司行为逐日换算前收。版本标签只固定温层，主库日历、状态和事件在一次只读事务内取样。保存层次、日历和输入摘要，缺原件编号列在 `missing_raw_id_dates`，不能据此认证历史首次可见性。
- 最近 20 个交易日分开算收盘到收盘、开盘到收盘、前收到开盘三组简单变化。跨日要第 21 个收盘作起点。各股算术均值 `mean_return` 和样本标准差 `sample_std` 使用相同的 20 期，标准差分母为 19。组内标准差等权平均，包含本股。
- 标准差高于组均值，`signed_mean` 取原均值。低于时取反，相等时为零。原均值同时保留。比较时用有理数计算方差，按候选标准差归一化后精确比较可开方的比率，其他比率以相邻有理数夹住。极接近且区间无法区分时留空并标注 `indeterminate_comparison`。展示用 24 位有效数字，显示相同不能证明精确相等。
- `inputs` 按证券列出原始断点，`panels` 按时段列出受影响的目标日。日历不足单列缺少的个数。逐根检查分价、整数股及成交额与价格区间能否同时成立。缺失、停牌、异常量额、相互冲突的修订不会跳过或回退。单一成员缺一项时该时段整组不可用。除权无法解释仅阻断跨日分量。同日日内变化仍可单独核实。
- `ok` 表示三组都完整，`partial` 表示部分可算，`blocked` 表示无可用结果或读取失败。股票由调用者选定，组均值对样本组成敏感，不能解释为市场均值。未证实历史成分可得性、可交易性、预测能力或费用后收益。无选股、持仓、成交与默认策略变更。

[合成验证](../../backend/tests/test_stock_peer_volatility.py)覆盖等比波动、精确并列、极近比较、日历短缺、除权、可疑修订和未来报价隔离。
