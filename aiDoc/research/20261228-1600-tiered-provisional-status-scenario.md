---
doc_type: evidence
status: partially_superseded
as_of: 2026-12-28
superseded_by: research/20261228-0118-chinext-historical-limits.md
note: >-
  仅推导价带版本由 v2 接替。下述状态逻辑和 v1 历史实跑记录保留。
  分层 provisional 状态执行场景（tiered_provisional_status_v1）的定义、契约测试、金融专家
  独立复核与 recent 时段实跑。实跑结论：该时段的 unknown 全部来自整段无观察的证券，
  场景按设计零提级，tiered 与 adjacent 逐项相同；stored→adjacent 差距来自参考价而非状态。
  产物 research_only，不构成晋级依据。
---

# 分层 provisional 状态执行场景：定义、复核与 recent 实跑

## 1. 背景与范围

严格状态策略 `exact_day_no_st_buys_unknown_blocked_v1` 下，当日无 `security_status_event` 观察的交易日一律 `unknown` → 禁止交易。独立复核（[training_ic_v1 评审](20261228-0940-training-ic-v1-independent-review.md)）指出 stored 口径 0 成交，并提出评审项 A2：unknown 是否应按"最近一次可用观察"分级携带，而不是一刀切阻断。

本轮落地 `tiered_provisional_status_v1` 作为**研究敏感性对照**，叠加在冻结的严格策略与相邻收盘场景（`adjacent_close_reference_v1`）之上。**不做**：修改严格策略/相邻场景、接入基线或生产路径、修改回测引擎撮合与费用、宣称任何 PIT 可交易性。提交 `d4c77db`。

## 2. 场景定义

| 规则 | 取值 |
| --- | --- |
| 适用键 | 相邻场景中状态仍为 `unknown` 的 `(symbol, trade_date)` |
| 回看窗口 | `max_lookback_sessions=10` 个交易所会话；取最近一次**早于当日**的观察 |
| `normal` 携带 | → `provisional_normal`：可买可卖；带 = `a_share_price_band_v1` 对 normal 的推断带（主板 ±10%） |
| `ST` 携带 | → `provisional_st`：只卖不买；带 = ST 推断带（主板 ±5%） |
| 参考价 | 优先 bar 自身 `pre_close`；缺失时取前一 session 可信 bar 的 `close`（`own_pre_close` / `prior_close` 记入证据） |
| 存储带 | 仅当构造审计时的快照本身带 `limit_up/limit_down` 才用 `stored_unverified`；enrich 合成的 limit 一律清空后按携带状态重新推导 |
| fail-closed 阻断 | 当日 bar 停牌 / `is_suspect` / 非 `trusted`；当日 `special_treatment_status` 与携带状态矛盾；**观察日所在会话之后、执行日之前的每个会话都必须有可信、未停牌、标记不矛盾的 bar**（中间 bar 缺失 ≈ 中间曾停牌，一律不提级）；更早观察为 suspended / conflict / unknown / delisting / unlisted；**当日存在血缘不完整的观察**；参考价缺失且前一日 bar 不可信；回看超窗；会话序列无序 |
| 证据 | `scenario_policy=tiered_provisional_status_v1`、`provisional` 计数、`provisional_sha256`（对 `(key, obs_date, obs_state, kind, reference)` 全量哈希）、`inputs_sha256`、`fill_band_origins["provisional_status"]` |
| 无变更时 | 返回相邻场景对象本身（`scenario_policy` 仍为 adjacent） |
| 资格标记 | `research_only=true`、`pit_verified=false`、`tradability_verified=false`（状态观察为事后采集，前推不证明时点可交易性） |

严格策略与相邻场景的判定路径不经过任何 provisional 状态，`_PROVISIONAL_TO_STATE` 对非 provisional 状态为恒等映射，二者决策逐字节不变。

## 3. 代码变更与测试

