---
doc_type: decision
status: current
as_of: 2026-12-28
note: 固定样本六十日离散度与描述回归。每个交易日提供一组观测，不检验或宣称羊群效应。
---

# 固定样本的截面绝对离散度

返回[路线图](../plans/roadmap.md)。采用 QuantsPlaybook [CCK 研究中的回归式](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/C-择时类/基于CCK模型的股票市场羊群效应研究/py/羊群效应.ipynb)，考察组内涨跌幅偏离平均值的程度是否随共同涨跌幅度弯曲变化。[本地实现](../../backend/scripts/research/stock_peer_dispersion.py)改用固定小样本的等权平均代替市场指数。仅报告描述统计，无法据此识别羊群行为。

在持有数据与代码的 `backend/` 执行，分离工作树参见[并行工作树](20261228-1827-playbook-guide.md#并行工作树)。主库忙时留待空闲后重试。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.research.stock_peer_dispersion --as-of 2026-12-25 --symbol 000001.SZ --symbol 600000.SH --symbol 600519.SH --release-tag 20261226-1755-delisted-daily-backfill
```

## 读数

1. 按[固定股票组与日线要求](20261228-1958-stock-peer-volatility.md#怎么核对)核对 3 至 20 只股票，61 个全日收盘组成 60 组相邻交易日的简单价格变化。任何一股任一日变化无法计算都阻断本次窗口，`missing_dates` 给出对应的目标日。不会剔除刚好等于均值的成员。
2. 每天算等权平均 m，再取所有成员与 m 的绝对偏差的平均，记为 CSAD。结果给出当日组均值、当日离散度及 60 日平均离散度。全部使用比值单位，0.01 表示百分之一。
3. 60 个交易日分别提供一个因变量和两个解释量，拟合 CSAD = 截距 + 一次项 × |m| + 二次项 × m² + 残差。未照搬示例中将某一天的因变量复制给多只股票、再按天拟合的步骤。没有对缺值填零或改按非零成员数计算。
4. `predictor_gap` 等于 1 减去两列解释量之间的相关系数平方。越接近零，系数越容易受微小扰动影响。`r_squared` 只反映本窗口内的拟合程度。组平均涨跌的绝对值不足三种，或离散度恒定，状态为 `partial`，保留原始统计，系数及拟合优度留空。
5. 输入变化转为有理数，按统一整数尺度求带截距的中心积方程，解出后还原单位。系数展示至多 24 位有效数字。收盘窗口包含观察日，不输出未来推断、显著性或交易触发条件。小样本、行业集中和固定成分引入的选择偏差仍在，历史可见性及交易资格未证。

[合成测试](../../backend/tests/test_stock_peer_dispersion.py)覆盖已知的二次关系、正交噪声、近共线、正负舍入边界、短窗口、缺成员及只读约束。
