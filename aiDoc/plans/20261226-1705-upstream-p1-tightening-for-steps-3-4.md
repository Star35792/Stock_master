---
doc_type: plan
status: current
as_of: 2026-12-26
note: >-
  步骤 3/4 上游金融专家 4 项 P1 的收紧方案：把换股权益转换、LTD 成交截止、
  真判定验收充分性、回补口径承接写成可执行条款与判定契约；只归档方案与只读证据，
  不改数据、代码、schema，不宣称 P0 或 P1 已关闭。
---

# 步骤 3/4 上游 4 项 P1 收紧方案（不动工）

> 上游：[幸存者偏差修复方案](20261226-0754-survivorship-bias-fix-plan.md)、
> [步骤 2 专项 T2](20261226-0814-delisted-history-backfill-t2.md)。
> 证据：[退市窗口 PIT 覆盖与涨跌停暴露](../data/20261226-1656-delisted-window-pit-coverage-and-limit-exposure.md)、
> [95 只分类清单与回填策略](../data/20261226-1700-delisted-reason-classification-and-backfill-policy.md)。
> **本文是方案层收紧，不是实施记录**：P0-1 与 4 项 P1 关闭前仍不得进入数据回补动工。

## 1. 触发与边界

金融行业专家独立复核给出「有条件通过、附 4 项 P1」，其中第 4 项明确 `Y>0` 与
「bar 覆盖完整」**不足以作为 `survivorship_bias_resolved=true` 的充分条件**。此前 4 项
散落在上游方案的评审材料里，只有方向、没有可执行的验收条款与判定输入清单，导致
步骤 3/4 无法按顺序闭合。本轮把它们逐项收紧，并补齐代码现状核对与六窗日期事实。

边界（与上游方案一致）：不写 `raw`/`market`/温层、不改 schema、不改回放与因子逻辑、
不引入交易所涨跌停报价、不宣称幸存者偏差已消除。涉及回测假设与产物判定口径，
**本方案本身属 T2**；本轮只归档方案与只读证据，不触发步骤 2/3/4 动工。

## 2. 代码现状核对（2026-12-26 只读，行号为准）

| 位置 | 事实 | 对 P1 的意义 |
| --- | --- | --- |
| `backend/scripts/research/dynamic_stock_universe.py:55-74` | `observed` 视图 inner join `market.daily_bar`，`trade_date >= list_date AND (delist_date IS NULL OR trade_date < delist_date)`，`adjust_type='none'` / `quality_status='trusted'` / `is_suspended IS FALSE` / 正价量 / 排除 `invalid_rights` 日；`GROUP BY symbol,trade_date HAVING count(*)>1` 为 ambiguous bar 断言 | 有 bar ≠ 入池；回补必须同时满足这些列条件，且不得制造重复三键 |
| 同上 `:25-42`、`:126-134` | `HISTORY` 最小观测门槛（`momentum_60`/`beta_60`/`residual_volatility_60` 需 61 个收盘，`max_drawdown_20` 需 39），`panel` 只在 `observations >= HISTORY[name]` 时给出因子值 | 有 bar ≠ 出因子；短历史退市股可能整段无因子值 |
| 同上 `:95-106`、`:116-122` | `adjustments` 仅接受 `cash_dividend`/`bonus_share`/`mixed`/`rights_issue`，倍率 `prev*shares/(prev-cash+rights*price)`；`base` 以 `ASOF LEFT JOIN` 承接倍率 | 换股合并无动作类型，`merger_delisting` 只能按最后价无声平仓 |
| `backend/app` 控制面 `market.corporate_action` | `action_type` 实测仅 4 类（44,826 / 8,925 / 3,400 / 955 行），**无 share_swap/merge**；`002013.SZ`/`000666.SZ`/`000780.SZ` 均无公司行为记录 | 权益转换建模须扩枚举与引擎，属另提 T2，不在本步骤范围 |
| `backend/scripts/research/replay_dynamic_stock_pool.py:391-433` | `verify_execution` 用 `security.list_date/delist_date` 作 lifetime 边界，`day >= end` 即拒绝持仓；`:412-417` 只放行 `cash_dividend`/`bonus_share`/`mixed` 三类 ex-date 事件 | 真正截止应是 LTD；现有守卫用摘牌日，无法表达「LTD 后不可成交」 |
| 同上 `:496-506`、`:509-538` | `_check_baseline_limits` 对 `limit_up`/`limit_down` 为 NULL 只累加 `missing_limits` 并写入报告 `fills_missing_limits`，不作已核验可成交 | 回补须保留 `pre_close`，验收须显式声明参考价 NULL |
| 同上 `:603`、`:629` | **两处硬编码 `survivorship_bias_resolved=False`**：`status_audit` 报告与 `run()` 顶层输出；`:617-637` 顶层另输出 `warm_release_tag`、`market_sha256`、`control_sha256` | 步骤 4 两处都要改，且新判定必须绑定温层发布血缘 |
| 同上 `:617-622`、`:644-649` | `run()` 走 `WarmLayerStore` 父链校验后 `build_history()`；六窗循环用 `baseline()` 取 #89-94 的 `old` 存档信号并 `check_control()` 比对 | 回放重放**存档信号**，补 bar 不会凭空产生退市股信号 |