| 文件 | 变更 |
| --- | --- |
| `backend/scripts/research/stock_status_audit.py` | `_read_status` 新增 `history` 副产物（每证券按日序的 `(trade_date, usable_state)`，不完整观察记为 `unknown`；不进入 status map 与 observation digest）；`StatusAudit.__init__` 记录 `stored_limit_keys`；新增 `with_tiered_status()`；`check()`/`_limits()`/`report()` 识别 provisional 状态与来源。 |
| `backend/scripts/research/compare_stock_risk_filters.py` | `evaluate()` 新增 `("tiered", tiered)` 对照组；`run()` 顶层写入 `tiered_status_policy`、`band_rule_version`；`compare()` 结果新增逐账户 `tiered_provisional` 计数（不进入任何哈希，`--summary` 下可见）。 |
| `backend/tests/test_stock_status_tiered.py` | 14 个契约测试：提级与带、ST 只卖、suspended/conflict/缺观察/不完整血缘保持阻断、回看窗口边界、停牌与矛盾标记、不可信 bar、**区间中间 bar 的矛盾/不可信/缺失阻断、与回看上限的交互、携带 ST 遇 normal 标记、非交易日观察**、前置条件与无序会话、无 unknown 时原样返回、引擎成交归因、enrich 后仍按携带状态推导。 |

本轮修复的三个缺陷：①测试脚手架空列表 `executemany`；②当日存在不完整血缘观察时仍用更早观察提级；③**compare 路径下 enrich 合成的 `limit_up/limit_down` 被当作存储带**，使 `provisional_st` 拿到 ±10% 而非 ±5% 且标签误报 `stored_unverified`（独立复核 P1）。另修正测试中 provisional_normal 带期望（±5% → ±10%，依据 `app/market/price_limit.py` 主板规则）。

第二次独立复核（区间扫描规则）：有条件通过、无 P0、P2 级；P1 为本文档同步（已完成）。复核确认切片 `sessions[bisect_right(sessions, obs_date):index]` 恰好覆盖观察日会话之后、执行日之前的全部会话，`obs_date` 为非交易日时回看距离与扫描范围同向保守，扫描长度受回看上限约束，阻断无法经链式提级绕过（回看只读真实观察、不读 provisional 状态）。

验证：ruff 通过；直接受影响 8 个测试文件 118 用例通过；全量后端门禁 2897 passed / 3 skipped（首版，constructor 最终改动后以受影响子集复验）。

## 4. 实跑对照（recent 时段，v1-exit）

产物：`backend/data/backtests/20261228-1540-tiered-v1-exit-recent.json`（温层 release `20261226-1755-delisted-daily-backfill`；`market_sha256`、`control_sha256`、`evidence_sha256`、`sessions_sha256` 与基线产物 `20261228-1056-v1-exit-recent.json` 全部一致；逐窗判定一致）。

**回归无损**：九个账户（plain/split/balanced/breadth/normal/guard/trend/price_trend/keep40）的 base、stored、adjacent、stress 四组收益、回撤、成交数、`trades_sha256`、`execution_events_sha256` 与基线逐项相等。

**tiered 与 adjacent 逐项相同**（九个账户均 `provisional` 为空、`fill_band_origins={"adjacent_close": n}`）。plain 账户：

| 口径 | 总收益 | 最大回撤 | 成交 | 阻断原因 |
| --- | --- | --- | --- | --- |
| stored | 0.00% | 0.00% | 0 | `limits:missing_reference` 118，`status:unknown` 2 |
| adjacent | −12.10% | −21.17% | 233 | `status:unknown` 2，`status:st_or_lower_limit` 3，`status:st_buy` 1，`limits:missing_reference` 1 |
| tiered | −12.10% | −21.17% | 233 | 同 adjacent |

stored 带分布：`missing_reference` 20,851 / 27,829 键（75.0%）、`stored_unverified` 6,498、`no_eligible_status` 480。

## 5. 覆盖查询（控制面只读，2025-12-30～2026-12-25）

| 项 | 值 |
| --- | --- |
| 有行情的交易日 / 证券 | 240 / 6,170 |
| 时段内有状态观察的证券 | 5,570（全部来源 `baostock`，1,328,641 行）；5,499 只观察 ≥239 天，另有 71 只观察不足 238 天，600 只无任何观察 |
| 有行情但无当日观察的 bar 日 | 58,370，分布于 937 只证券 |
| 其中存在**任何更早观察**的 | **0** |
| `special_treatment_status` 非空率 | `normal` 267,785、`ST` 9,850、NULL 249,919（约 47% 为空） |
| `is_suspended` bar 日 | 0（`market_inputs(exclude_suspended=True)` 已排除） |

## 6. 结论与诚实声明

