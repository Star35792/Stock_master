---
doc_type: evidence
status: current
as_of: 2026-12-28
note: >-
  training_ic_v2 选参口径落地（独立复核 B1/B2/B3）与门槛拒绝 30% 回退（B4）的实现、
  契约测试与 recent 时段三组同驱动实跑对照。v1 逐字节冻结；产物仍 research_only，
  不构成晋级依据。
---

# training_ic_v2 实现与 recent 时段实跑对照

## 1. 背景与范围

依据 [独立复核评价](20261228-0940-training-ic-v1-independent-review.md) 与 [优化执行计划](../plans/20261228-0940-training-ic-v1-optimization-plan.md)，本轮落地第二优先中的 B1/B2/B3 与 B4 的回退路径，并在同一驱动、同一 recent 时段（2025-12-30～2026-12-25，240 交易日，训练 120/测试 60，Top20、20 日调仓）实跑三组对照。**不做**：A1~A5 数据验证修复、B5 因子失效状态机、C1~C5 组合与成本、现金收益计提。

## 2. 代码变更

| 文件 | 变更 |
| --- | --- |
| `backend/app/services/training_factor_selector.py` | 新增 `training_ic_v2`：`ic_horizon` 可配（1~120，默认 20）、`min_ic_observations` 默认 40、`allow_flip_min_training_days=None` 默认关闭翻转（显式开启时 `flip_requires_two_segments=True` 要求前后两段独立样本均显著）、`max_ic_correlation` 默认 0.7 的方向对齐日 IC 相关性聚类去重（共同日期数 ≥ max(10, min_obs/2) 才作去重证据）。v1 快照键集与 config_hash 逐字节不变；v1 拒绝一切 v2 旋钮。 |
| `backend/scripts/research/dynamic_stock_universe.py` | `daily_ics(..., horizon=1)` 前向目标改 `seq+horizon`；`select_window(..., policy=None)` 传策略与日期对齐 IC，默认 v1 行为不变。 |
| `backend/scripts/research/compare_stock_risk_filters.py` | 新增 `--selection-policy/--ic-horizon/--min-ic-observations/--gate-fallback {exit,fixed,reduced30}`；v2 缺省视界对齐 `rebalance_interval`；门槛拒绝时 `fixed/reduced30` 改骑固定 BALANCED 对照（满仓或 30%），`balanced` 对照路径始终不变以便归因；产物记录 `selection_policy_snapshot` 与 `gate_fallback`。默认参数与历史行为一致。 |
| `backend/app/services/strategy_research.py` | 训练窗开放日数下限按 `ic_horizon+1` 检查。 |
| `backend/app/schemas/strategy.py`、`backend/app/api/routes/strategy_research.py` | `selection_policy` 枚举扩至 `training_ic_v2`；API 侧 v2 视界按 `rebalance_interval` 对齐（非 every_n 规则取 1）；诊断策略兼容 v2。 |
| `backend/scripts/research/run_warm_rolling_selection.py` | 同步 v2 选项与 `--ic-horizon/--min-ic-observations`；v1 使用新旋钮直接报错。 |
| 测试 | 新增 `tests/test_training_factor_selector_v2.py`（13 项）；`test_compare_stock_risk_filters.py` 增 30% 回退契约；`test_dynamic_stock_universe.py` 增 horizon 与 v2 窗口裁剪契约。v1 既有测试零改动通过。 |

冻结保证：`test_v1_snapshot_and_config_hash_stay_frozen` 用历史快照 payload 独立重算 SHA-256 前 8 位并与 `config_hash` 比对，v1 产物身份不会因本轮扩展而分叉。

## 3. 实跑对照（同驱动 compare_stock_risk_filters，recent 时段）

产物（`backend/data/backtests/`，温层 release `20261226-1755-delisted-daily-backfill`，控制面 digest 跑前跑后一致）：

