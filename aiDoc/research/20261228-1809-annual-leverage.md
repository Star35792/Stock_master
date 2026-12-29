---
doc_type: decision
status: current
as_of: 2026-12-28
note: 为三年财报诊断补充同版年末资产负债率。仅限已验主源，不替代非流动负债比，不计分。
---

# 负债期限拆分不全时的年末观察

返回[路线图](../plans/roadmap.md)和[三年财务质量](20261228-1731-annual-quality.md)。使用同一[只读入口](../../backend/scripts/research/financial_quality_audit.py)，在持有资料的 `backend/` 运行以下命令。

```powershell
.\.venv\Scripts\python.exe -B -m scripts.research.financial_quality_audit --as-of 2026-12-25 --symbol 000651.SZ --symbol 600338.SH --symbol 600519.SH --symbol 600000.SH
```

`annual_quality_v2` 在 `primary_diagnostics.year_end_debt_to_assets` 逐年列出同版表内可验证的总量关系，[计算方法](../../backend/scripts/research/financial_quality.py)如下。

- `ratio` 为年末总负债除以同年末总资产。小数 0.6 表示 60%。`change_from_prior_year_pp` 为本年比率减上年比率再乘 100，单位为百分点。先对整分金额作精确运算，最后显示八位小数。
- 只列入通过原资产负债表校验的年度。缺前一年或中间年则保留当年比率，变化为空。比如 2023 和 2025 年有值，2024 年缺表，两行均无同比变化。缺损益、现金流或期限拆分不影响总量自身的核对。
- 后两个财年核对负债期限拆分，缺项或冲突留在 `gaps`，长期负债比继续留空。起始年不检查期限拆分。只选截止前已可见的最新版本，忽略截止后修订。若最新可见版本无效或总量勾稽失败，不退回旧版，也不用他表或另一来源填补。金融业及身份和分类不满足条件者沿用原排除规则。
- 只有一张有效资产负债表时，状态可能由 `blocked` 变为 `unconfirmed`，表示新增一个可读的主源观察。独立第二来源仍未确认，`five_point_score` 为空。其他指标与五项判定规则不变，不能作为历史可得性、选股或交易证据。

本次按上述命令复核，三只非金融样本各返回 2023 至 2025 年的三项比率和两项变化，均为 `unconfirmed`。600000.SH 仍按金融业排除。四只样本均未出合计分。