1. **该时段的 unknown 不是零星缺观察日，而是整段从未被观察的证券。** 58,370 个无当日观察的 bar 日没有一个存在更早观察，分层回看按设计零提级。场景在本样本上对成交与收益**没有影响**；tiered 的价值在于为"状态观察有缺口但非全程缺失"的时段提供可归因的敏感性工具，而非改善本段结果。
2. **stored→adjacent 的 0→233 笔差距来自价格带参考价，不来自状态。** stored 的 120 次阻断中 118 次是 `limits:missing_reference`，仅 2 次是 `status:unknown`；27,829 个键中 75% 缺 `pre_close`。A2（恢复原始价带/前收）仍是缩小执行口径差距的主线，状态分级不是。
3. **ST 矛盾门的实际覆盖有限。** 约 47% 的 bar `special_treatment_status` 为 NULL，矛盾门（执行日与区间中间 bar）只对剩余 53% 生效。在状态观察覆盖率高的时段影响很小，但解读 provisional 成交时必须计入。
   **设计取向**：观察日与执行日之间只要有一个会话缺 bar（≈ 中间曾停牌）、不可信或标记矛盾，一律不提级。A 股"停牌后复牌即实施风险警示"是状态变更的高发路径，而复牌 bar 的标记又有近半为空，"复牌 bar 标记 normal"不是可靠证据；少提级的偏差方向是低估而非高估 A2 效应，且本场景为 research_only 敏感性对照。这是有意为之的 fail-closed 取向，不应作为缺陷"修复"。
4. **非 PIT。** `security_status_event` 由 BaoStock 日频回采，是事后状态；前推不构成时点可交易性证明，`tradability_verified` 保持 false。
5. **资格标记未变**：`research_only=true`，`pit_verified` / `tradability_verified` / `survivorship_bias_resolved` 均 false；门槛状态不受本轮影响。

## 7. 评审记录（T2）

- **分级/触发**：回测执行假设变更，命中评审协议 §1 第 33/34 条。
- **独立复核**：金融行业专家（子代理）→ **有条件通过**；无 P0；P1「enrich 合成带冒充存储带」已关闭并补契约测试；`_read_status` 的 `history` 副作用、compare 接入交互、fail-closed 清单逐项核对通过。P2 三项见 §8。
- **第二次独立复核（区间扫描规则，同一角色对新 diff）**：**有条件通过**，无 P0，风险 P2；P1 为本文档同步（已关闭）。切片边界、非交易日观察、回看上限交互、链式绕过、副作用范围与产物一致性逐项核对通过；"中间停牌一律不提级"被判定为可接受的 fail-closed 取向。
- **金融硬检查**：血缘（release + 四项哈希与基线一致）✓；时点（非 PIT，显式声明）✓ 附声明 4；复权/公司行为（沿用既有引擎）✓；精度（全 Decimal）✓；回测假设（场景独立标签、默认参数不变）✓；复现审计（`provisional_sha256` / `inputs_sha256`）✓；模拟推演边界（research_only）✓。

## 8. 遗留（后续候选，不阻塞）

- 已关闭（2026-12-28 第二次复核后）：P2-1 区间中间 bar 矛盾/不可信/缺失扫描已落地并补测试；P2-2 的 `tiered_provisional` 逐账户计数已加入 `compare()` 结果。区间扫描后的实跑产物 `20261228-1700-tiered-gap-v1-exit-recent.json` 与 `20261228-1540-tiered-v1-exit-recent.json` 除新增字段外逐字节相同，九账户 `tiered_provisional` 全为 0。
- 空标记下的间接矛盾（第二次复核 P2-2，既有行为）：执行日 bar 若带真实存储带，直接沿用 `stored_unverified` 而不校验带宽与携带状态是否一致（主板携带 normal 却配 ±5% 存储、或携带 ST 却配 ±10%）；可视为矛盾阻断或至少记入证据。
- P2-3：`fill_band_origins` 为新增报告字段（严格场景亦含），历史 `audit_sha256` 不可与之直接比对；仓内无硬编码摘要，但跨运行比较需按字段集对齐。
- 复核建议的统计量：主板 `provisional_normal` 成交中 open 涨幅 ≥ +5% 的笔数（真实为 ST 时不可成交的上界）。本时段无 provisional 成交，待有提级的时段再补。

## 9. 复现命令

```bash
cd backend
uv sync --extra dev --extra data      # 研究脚本需要 data extra（pandas）；缺 pandas 时 DuckDB Python UDF 慢约百倍
.venv/Scripts/python.exe -B -m scripts.research.compare_stock_risk_filters --period recent --selection-policy training_ic_v1 --gate-fallback exit
.venv/Scripts/python.exe -m pytest -q --basetemp=.pytest_tmp/ci tests/test_stock_status_tiered.py tests/test_stock_status_audit.py tests/test_stock_status_lineage.py
```