- `20261228-1056-v1-exit-recent.json`（基线复现）
- `20261228-1056-v2-exit-recent.json`
- `20261228-1056-v2-reduced30-recent.json`

### 3.1 逐窗门槛判定

| 测试窗 | v1-exit | v2-exit | v2-reduced30 |
| --- | --- | --- | --- |
| 12-30～04-02 | pass（8 因子） | pass（4 因子：volume_stability_20+、volatility_5−、reversal_5+、max_drawdown_20+） | pass（同 v2） |
| 04-03～07-02 | **pass（7 因子）** | **exit**（20 日 IC 下 abnormal_volume_pressure ICIR −0.263 不达标等，仅 2 存活；downside_volatility_20 触发相关性去重） | fallback_reduced30 |
| 07-03～09-24 | exit（2 存活） | exit（2 存活） | fallback_reduced30 |
| 09-28～12-25 | exit（2 存活） | exit（1 存活；abnormal_volume_pressure `direction_flip_disabled`，v1 在此翻转入选） | fallback_reduced30 |

关键机制证据：**第 2 窗正是复核指出的致命窗**（基准 +8.37% 而 v1 策略亏钱）。视界对齐到 20 日后，该窗训练证据不再支持 v1 选中的因子组合，门槛 fail-closed 拒绝；方向翻转关闭与相关性去重也在第 2/4 窗实际触发。

### 3.2 业绩（plain 路径，初始 100 万）

| 口径 | v1-exit | v2-exit | v2-reduced30 |
| --- | --- | --- | --- |
| base 总收益 | **−13.49%** | **+4.30%** | **+7.42%** |
| base 最大回撤 | −22.41% | −9.91% | −9.91% |
| base 夏普 | −0.98 | +0.51 | +0.79 |
| base 成交笔数 | 239 | 120 | 394 |
| base 平均暴露 | 46.8% | 23.2% | 43.8% |
| 双边换手 | 11.31× | 5.58× | 9.08× |
| stored（精确日状态+价带） | 0 笔，0% | 0 笔，0% | **80 笔，+1.10%**（dd −0.99%） |
| stress（10bp 滑点+20% 红利税） | −12.96% | +3.80% | +6.31% |

v1-exit 的 base 数字（−13.49%/−22.41%/−0.98、239 笔、stored 0 笔）与复核报告及原产物 `20261226-1527-stock-replay.json` 完全一致，基线复现成立。同期基准（原产物，沪深300 **价格**指数）−16.09%。

v2-reduced30 分窗（adjacent）：+5.13%、−2.48%、+2.63%、+2.09%——后三窗以 30% 仓位骑固定对照，替代了 v1 的 119 个交易日现金躺平；第 2 窗固定对照在防御风格下仍亏（−2.48%），但显著小于 v1 同窗 −9.34%（adjacent）。

## 4. 诚实声明（不得省略）

1. **样本与过拟合风险**：仍是同一段 240 交易日、4 窗。v2 默认值（视界 20、观察数 40、翻转关闭、rho 0.7）是依据独立复核**撰写**的，未对测试窗收益做网格搜索；但改革动机来自同一段样本的失败观察，不构成独立样本验证。C5（3~5 年多段滚动 + ±50% 敏感性面）仍是晋级前置条件。
2. **执行约束缺口未修**：stored 口径 394→80 笔、+7.42%→+1.10%，差距依旧巨大（A2 未落地，73.3% 缺参考价问题仍在）。base/adjacent 数字只能作研究参考。
3. **资格标记未变**：三份产物均 `research_only=true`、`pit_verified/tradability_verified/survivorship_bias_resolved=false`、`unmodeled_equity_conversion=true`。门槛 G1/G2/G3/G4/G5/G7/G8 仍 FAIL；G6 的口径要求自此可由 v2 产物满足，但门槛基准产物仍是 v1，整体仍 **REJECT**。
4. **基准口径**：对照基准仍是价格指数（股息口径不一致，C1 未做），相对收益对策略偏乐观。
5. **回退不是 alpha**：reduced30 的超额来自「躲过致命窗 + 不再空仓」，固定对照本身无选股 alpha；现金收益未计提（C4）。
6. 本轮未改回测引擎撮合、费用、约束与温层数据；三组对照共享同一市场输入与 digest 校验。

