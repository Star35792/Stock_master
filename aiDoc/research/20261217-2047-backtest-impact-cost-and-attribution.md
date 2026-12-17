---
doc_type: decision
status: current
as_of: 2026-12-17
note: >-
  P4 冲击成本模型与 P5 Brinson 行业归因的只读实现口径、验收与边界。
  仅诊断已完成成功回测的固定成交路径，不改变回测引擎、费用合同或策略参数。
---
# 回测冲击成本与行业归因诊断

对应[量化维度补全计划](../plans/20261217-1454-quant-dimension-expansion-plan.md) P4、P5。
从 `backend/` 运行，标准输出 JSON。只读已保存的成功回测（`strategy.backtest_run` 及其成交、净值、持仓），
按回测记录的费用合同与可信未复权行情重算成本与归因，不写入任何表。

```powershell
uv run python -m scripts.research.analyze_backtest --run-id 12 --participation-cap 0.01 --summary
```

- `--release-tag` 可选指定温层版本，默认按配置或最新成功版本。
- `--summary` 隐藏逐笔参与率明细，只保留逐日归因条数。

## 读取契约（fail-closed）

只接受满足下列条件的回测，否则报错拒绝分析：`status='success'`；执行用 `adjust_type=none`、
公司行为策略为 `reject`；数据快照 `verification_status='verified'`、`snapshot_version='trusted_market_slice_v1'`、
`sha256` 与 `post_run_sha256` 一致；费用合同为 `a_share_cost_v1` 或 `a_share_cost_v2`。
`audit` 用记录的费用假设逐笔重算成交价与费用并比对，持仓、现金、净值逐日对账，任一篡改或错配即阻断。
因此本诊断只覆盖「已核验的固定成交路径」，结论是研究观察，`pit_verified=false`、`fixed_fills=true`。

## P4 冲击成本模型（`a_share_impact_v1`）

- 冲击率 `impact_rate(p) = 0.01 × √p`，`p = 当日该标的总成交额 / 全市场该标的当日成交额`（参与率）。
  系数 0.01 是固定灵敏度（1% 参与率对应 10 bp），非经验拟合，报告显式披露。
- 逐笔输出 `gross`、`market_amount`、`participation`、`exceeds_cap`、`impact`；`cap` 为参与率上限。
- 容量 `linear_capacity = initial_cash × cap / 峰值参与率`，并标出瓶颈日/标的。
- 在 `a_share_cost_v1` 与 `a_share_cost_v2` 两套基础费用上分别叠加冲击，输出 `fixed_path_final`（无冲击）
  与 `stressed_final`（扣冲击）、`stressed_return`、`minimum_stressed_cash` 与 `funding_shortfall`；
  `a_share_cost_v2` 按日期与证券类型区分印花税等，`v1` 保持原契约。参与率为 0 时退化为 v1/v2 量级。
- 边界：日线近似，不含分钟/tick 精确滑点与容量衰减；仅用于研究复算，不替换回测默认成本。

## P5 Brinson 行业归因（`bhb_paired_equal_weight_v1`）

- 行业归属与权重固定在前一收盘；等权行业基准按配对股票计行业收益。
  逐日分解 `benchmark / allocation / selection / interaction`，附 `timing`（收盘参考价与成交参考价之差）、
  `slippage`、`explicit_fees`、`rounding`，逐日合计与当日净值变动对账，`reconciliation_gap` 披露余项。
- `prior_exposure` 按 `factor_specs` 读取 `factor.factor_value`，输出持仓覆盖权重与因子 run_id，
  不回归风格收益，只报告暴露。
- 归因 `industry_status` 区分 `ok` / `insufficient_evidence` / `initial_cash`；现金零收益。

## 验收

`backend/tests/test_backtest_diagnostics.py` 覆盖：成本与行业归因经清仓全程对账（gap < 1e-20）、
买卖双边冲击聚合、缺失成交额不插值、篡改成交/净值/现金/费率或快照不一致时阻断。
2026-12-17 后端门禁 `scripts/ci_check.py --scope backend` 通过 2,435 项、按预期跳过 3 项。

## 尚缺的严格口径

行业标签来自申万二级映射；流通市值与流通股本仅按同日同收盘匹配，严格申万一级、自由流通权重仍缺证。
归因未对历史时点可得性、幸存者偏差或样本外做认证，不构成准入或交易授权。
