---
doc_type: decision
status: current
as_of: 2026-12-17
note: >-
  P6 交易执行链路收尾三件套：OMS 订单状态机、模拟撮合器、券商适配层。
  与既有 kill switch（20261217-2056）、BrokerAdapter 五接口（20261217-2118）、
  执行算法拆单（20261217-2132）共同构成「像实盘一样自动交易」的完整链路。
  真实订单默认关闭，需显式开关与逐单人工确认。
---
# OMS 订单状态机、模拟撮合器与券商适配层

## 结论

在已有模拟盘基础设施（`PaperExecutionService` 确定性全成交、`BrokerAdapter` 五接口、
`TradingCircuit` 熔断、`slice_order` 拆单）之上补齐三块，使「名单 → 订单 → 撮合 → 对账 →
熔断」具备一条**独立于 V5.3 确定性批次执行**的、带完整订单生命周期的通用路径：

1. **OMS 订单状态机**：六态 `created → submitted → partial_filled → filled / cancelled /
   rejected`，全状态迁移留痕，`client_order_id` 唯一幂等。
2. **模拟撮合器**：用可信日线 bar 做确定性成交判定（限价穿透、涨跌停、停牌、T+1），
   输出 `filled / partial_filled / rejected` 与成交价量。
3. **券商适配层**：`LiveTradingGate` 门禁 + QMT/miniQMT、恒生 PTrade、easytrader 三个
   适配器骨架，真实订单默认关闭、需显式开关与逐单人工确认。

三者共同点是**模拟与实盘走同一条状态机与撮合判定代码路径**：真实券商只是替换适配层，
订单状态机与撮合语义不因 venue 改变。

## 背景

P6 计划第 1/3/6 点要求：订单状态机（幂等、撤单/改单语义明确）、模拟撮合器（涨跌停/停牌/
T+1）、券商适配层接口（QMT/PTrade/easytrader，配置缺失时照常模拟运行）。此前已交付
`BrokerAdapter` 五接口与 `PaperBrokerLedger`，但 `paper_order` 仍是同步 `filled/rejected`
二态、无 `client_order_id`、无部分成交、无迁移留痕；也没有独立于批次执行的通用的、
可被真实券商复用的订单状态机。

本设计**不改造 V5.3 的确定性全成交批次执行**（那是验收口径，含费、含可交易性约束下的一次
原子调仓推演），而是**新增一条通用 OMS 路径**（`trade.trading_order`），模拟盘通过
`SimulatedOrderRouter` 走它，未来实盘通过真实适配器走同一条状态机。

## 一、OMS 订单状态机

### 状态与迁移（纯函数，`app/trade/order_state.py`）

六态：`created` / `submitted` / `partial_filled` / `filled` / `cancelled` / `rejected`。
终态：`filled` / `cancelled` / `rejected`。

| from | to（允许） |
| --- | --- |
| `created` | `submitted`、`cancelled`、`rejected` |
| `submitted` | `partial_filled`、`filled`、`cancelled`、`rejected` |
| `partial_filled` | `partial_filled`（再成交）、`filled`、`cancelled`、`rejected` |
| `filled` / `cancelled` / `rejected` | —（终态，不可迁移） |

`can_transition(from, to)` / `assert_transition(from, to)` 纯函数，非法迁移抛
`OrderStateError`。撤单仅在非终态且未 `filled` 时允许；`rejected` 只在
`created` / `submitted` / `partial_filled` 时允许（`filled` 后不能改判 rejected，
只能通过后续对账挂起）。

### 订单模型（`trade.trading_order`）

通用 OMS 订单，`venue` 强制区分模拟与实盘，是与真实券商共用的订单载体：

- `client_order_id`：唯一幂等键（String 非空 + 唯一索引）。
- `venue`：`paper` / `qmt` / `ptrade` / `easytrader`，check 约束。真实 venue 订单在
  live 门禁关闭时不得创建。
- `account_id`：账户 ID（模拟账户或实盘账户）。
- `symbol` / `side`（`buy`/`sell`）/ `order_type`（`limit`/`market`）/ `limit_price`
  （限价单必填，市价单可空）/ `order_quantity` / `filled_quantity`（默认 0）。
- `status`：六态之一，check 约束。
- `trade_date` / `rejection_reason`。
- 审计：`idempotency_key`、`request_hash`、`code_version`。

check 约束：`filled_quantity` 在 `[0, order_quantity]`；`side`、`order_type`、`venue`、
`status` 各自枚举。

### 迁移留痕（`trade.order_state_transition`）

- `trading_order_id` / `from_status` / `to_status` / `reason` / `transitioned_at` /
  `idempotency_key` / `request_hash`。
- 唯一约束 `(trading_order_id, to_status, idempotency_key)`：同一订单同一目标状态 +
  同一幂等键只落一条，重复提交重放而非双写。

