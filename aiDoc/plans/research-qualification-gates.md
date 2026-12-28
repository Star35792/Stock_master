# 研究资格门槛（living doc）

本文件承载**当前状态**，随门槛实跑结果回写；决策与证据历史见 [独立复核评价](../research/20261228-0940-training-ic-v1-independent-review.md) 与 [优化执行计划](20261228-0940-training-ic-v1-optimization-plan.md)。

## 定位

门槛解决的是"诚实记录了失败的研究产物，不得被当作可加仓策略"这一升级风险。它**不**替代 PIT 验证、可交易性核验、T2 评审或用户对高风险动作的授权；门槛全通过只表示可以进入下一阶段评审，不自动授权实盘。

机读实现：`scripts/research_qualification_gate.py`（默认 fail-closed，退出 1；`--report` 输出 JSON 摘要并返回 0）。契约测试：`backend/tests/test_research_qualification_gate.py`。验证入口 `scripts/ci_check.py` 的 backend 门挂 `--report`，保证门槛脚本本身受 CI 检查，但不把研究未达标转成构建失败。

## 晋级流程

1. 研究产物生成 → 默认带 `research_only: true`，只可用于研究与诊断。
2. 拟进入模拟盘、实盘、加仓或以业绩数字作决策依据前，运行门槛默认模式；必须得到 `ALLOW (8/8)`。
3. 门槛通过后仍须按 [决策与提交评审协议](decision-review-protocol.md) 完成 T2 现状评审；实盘另需显式开关与逐单人工确认（见根 `AGENTS.md` 项目边界）。
4. 门槛未通过时，唯一合法动作是回到 [优化执行计划](20261228-0940-training-ic-v1-optimization-plan.md) 的对应任务，不得调阈值绕过。

## G1~G8 当前状态

口径基准产物：`backend/data/backtests/20261226-1527-stock-replay.json`（`training_ic_v1`）。最近实跑：**REJECT (0/8 通过)**。

| 门槛 | 要求 | 当前值 | 状态 | 对应计划 |
| --- | --- | --- | --- | --- |
| G1 三项验证 | `pit_verified`、`tradability_verified`、`survivorship_bias_resolved` 全 true | 三项全 false | FAIL | A1 |
| G2 研究标签 | `research_only=false` | `true` | FAIL | A1 |
| G3 样本与窗口 | ≥720 交易日、≥12 滚动窗 | 240 交易日 / 4 窗 | FAIL | C5 |
| G4 基准口径 | 全收益基准，股息口径一致 | `price, close to close`（价格指数） | FAIL | C1 |
| G5 执行口径收敛 | status/base 成交比 ≥80%；缺涨跌停参考价 ≤5% | `0/239`（0.0%）；`20,395/27,840`（73.3%） | FAIL | A2 |
| G6 因子评估口径 | IC 视界 5~20 且与持有期对齐（或多视界）；观察数 ≥40；关闭方向翻转；相关性聚类去重 | `ic_horizon=1`（20 日调仓）；`min_ic_observations=10`；`allow_flip_min_training_days=60`；`directed_five_day_return_v1` | FAIL | B1/B2/B3 |
| G7 数据完整性 | 状态覆盖末日；主批次接受率 ≥90%；价格抽验 ≥100 只 | 尾部 4 天未核验；`22,292/55,742`（40.0%）；22 只 110 行 | FAIL | A3/A4/A5 |
| G8 稳健性证据 | 参数敏感性面、滑点分档、现金收益、中性化四项齐备 | 四项均未登记 | FAIL | C2/C4/C5 |

> G7 的"尾部 4 天"是 2026-12-26 回测产物的历史事实；12-27 已把沪深逐日状态补录至 12-25（见 [状态刷新证据](../data/20261227-0616-baostock-daily-status-refresh.md)），但补录不会改写既有产物，须重跑后才能在门槛中变绿。

> 2026-12-28：`training_ic_v2` 已落地（视界对齐持有期、观察数≥40、翻转默认关闭、IC 相关性聚类去重），G6 的口径要求自此**可由 v2 产物满足**；v1 冻结不变。recent 时段同驱动对照显示 v2 拒绝了 v1 的致命第 2 窗，30% 回退替代 119 天现金躺平（base +7.42% vs v1 −13.49%），但 stored 执行口径差距仍大、样本仍 240 天，G1~G5/G7/G8 不变，整体仍 REJECT。见 [v2 实现与实跑证据](../research/20261228-1054-training-ic-v2-implementation-and-replay.md)。门槛基准产物仍为 v1 产物，待 v2 接入 full replay 生成器后重跑门槛。

## 命令

```bash
# 晋级前（默认 fail-closed，未通过退出 1）
python scripts/research_qualification_gate.py
python scripts/research_qualification_gate.py --artifact backend/data/backtests/<新产物>.json

# CI / 状态报告（总是退出 0，输出 JSON）
python scripts/research_qualification_gate.py --report
```

Windows 上不要用裸 `python`（可能是商店别名），按 `backend/AGENTS.md` 用 `backend/.venv/Scripts/python.exe` 或备用解释器。

## 维护规则

- 门槛阈值、检查项或晋级条件变化属 T2（改验收边界/公共评审门），须按协议评审并同步契约测试与本文件。
- 每次门槛实跑结论变化（含某一项由 FAIL 变 PASS）时回写本节「最近实跑」与上表当前值，并附上证据文档链接；不改写历史时间戳文档的事实。
- 不得通过调低阈值、跳过检查项或给产物直接写 `qualification_evidence` 来"刷绿"；证据必须是真实存在的文档/产物。
