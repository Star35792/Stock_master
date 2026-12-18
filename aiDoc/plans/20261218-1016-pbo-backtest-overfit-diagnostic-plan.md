---
doc_type: plan
status: snapshot
as_of: 2026-12-18
note: >-
  PBO（回测过拟合概率）诊断脚本的详细落地方案，已实施并验证。
  实现：`app/services/backtest_overfit.py`（CSCV-PBO + block bootstrap 纯函数）、
  `scripts/factors/backtest_overfit_probability.py`（CLI 只读入口）、
  `tests/test_backtest_overfit.py`（9 项单测）。冒烟：volume_stability_20 版本间
  PBO=0、difference 模式 p=0.4689 不显著，均只读不写库。
---

# PBO 回测过拟合概率诊断 · 实施方案

## 1. 定位与边界（一句话）

给"滚动选参选出的因子/参数，有多大可能是多次尝试后挑出来的幸存者"一个**量化的概率**，
与项目既有的滚动留出验证**并列披露、不互相替代**，只读、不写库、不进任何因子准入闸门。

**硬边界（与 `factor_decay` 完全一致）**：
- `research_only = True`：不修改 `factor_profile`、不改因子方向/资格、不动 schema、不新增表。
- `pit_verified = False`：只读现有 `rank_ic_1d` 快照，不重新认证历史时点可得性。
- 结果只作为**置信度证据**，不据此单独删因子或改阈值。

---

## 2. 方法论（要实现的数学）

### 2.1 PBO（CSCV 框架）

来源：Bailey / Borwein / López de Prado / Zhu (2017)「The Probability of Backtest
Overfitting」，华泰金工《人工智能 22》复述。

输入：N 组"策略"的 T 期收益矩阵 `M[T×N]`。在本项目语境，"一组策略"＝
**同一个候选因子的一个（参数/方向）配置**，收益序列用该因子配置在滚动窗口内的
**逐日 RankIC1**（或对齐后的日收益）替代。

定义：`PBO = P[SR_{n*} < Median(SR)]`，即"训练集夏普最高的配置 n*，在测试集排名
落在后 50% 的概率"。

CSCV 步骤：
1. 把 T 期切成 S 份（S 为偶数），每份长 `T/S`。
2. 从 S 份里任取 S/2 份拼"训练集"、余 S/2 份拼"测试集"，共有 `C(S, S/2)` 种组合。
3. 每种组合下：算每列（每配置）训练集夏普 → 找训练集最优列 n* → 记它在测试集夏普的
   **相对排名**（排名越大越差）。
4. `PBO = 排名落在后 50%（即相对排名 ≥ 0.5）的组合数 / 总组合数`。

细节（锁定，不拟合）：
- **S 取值**：T/S 越小组合越多、越稳但越慢；T/S 越大越受偶然性影响。**默认 S=16**
  （T 足够时），并给出 `S ∈ {8, 16}` 两档结果。
- **排名指标**：默认夏普（IC 序列的 mean/std）；本方案额外给出用**信息比率**
  （对基准超额）的变体，因 IC 序列无基准，IR 变体用"对齐后正号占比"作为稳健替代，
  命名 `robustness_alt`，不并入 PBO 主值。
- **组合上界**：`C(16,8) = 12870` 组，全量枚举可承受；若用户传 S=20（`C(20,10)=184756`），
  用**随机抽样 10000 组**而非全量，并在报告声明 `sampled`。

### 2.2 Bootstrap 重采样（单策略 vs 基线）

来源：华泰金工《人工智能 19：偶然中的必然——重采样技术检验过拟合》。

用途：回答"challenger（新因子）是否**显著**优于 incumbent（现有因子）"，而非"多组里挑最优"。

步骤：
1. 对两列收益序列（challenger / incumbent 的逐日 IC 或收益）的**差值序列**做块 bootstrap
   （block bootstrap，块长默认 10 日，保留时序自相关，不逐日独立重采样）。
2. 重采样 B=10000 次，每次重算差值均值（或夏普差），得到零假设下的经验分布。
3. 输出：单尾 p 值 = `P(重采样差值均值 ≤ 0)`；若 p < 0.05 记 `significant`，否则 `not_significant`。

边界：bootstrap 不能创造"平行世界"的真实性，只给出"给定自相关结构下，这个优势是否稳定"的参考。

---

## 3. 数据接入（复用现有，零新数据）

| 数据 | 来源 | 说明 |
| --- | --- | --- |
| 逐日 RankIC1 | `factor.factor_profile.rank_ic_1d` | 经 `read_profiles(cutoff, name, version)` 读取，返回 `(calendar, {identity: [Profile]})` |
| 夏普分子/分母 | `app.factors.rank_ic.mean` / `standard_deviation` | 全 Decimal 精度 28，可直接复用，禁止另写 float 路径 |
| 日历对齐 | `read_profiles` 返回的 `calendar` | 与 `factor_decay.assess` 的 mature/embargo 口径一致 |

**"策略配置"如何从现有数据构造**（这是本方案的关键设计，避免凭空造数据）：
- **单因子多版本 PBO**：同一 `factor_name` 的多个 `factor_version` 各算一列 IC 序列，
  构成 `M[T×N]`（N=版本数）。回答"这个因子当前最优版本是不是过拟合"。
- **单因子多窗口 PBO**（对应滚动选参）：把 `training_ic_v1` 的六窗重放里，同一因子在
  各窗口的逐日 IC 拼接，每个"窗口-方向"配置算一列。回答"六窗选出的最优窗口/方向是否过拟合"。
- **多因子比较 Bootstrap**：challenger vs incumbent 两列 IC，跑 §2.2。