### 服务（`app/services/order_state_machine.py`）

- `create_order`：幂等（`client_order_id` 已存在则重放，不同请求哈希则报冲突）。
- `transition(order_id, to_status, reason, idempotency_key)`：校验迁移合法、留痕、
  更新订单 `status`；幂等重放。
- `submit` / `cancel` / `reject`：迁移的语义化封装。

## 二、模拟撮合器（`app/trade/simulated_matching.py`）

纯函数 `match_order(order, bar, ...) -> MatchResult`，确定性、可审计：

1. 无 bar → `rejected`（`no_market_data`，fail-closed）。
2. `is_suspended` → `rejected`（`suspended`）。
3. 买入且开盘触及涨停（复用 `AShareTradabilityPolicy`）→ `rejected`（`buy_limit_up_blocked`）。
4. 卖出且开盘触及跌停 → `rejected`（`sell_limit_down_blocked`）。
5. 限价穿透：买入 `limit_price < open` → `rejected`（`limit_price_not_reached`）；
   卖出 `limit_price > open` → `rejected`。
6. 成交价 = 开盘价（限价改善到开盘价：买入 `limit_price >= open` 以 `open` 成交，
   卖出 `limit_price <= open` 以 `open` 成交）。
7. 数量约束：若调用方传入 `max_fill_quantity`（T+1 可卖量或参与率/流动性上限）且
   `order.quantity > max_fill_quantity`，则 `fill_quantity = max_fill_quantity`、
   `status = partial_filled`；`max_fill_quantity <= 0` 时卖出不可成交（`insufficient_available`）。

T+1 语义由调用方（订单路由）注入 `max_fill_quantity`，撮合器本身不依赖账户持仓上下文，
保持纯函数可独立测试。成交价、成交量的口径与 `PaperExecutionService` 的可交易性判断
（`AShareTradabilityPolicy`）一致，避免研究/模拟口径漂移。

## 三、券商适配层（`app/trade/adapters/`）

### 门禁（`live_gate.py`）

`LiveTradingGate` 是所有真实券商写操作的唯一入口，读 `settings.trade_live_enabled`
（默认 `False`）：

- `assert_live_enabled()`：`trade_live_enabled` 为假时抛 `LiveTradingDisabled`，
  任何真实写操作无法执行。
- `assert_confirmed(confirmation)`：真实订单逐单人工确认——要求显式确认短语匹配，
  缺失或不匹配抛 `LiveTradingNotConfirmed`。

三处人工确认（P6 安全默认）：适配器加载、首笔真实订单、熔断解除。本切片实现前两处
（加载时 `assert_live_enabled`，下单时 `assert_confirmed`）；熔断解除沿用
`TradingCircuitService.clear`（已有 `cleared_by` 审计，无需新机制）。

### 适配器骨架

`base.py` 定义 `LiveBrokerAdapter`（实现 `BrokerAdapter` 五接口 + 惰性连接 + 门禁）；
`qmt.py` / `ptrade.py` / `easytrader.py` 各实现一个子类，惰性导入对应 SDK
（`xtquant` / PTrade 终端 / `easytrader`），SDK 缺失时抛 `LiveBrokerUnavailable`
（明确失败，不静默降级为模拟成交）。适配器构造不触发 SDK 导入，`execute` 前先过门禁
再惰性连接。

`__init__.py` 提供 `build_live_adapter(venue, ...)`：`venue` 非法或 live 未启用时拒绝；
配置缺失时系统照常以模拟模式运行（P6 要求）。

## 保留项（本期不做）

- **TWAP/VWAP 二期**：切片引入日内时间轴，需分钟/tick 数据，超出日线链路范围。
- **真实券商 SDK 实连**：`xtquant` / PTrade / easytrader 的 SDK 在本机不可用，本切片只交付
  骨架与门禁；实连、凭证管理、回报订阅与对账由后续单独 T2 评审。
- **改单语义**：P6 提到「撤单与改单」，本期实现撤单；改单（cancel-replace）留待状态机
  在真实券商回报下验证后再加，避免在同步模拟撮合下造出无意义的 resting order。
- **券商回报对账**：P6 第 4 点，需真实券商回报数据，本期不做。

## 验收

- 状态机非法迁移（`filled → cancelled` 等）被拒；迁移留痕幂等（重复提交不双写）。
- `client_order_id` 重复提交重放同结果，不同请求哈希报冲突。
- 撮合器确定性：同输入同输出；涨停买 / 跌停卖 / 停牌 / 限价不达 均 `rejected`；
  数量上限产生 `partial_filled`。
- 模拟订单路由端到端：`created → submitted → filled/rejected`，接熔断（熔断时拒绝）。
- 适配层：live 默认关闭时 `execute` 抛 `LiveTradingDisabled`；`build_live_adapter`
  对非法 venue 拒绝；SDK 缺失抛 `LiveBrokerUnavailable`。