**六窗测试期（来自已归档的默认发布完整回放输出）**：

| run_id | start | end |
| --- | --- | --- |
| 89 | 2022-10-31 | 2023-01-30 |
| 90 | 2023-01-31 | 2023-04-25 |
| 91 | 2023-04-26 | 2023-07-25 |
| 92 | 2023-07-26 | 2023-10-25 |
| 93 | 2023-10-26 | 2024-01-18 |
| 94 | 2024-01-19 | 2024-04-23 |

据此可把权益转换的影响范围**精确定位**：`002013.SZ` LTD 代理 2023-02-07 落在 **#90**，
`000666.SZ` LTD 代理 2023-08-31 落在 **#92**，`000780.SZ`（2022-01-24 摘牌、全程停牌）
早于 #89 起点、不进六窗测试期。

## 3. 四项 P1 逐项收紧

编号 P1-1～P1-4 对应金融专家复核结论第 2、1、4、3 点，便于后续逐项关闭。

### P1-1 吸收合并权益转换（步骤 3）：推荐「不建模 + 影响上限测算 + 显式标注」

事实：`market.security` 无 `delist_reason` 列，分类落在
[分类清单](../data/20261226-1700-delisted-reason-classification-and-backfill-policy.md) 与 raw
`request_params` 标签；2 只合并样本与 1 只主动退市样本已可定位。存续方行情**齐备**：
温层 2023 分区 `600372.SH`（中航机载，原中航电子）235 行、`001289.SZ`（龙源电力）242 行，
而 `002013.SZ` 该分区 0 行。缺的不是存续方价格，而是换股关系与引擎支持。

两个选项（**推荐选项 A，待用户确认**）：

- **选项 A（不扩范围）**：维持 `adjustments` 四类动作与 `verify_execution` 现有边界，
  在步骤 3 证据文档与产物中显式标注 `unmodeled_equity_conversion`，并做**可复核的影响上限
  测算**，不宣称无偏。测算口径：
  1. 只对六窗测试期内有 LTD 的合并样本计算，本窗口实际仅 `002013.SZ`（#90）；
     `000780.SZ` 无可交易 LTD 且在测试期外，列入不可覆盖清单、不参与测算。
  2. 对照两条路径：`无声平仓路径` = LTD 收盘价 × 持仓数量；`权益延续路径` =
     LTD 收盘价 × 换股比例 0.6647 ×（存续方 `600372.SH` 在换股实施后首个可交易日收盘价
     / LTD 当日存续方收盘价无量纲化后的相对表现）。差额按 `top_n=20` 等权组合的
     **单只权重上限 5%** 放大到六窗 `total`/净值曲线的上界。
  3. 结论写成「权益转换未建模的最大可能影响 ≤ X，且仅影响 #90」，
     并连同 `equity_sha256` 与差异方向一起入证据文档；X 不得由估计式反推成"真实收益"。
  4. 主动退市 `000666.SZ` 的现金选择权 9.24 元/股同样按「现金选择权 vs 无声平仓价」
     做影响上界说明，不建模行权。