## 5. 提交前项目现状评审（T2）

- **变更目标与分级**：改因子评估口径（视界/观察数/翻转/去重）与门槛拒绝时的持仓管理，命中「因子与策略口径」「回测假设」「组合、持仓管理」，判 **T2**。
- **触发原因**：`TrainingSelectionPolicy` 语义扩展、研究驱动回退路径、公共 API 请求 schema 枚举扩展。
- **当前阶段与近期优先级**：与 roadmap「P1 重构因子评估」同向；本轮只交付 B1/B2/B3/B4 首切片，A 档数据验证仍是晋级硬前置。
- **受影响模块和文档**：`app/services/`、`app/schemas/`、`app/api/routes/`、`scripts/research/`、`backend/tests/`；同步 roadmap、研究资格门槛 living doc、本文档与索引。
- **独立复核结论**：未触发可用独立角色（运行环境未启用金融/规则独立复核 agent），按协议第 2 节回退为主代理自查，独立性缺口列 P1。
- **金融硬检查**：血缘（固定 release + 控制面 digest 跑前后一致 + evidence_sha256）✓；时点（训练配对仅用训练窗内日历对，horizon 目标不越训练末日；测试窗纯样本外）✓ 附声明 1；复权/公司行为（沿用既有引擎与声明）✓；金融精度（全 Decimal，0.3 仓位为精确定点）✓；回测假设（回退显式记录 gate_fallback，默认 exit 与历史一致）✓；组合风控（约束未改）✓；复现审计（config_hash 绑定 v2 全字段、v1 哈希冻结测试）✓；模拟推演边界（research_only，未晋级）✓。
- **P0/P1 阻断项**：P0 无。P1 两项：① 独立复核缺口（同上轮记录，用户指令要求直接推进，接受并记录，退出条件=下次 T2 由金融/规则角色复核）；② 同段样本改革动机（声明 1，退出条件=C5 长样本敏感性面）。按协议附条件提交。
- **P2 建议**：① 把 v2 接入 full replay 产物生成器以让门槛 G6 真正变绿；② 相关性去重阈值 0.7 与观察数 40 纳入 C5 敏感性面；③ 回退路径补现金收益计提后与 C4 一并评审。
- **测试与验证**：ruff 全过；选参器 v1+v2+诊断 38 passed；驱动与宇宙 62 passed；服务层 84 passed；全量后端测试分两批：第一批 1321 passed/1 skipped，第二批首跑 21 failed（与改动前全量跑相同的互扰文件集），按原清单复跑两次均全绿（1566 passed/2 skipped），确认为宿主守卫/测试间互扰所致的 transient 失败、非本轮变更引入；三组实跑 exit 0、控制面 digest 一致；文档索引重建后 `--check` 无漂移（218 文档）。
- **文档同步**：roadmap（状态段 + 近期执行顺序）、research-qualification-gates.md（G6 备注）、本文档、aiDoc/memory 踩坑一条；README 核心 API 面未新增路由，枚举扩展已在 roadmap 状态段披露。
- **最终结论**：附条件允许提交（P1 已记录并接受）。

## 6. 复现命令

```bash
cd backend
PY=.pytest_tmp/coverage-env-1222/Scripts/python.exe   # 或 .venv/Scripts/python.exe
$PY -m scripts.research.compare_stock_risk_filters --period recent --selection-policy training_ic_v1 --gate-fallback exit
$PY -m scripts.research.compare_stock_risk_filters --period recent --selection-policy training_ic_v2 --gate-fallback exit
$PY -m scripts.research.compare_stock_risk_filters --period recent --selection-policy training_ic_v2 --gate-fallback reduced30
```