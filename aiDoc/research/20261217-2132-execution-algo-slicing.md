---
doc_type: decision
status: current
as_of: 2026-12-17
---

# 执行算法拆单（限价单 + 按参与率上限切片）

## 触发原因

P6 计划第 2 点（`aiDoc/plans/20261217-1454-quant-dimension-expansion-plan.md`）要求执行算法
「先限价单 + 简单拆单（按成交额参与率上限切片），TWAP/VWAP 作为二期；与 P4 成本模型联动，
参与率上限共享同一参数」。现状执行链路（`app/services/paper_execution.py::_preflight`）是
「一风险单 = 一 Broker 单」的确定性同步全成交，没有切片概念，也无从控制单笔成交额对
全天成交额的参与率。本决策交付切片计划纯函数，把父单拆成若干限价子单，使每个子单成交额
不超过「该股当日成交额 × 参与率上限」，为 OMS 状态机与模拟撮合器（P6 第 1、3 点）铺路。

## 项目现状

- P4 成本模型在 `app/services/backtest_diagnostics.py`：冲击成本 `impact_rate(p) = IMPACT_RATE
  × sqrt(p)`，`IMPACT_RATE = 0.01`（1% 参与率对应 10bp）；`DEFAULT_PARTICIPATION = 0.01`；
  参与率口径 = `gross_reference / full_day_amount`（`cost_scenarios` 的
  `participation_basis: gross_reference_over_full_day_amount`）。
- 执行日成交额证据已就绪：`DailyBarRepository.list_by_symbols_on_date(adjust_type="none")`
  返回的 `DailyBar.amount`（`Numeric(24,4)`）即该股当日全天成交额，`paper_execution` 已持有
  `execution_day_bars`（`{symbol: bar}`）。
- 现状订单为同步全成交，`paper_order` / `paper_fill` 无「切片 / 部分成交」字段；OMS 状态机
  （P6 第 1 点）尚未落地。

## 决策

### 1. 模块与命名

新增 `app/services/execution_algo.py`（service 层，与 P4 成本模型同层），`slice_order` 为纯函数，
不接 DB、不碰会话。放 service 层而非 `app/trade` 的理由：需直接复用 P4 的 `DEFAULT_PARTICIPATION`
与 `impact_rate` 实现「共享同一参数」，避免 `app/trade → app/services` 反向依赖。

### 2. 切片算法（满额切）

给定父单 `(symbol, side, quantity, reference_price)`、该股当日成交额 `market_amount`、参与率上限
`cap`（默认 `DEFAULT_PARTICIPATION_CAP = DEFAULT_PARTICIPATION = 0.01`）：

1. `max_slice_notional = market_amount × cap`；`max_slice_quantity = floor(max_slice_notional
   / reference_price)`（每片最多股数，向下取整保证不超上限）。
2. `slice_count = ceil(quantity / max_slice_quantity)`；前 `slice_count-1` 片各 `max_slice_quantity`
   股，末片取剩余（扫尾）。
3. 每片是一个 `ChildSlice(index, symbol, side, quantity, reference_price, trade_date)`，
   限价 = 父单 `reference_price`（限价单）。

性质（测试断言）：数量守恒 `Σ slice.quantity == quantity`；每片成交额
`slice.notional ≤ max_slice_notional`；切片数最小化（每片尽量满额）。

### 3. fail-closed 边界

- `market_amount <= 0` → 报错（无成交额证据无法计算参与率，符合可信数据 fail-closed）。
- `max_slice_quantity <= 0`（单股 notional 即超 `market_amount × cap`）→ 报错：无法在参与率
  上限内成交，不降级为超限下单。
- `side ∉ {buy, sell}`、`quantity ≤ 0`、`reference_price ≤ 0`、`cap ∉ (0,1]` → 报错。

### 4. 与 P4 成本模型联动

`SlicePlan` 提供只读口径方法：

- `participation_rates()`：每片参与率 = 片成交额 / 当日成交额。
- `peak_participation`：切片后峰值参与率（≤ cap，因为每片 notional ≤ max_slice_notional）。
- `estimated_impact()`：`Σ slice.notional × impact_rate(slice_participation)`，与 P4
  `cost_scenarios` 的 `impact` 同式，量化切片后的冲击成本上界。

联动价值：`impact_rate` 是凹函数，切片使每片参与率下降，`estimated_impact` 低于「单笔全量」的
冲击成本；cap 即「参与率上限」这一共享参数，保证每片冲击成本 ≤ `impact_rate(cap)`。

## 风险与保留项

- **本阶段不接入 `paper_execution`**：现有执行是确定性同步全成交，接入切片需 OMS 状态机
  （`partial_filled` 等）与模拟撮合器（P6 第 1、3 点）先行，避免改变当前成交语义与审计口径。
  接入点预留：`execution_day_bars[symbol].amount` → `slice_order(market_amount=...)`。
- **TWAP/VWAP 二期**：本阶段切片无日内时间轴（等价于「按参与率上限的静态均额切」）；二期
  引入分时分布与量价参考。
- **不新增表 / 不改 schema**：切片计划是纯计算产物，不落库。

## 验收

1. `slice_order` 纯函数 + `ChildSlice`/`SlicePlan` + 联动方法，`ruff` 全绿。
2. 测试覆盖：数量守恒、每片 ≤ 上限、切片数最小化、单笔不拆、单股超限报错、缺成交额报错、
   非法 cap 报错、峰值参与率 ≤ cap、`estimated_impact` 与 P4 同式。
3. 现有 paper/risk 测试与文档状态索引 `--check` 不回归。