- **选项 B（另提 T2）**：新增 `share_swap` 动作类型、存续方映射与持仓结转，扩
  `market.corporate_action` 枚举、引擎倍率公式与 `verify_execution` lifetime 校验，
  并需机读 `delist_reason`（涉及 schema/数据契约）。**不在步骤 2/3 当前范围**，
  也不作为 `survivorship_bias_resolved=true` 的前置条件。

判定影响：若采用选项 A，`survivorship_bias_resolved` 的 `..._reason` 必须携带
`unmodeled_equity_conversion` 与影响上界引用；该标记可以表达「数据层偏差已消除」，
**不得**表达「换股权益已正确建模」。

### P1-2 LTD 成交截止（步骤 2 产出 → 步骤 3 消费）：把「更宜」升级为必做

[PIT 覆盖证据](../data/20261226-1656-delisted-window-pit-coverage-and-limit-exposure.md) 已把
风险量化：94/95 有可交易 LTD 代理，与 `delist_date` 相差 1～81 日历日（均值 16.38），
LTD 之后仍有 1,036 个 `suspended` 状态日，`000780.SZ` 窗口内 15 个交易日全停牌。
收紧为四条硬要求：

1. **上界逐只取 LTD**：动工时按证据文档 §3 的只读 SQL 生成逐只上界清单，
   在 `market.daily_bar` 与重导出 Parquet **双侧**断言 `max(trade_date) <= ltd_proxy`；
   不得用 `delist_date` 代替，也不得把 95 行估算差当成精确请求数。
2. **PIT 状态按交易日映射**：`is_suspended` / `special_treatment_status` 由
   `security_status_event` 去重快照给出（窗口内 24,404/24,404 全覆盖），
   禁止用当前值回填；`suspended` 日不得写成 `is_suspended IS FALSE` 的可交易 bar。
3. **不可覆盖清单单列**：`000780.SZ` 一类全程停牌样本标为「无可交易日、不入池」，
   不补零价 bar、不计入覆盖率分子分母。
4. **消费侧生命周期收紧**：步骤 3 把 `verify_execution`（`:421-433`）的 lifetime 上界由
   `delist_date` 改为逐只 LTD，并补测试断言「无持仓、无成交跨 LTD」；
   `observed` 的 `is_suspended IS FALSE` 只作二次守卫，**不承担回补正确性兜底**。

**后续进展（2026-12-26）**：步骤 3 首轮重跑已按第 2 条的 PIT 状态把个股停牌日
从执行日历剔除（不合成停牌 bar），并把 PIT 证据透传给 `verify_execution`；
第 4 条的「lifetime 上界改 LTD + 无持仓/成交跨 LTD 断言」**仍未实施**，
证据见 [步骤 3 首轮重跑证据](../data/20261226-1835-delisted-replay-pit-suspension-calibration.md)。

边界：LTD 代理来自本地状态事件，非交易所公告确认；高 gap 样本（21 只 >30 天）
在动工前按 [分类清单](../data/20261226-1700-delisted-reason-classification-and-backfill-policy.md)
的 A 级公告做外部核实，交易类强制退市「不设退市整理期、决定后 15 个交易日内摘牌」
与换股停牌已能解释大部分长尾，不得据此把代理冒充公告口径。

### P1-3 验收充分性（步骤 3 → 步骤 4）：四层验收，true 的充分条件