> 若用户只想测"单个策略自身"，则用**内部切片**构造伪列（把该策略的 T 期切成 N 段、
> 每段作一列），这是 CSCV 对"无多策略"场景的标准退化，须在报告显式声明 `synthetic_columns`。

---

## 4. 代码结构（照 `factor_decay` 范式）

```
backend/app/services/backtest_overfit.py        # 服务层纯函数（无 IO 决策，可单测）
backend/scripts/factors/backtest_overfit_probability.py  # CLI 只读入口
backend/tests/test_backtest_overfit.py          # 单测
```

### 4.1 服务层 `app/services/backtest_overfit.py`

纯函数，输入序列、输出 dict，不碰 DB：

```python
"""Read-only backtest overfitting diagnostics. Never changes factor gates."""

from app.factors.rank_ic import mean, standard_deviation

# 锁定常量
DEFAULT_S_BLOCKS = 16        # CSCV 切块数
MAX_ENUMERATE_COMBOS = 20000 # 超过则随机采样
BOOTSTRAP_REPLICATES = 10000
BOOTSTRAP_BLOCK_LEN = 10     # block bootstrap 块长（保留自相关）

def _sharpe(series: list[Decimal]) -> Decimal | None:
    """mean/std；std 为 0 或样本 <2 时返回 None。复用 rank_ic 的 mean/std。"""

def cscv_pbo(columns: list[list[Decimal]], *, s_blocks: int = DEFAULT_S_BLOCKS,
             seed: int = 0) -> dict:
    """返回 {pbo, s_blocks, n_combos, sampled, per_column_sharpe, ...}"""

def block_bootstrap_difference(a: list[Decimal], b: list[Decimal], *,
                               block_len: int, replicates: int, seed: int) -> dict:
    """返回 {p_value, significant, mean_diff, ci_low, ci_high}"""

def assess_factor_versions(calendar, groups, *, s_blocks, seed) -> dict:
    """把 read_profiles 的 groups 转成 CSCV 输入并调用 cscv_pbo。"""

def overfit_report(cutoff, factor_name=None, *, s_blocks, seed, mode) -> dict:
    """顶层入口，产出与 factor_decay_report 同构的 method/research_only/limitations。"""
```

**关键约束**（对齐项目风格）：
- 全部 Decimal，`precision=28`，可复现；`seed` 固定默认值，报告里回写 seed。
- 序列缺值：IC 序列中 `None` 不填充为 0，而是**要求各列在公共日历上对齐后，
  缺失占比 < 阈值（默认 20%）才继续**，否则 `insufficient_alignment`，符合项目"缺证不补"原则。
- `method = "backtest_overfit_v1"`、`research_only = True`、`pit_verified = False`、
  `limitations` 列表（见 §6）。

### 4.2 CLI `scripts/factors/backtest_overfit_probability.py`

照抄 `factor_decay_monitor.py` 结构：

```
--factor-name NAME        # 可选；不给则对全部 profile 分组跑版本间 PBO
--mode {versions,window,difference}
--challenger NAME@VER     # mode=difference 时与 --factor-name 配对
--s-blocks N              # 默认 16
--seed N                  # 默认 0
--as-of YYYY-MM-DD        # 默认 last_close()
--format {json,markdown}  # 默认 json
```

输出 JSON 报告到 stdout（不落库），Markdown 版含 PBO 值、每列夏普、组合数、p 值、limitations。

### 4.3 单测 `tests/test_backtest_overfit.py`

- 纯随机列（已知无 alpha）→ PBO 应接近 0.5 附近且不报错；
- 单调占优列（一列恒优）→ PBO 应显著低于 0.5；
- 缺值超阈值 → `insufficient_alignment`；
- 确定性：同 seed 两次运行结果逐字节一致；
- `s_blocks` 奇数 → 报错。

---

## 5. 验收口径

1. 对 `volume_stability_20@v2-qfq-2y` 等有充分样本的因子跑 `mode=versions`，产出非空 PBO。
2. 对六窗重放产物跑 `mode=window`，产出"最优窗口配置的 PBO"。
3. 纯随机对照组 PBO ∈ [0.4, 0.6]（作为方法自检，不对外宣称）。
4. 两次运行同 seed 结果一致；`insufficient_alignment` 路径正确。
5. 运行 `uv run --project backend python -m scripts.factors.backtest_overfit_probability --help` 正常。

---

## 6. limitations（报告必须声明）

1. `current_snapshot`：读的是当前快照，非历史 PIT 重放。
2. `path_dependence_ignored`：CSCV/PBO 忽略时序自相关与 regime 切换，结果仅参考。
3. `rank_ic_not_tradeable_return`：IC 序列 ≠ 可交易收益，PBO 测的是"选参稳定性"而非"净值过拟合"。
4. `synthetic_columns`（单策略退化时）：内部切片构造伪列，口径弱于真实多策略。
5. `bootstrap_block_len_assumption`：块长 10 日为固定假设。

---

## 7. 评审与文档同步（T2）

- 属"因子/策略口径相关的只读研究能力"，按 `decision-review-protocol.md` 判 **T2**，
  评审通过后再动工；本方案即评审输入。
- 动工后同步：`aiDoc/plans/roadmap.md`（量化维度进展）、
  `aiDoc/research/decision-factor-framework.md` §1 结论（新增一句"PBO 诊断仅研究"）、
  本方案 `status` 改 `snapshot` 并回写完成口径。
- 收尾跑 `uv run --project backend python scripts/ci_check.py --scope backend`。

---

## 8. 明确不做（防范围蔓延）

- 不把 PBO 结果写进 `factor_profile`、不接准入闸门、不据此删因子。
- 不做真实净值回测的 PBO（那需要完整持仓/成本重放，属另一任务，且 P6 之后才谈得上）。
- 不采集一致预期等新数据。
