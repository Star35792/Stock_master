---
doc_type: decision
status: current
as_of: 2026-12-28
note: 连续三份年报的营业收入变化和同期净资产收益率。仅主源分项，不推断生命周期或修改五分法。
---

# 年度营收趋势与净资产收益率

返回[路线图](../plans/roadmap.md)。参照[营收斜率定义](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/企业生命周期/scr/my_factor.py)与[盈利和增长的联合观察](https://github.com/hugo2046/QuantsPlaybook/blob/3c8f9fbd26d758cf6f27b96ea0144f20b4d93a39/B-因子构建类/企业生命周期/企业生命周期测试.ipynb)，沿用[年报口径](20261228-1731-annual-quality.md)及[年末负债率](20261228-1809-annual-leverage.md)。本地只比较已接纳的合并年报，不使用滚动十二个月数据，不作公司阶段、分组或投资结论。

## 读数和缺口

`annual_quality_v3` 在[原入口](../../backend/scripts/research/financial_quality_audit.py)的 `primary_diagnostics.annual_revenue` 增加分项。在持有本批代码与数据的 `backend/` 执行，或沿用[并行工作树方法](20261228-1827-playbook-guide.md#并行工作树)。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.research.financial_quality_audit --as-of 2026-12-25 --symbol 000651.SZ --symbol 600338.SH --symbol 600519.SH --symbol 600000.SH
```

- 观察日上海时间零点为不含上界。只核对之前三个完整年度各自的合并利润表 `income.operating_income`，包括新读的首年同版字段。金额按分校验。缺失或负数不填零，不用营业总收入或其他报表替代。缺年不跨越，不回退到旧修订。按既有行业、身份、公告日期、修订链与冲突规则阻断。
- `comparisons` 中 `growth` 为当年营业收入除以上一年营业收入减一，`roe` 为同年合并净利润除以期初与期末合并总权益均值。分别检验可用性。收入可单独使用，不补造缺失的净资产收益率。
- `normalized_ols_slope_per_year` 对年份 0、1、2 含截距拟合，用斜率除以三年营收算术平均。若收入依次为 A、B、C，结果为 3 × (C − A) ÷ [2 × (A + B + C)]。另列 `cagr` 为 √(C ÷ A) − 1。三份年报只有两个增长区间。两者都要求首年为正、三年完整。
- 真实中间年零收入只阻断下一次以它为基数的同比。上年正而本年为零时同比为 −100%。查看 `growth_blockers` 和 `trend_blockers` 确认受影响的年度。上述比率均为小数，最终四舍五入至八位小数。原有 `roe_change_pp` 仍用百分点。
- [计算](../../backend/scripts/research/financial_quality.py)保留原五分要求，首年营收缺失只影响相关诊断，来源证据实质冲突仍阻断。仅相邻同比可计算时，原本无其他分项的 `blocked` 会变为 `unconfirmed`。只看到缺口说明时仍为 `blocked`。独立第二来源待接纳，公开合计分保持空值。

2026-12-25 单次核对中，000651.SZ、600338.SH、600519.SH 的 2023 至 2025 年营业收入均能支持两段同比、归一化斜率和复合增速，列出 2024、2025 年净资产收益率。600000.SH 按金融行业规则排除。修订入账时钟仍为首次可得时间的代理，不能用于当时已知的历史结论。