把「`Y>0` + bar 覆盖完整」扩为 **L0～L3 四层**，任一层不通过即 fail-closed：

| 层 | 内容 | 数据来源 |
| --- | --- | --- |
| L0 清单覆盖 | 窗口内 95 只逐只给回补结果（有 bar / 无可交易日 / 缺源及原因），覆盖率 = 有可交易 bar 的股票数 ÷（95 − 无可交易日清单数）；阈值建议 ≥ 0.95（与项目既有覆盖率门槛同量级），**具体阈值随 P0-1 口径确认** | `market.daily_bar` + 温层 manifest |
| L1 三层计数 | 退市股分别给出 **入池 bar 数 → 出因子数 → 出信号数 → 成交数**，逐层递减可解释；`HISTORY` 门槛导致的有 bar 无因子须单列 | `dynamic_stock_universe.py` 的 `observed`/`panel` 与逐日池重算 |
| L2 六窗差异 | 以 12-18 基线为对照，六窗池规模、IC、净值与信号哈希差异**非零且方向可解释**，附补齐前后 `equity_sha256`/`signals_sha256` | 重跑产物 + `check_control()` |
| L3 判定一致性 | `survivorship_bias_resolved` 当且仅当 L0～L2 与时点还原生效、数据完整全部通过；否则 false 且 `..._reason` 非空 | 步骤 4 判定函数 |

**关键口径**：`replay_dynamic_stock_pool.py` 重放的是 #89-94 **存档信号**，
补 bar 不会凭空产生退市股信号。因此 L1 三层计数与 L2 差异必须以
`dynamic_stock_universe.py` 的**逐日池重算**为准；`replay` 的 `check_control()` 只能用于
证明「默认发布下旧净值未被意外改动」，**不得**用作退市股入池的证据。

### P1-4 回补口径承接（步骤 2 产出 → 步骤 3 可复算）

把上游第 3 点从风险提醒收紧为步骤 2 交付物与步骤 3 校验项：

- raw 批次 `request_params` 留痕外部源复权参数、抓取时间、`response_sha256`、
  `delist_reason`/`delist_subtype`/`evidence_level`/`source_ref`；`adjust_type='none'`
  不得冒名复权价，防双重复权。
- `corporate_action` / `invalid_rights` 与日线**同期**回补，否则 ASOF 倍率错、
  序列断裂并悄悄压低 Y；与既有 8 只新退市股 bar 按 `(symbol,trade_date,adjust_type)`
  幂等去重，避免触发 `:71-74` ambiguous 断言。
- 温层重导出血缘与 12-18 基线分离：新发布走已闭合的 P0-2 消费链
  （`--release-tag`、`verified_files()` 父链全量校验），报告保留 `market_sha256`、
  `control_sha256`、`warm_release_tag`，`--check` 无漂移。
- 保留 Tushare `daily` 的 `pre_close`；验收声明「回补 bar 的 `limit_up`/`limit_down`
  为 NULL、涨跌停边界由 `pre_close` 推导」，`fills_missing_limits` 计入报告。
- 证据分级声明：2023 年 43 只强制退市为 B 级年度汇总口径、`603555.SH` 为 C 级，
  不得当 A 级机读使用；需要逐只子类作机读判定前先做公告核实升级。

## 4. 步骤 4 判定契约（供后续实施，本轮不改代码）

`survivorship_bias_resolved` 由硬编码改为**判定函数输出**，两处都要改：
`replay_dynamic_stock_pool.py:629`（`run()` 顶层）与 `:603`（`status_audit` 报告）。

输入（全部可复算、不引入当前值）：

1. 时点还原生效标志：候选池按 `list_date`/LTD 逐日重算，且非 whole-period exclusion set；
2. 数据完整性：market 与 Parquet 双侧上界断言、PIT 状态非当前值回填、`pre_close` 保留；
3. L0 覆盖率达标且不可覆盖清单单列；
4. L1 三层计数通过（退市股至少有一层非零，递减可解释）；
5. L2 六窗差异非零且方向可解释；
6. 权益转换按 P1-1 选项 A 标注并附影响上界（或选项 B 实施完成）；
7. 温层发布血缘可复核（`warm_release_tag`/`market_sha256`/`control_sha256`）。

输出：`survivorship_bias_resolved: bool` + `survivorship_bias_resolved_reason: str`
（缺口原因码，如 `p0_1_scope_unconfirmed` / `ltd_upper_bound_unverified` /
`three_layer_counts_missing` / `unmodeled_equity_conversion`），
与 `pit_verified`/`tradability_verified` 并列。**fail-closed**：任一输入不可核验即 false；
旧产物保持 false 不被篡改；判定不得由调用方参数覆盖。
配套测试：构造「全通过」「L0 未达标」「三层计数缺失」「权益转换未标注」四类夹具，
断言 true 只在第一类出现且 reason 为空。

## 5. 执行顺序与门禁

1. **P0-1 范围口径最终确认**（用户）：步骤 2 专项方案已裁决「仅窗口内」，
   需用户对 95 只范围与 L0 阈值点头。
2. **步骤 2 动工**：约 1,286 次请求、与 `daily_loop` 争写锁，按专项 T2 的
   容量/写锁/恢复 runbook 执行；产出逐只 LTD 上界清单与双侧断言证据。
3. **步骤 3 重跑**：以逐日池重算出具 `aiDoc/research/` 证据（L0～L2 + 影响上界），
   再按 P1-2 收紧 `verify_execution`，单独 T2。
4. **步骤 4 判定改造**：按 §4 契约改两处硬编码与配套测试，单独 T2。

每一步单独评审；本轮只归档方案与只读证据。P0-1、LTD 上界清单、B/C 级证据升级
与 4 项 P1 关闭前不得跳过第 1、2 步。

## 6. T2 评审简表（本轮方案文档）

| 项 | 结论 |
| --- | --- |
| 触发原因 | 收紧回测假设、验收口径与产物判定契约（上游金融专家 4 项 P1） |
| 项目现状 | 步骤 2 P0-2 已闭合、P1-3 文档清单与动工前只读核实已归档；步骤 2 数据回补未动工，P0 数据阻断仍在 |
| 证据 | 本文 §2 代码行号核对、§2 六窗日期（已归档回放输出）、两份 `aiDoc/data/` 证据文档；全部只读 |
| 风险等级 | T2（方案层），但**不改代码/schema/数据**，实际变更风险限于口径表述 |
| 阻断项 | P0-1 范围口径确认、4 项 P1 的方案实施（本文只收紧不关闭）、上游 P0 数据阻断 |
| 验证结果 | 只读 SQL 核对 `corporate_action` 四类动作、存续方 2023 分区行情、六窗日期；本轮无代码改动，提交前跑 `test_doc_status_index.py` 与索引 `--check` |
| 文档同步 | 上游方案步骤 3/4 加本文引用；roadmap 记录收紧进度；`aiDoc/memory/README.md` 记录工作记录落点偏好；重建文档状态索引 |

## 7. 明确不做

- 不改 `market.security` / `corporate_action` schema，不新增 `delist_reason` 机读列。
- 不建模换股权益转换（选项 B 需另提 T2），不宣称幸存者偏差已消除或无偏。
- 不写 raw/market/温层，不启动约 1,286 次采集，不争写锁。
- 不改 `replay_dynamic_stock_pool.py` / `dynamic_stock_universe.py` 任何逻辑，
  不把 LTD 代理冒充交易所公告确认的最后交易日。
- **工作记录不再写进 `.workbuddy/memory/` 日志**：按 2026-12-26 用户要求，
  本轮记录由本文、`aiDoc/memory/README.md` 偏好条目与 roadmap 进度承载。
