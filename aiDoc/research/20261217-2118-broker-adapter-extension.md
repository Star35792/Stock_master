---
doc_type: decision
status: current
as_of: 2026-12-17
---

# BrokerAdapter 接口扩展（下单/撤单/查询持仓/查询资金/成交回报订阅）

## 触发原因

P6 计划第 6 点（`aiDoc/plans/20261217-1454-quant-dimension-expansion-plan.md`）要求券商适配层
`BrokerAdapter` 抽象覆盖五类能力：**下单 / 撤单 / 查询持仓 / 查询资金 / 成交回报订阅**。现状协议
（`app/trade/broker.py`）只有 `execute`（下单）一个方法，`PaperBrokerAdapter` 也只实现撮合，其余
四类接口缺失。本决策补齐该抽象，并让模拟实现如实回答这四类查询，为 QMT/miniQMT、恒生 PTrade、
easytrader 实盘适配预留契约。

## 项目现状

- `BrokerAdapter` 是 `typing.Protocol`，仅声明 `execute(order) -> BrokerFill`。
- `PaperBrokerAdapter.execute` 是**纯撮合**：只算滑点、费用、可成交性（涨跌停/停牌），不碰数据库，
  不维护券商侧账本。账本更新由 service 层通过 `PaperTradingRepository` 落 `paper_account` /
  `paper_position` / `paper_order` / `paper_fill`。
- 模拟盘订单是**确定性同步全成交**（`deterministic_full_fill_paper_execution`），不存在「已提交未成交」
  的挂单状态；订单状态目前只有 `pending`（审批后未执行）、`filled`、`rejected` 与幂等回放态。
- 现有 `PaperBrokerAdapter` 构造均为关键字参数（`commission_rate` / `slippage_bps` / `fee_model` /
  `tradability_policy`），调用点 3 处（`paper_approval`、`paper_execution`、`paper_trading`），测试 4 处。

## 决策

### 1. 协议与数据类（`app/trade/broker.py`）

新增冻结数据类：

- `BrokerPosition(symbol, quantity, available_quantity, average_cost)`：持仓快照。`available_quantity`
  承载 T+1 可卖数量语义，模拟盘恒等于 `quantity`，实盘由券商回报真实可卖数。
- `BrokerCash(balance, available_balance)`：资金快照，模拟盘二者相等（无冻结）。
- `BrokerOrderSnapshot(order_id, symbol, side, quantity, filled_quantity, status, trade_date)`：
  订单状态快照，供撤单判定。
- `BrokerCancelRequest(order_id, symbol, trade_date, reason=None)`、`BrokerCancelResult(order_id,
  status, message)`：撤单请求/结果，`status ∈ {cancelled, already_filled, not_found,
  not_cancellable}`。

`BrokerAdapter` 协议扩展为五方法（`execute` 保留原签名）：

- `execute(order) -> BrokerFill`
- `cancel(request) -> BrokerCancelResult`
- `get_positions() -> list[BrokerPosition]`
- `get_cash() -> BrokerCash`
- `subscribe_fills(callback: FillCallback) -> None`

协议方法**不携带 `Session`**——实盘适配器（QMT/PTrade）靠连接自持状态、无 DB。模拟盘需要 DB 读账本，
故另设 `BrokerLedger` 协议作「模拟券商状态后端」抽象，由 service 层绑定 DB 实现：

- `BrokerLedger.load_cash() -> BrokerCash`
- `BrokerLedger.load_positions() -> list[BrokerPosition]`
- `BrokerLedger.load_order_state(order_id) -> BrokerOrderSnapshot | None`

### 2. PaperBrokerAdapter 的模拟语义

- `execute` / `execute_with_tradability` 保留；成功成交后**同步触发**已注册的 `subscribe_fills`
  回调（模拟「成交回报」的同步推送；实盘为异步推送）。
- `cancel`：经 `ledger.load_order_state` 查单——`None` → `not_found`；`filled` → `already_filled`；
  `cancelled` → `cancelled`（幂等）；其余 → `not_cancellable`（模拟盘同步全成交，无挂单可撤）。
- `get_positions` / `get_cash`：委托 `ledger`；未注入 ledger 时抛 `BrokerLedgerNotConfigured`（明确、
  可测试的失败，而非静默返回空）。构造新增可选 `ledger: BrokerLedger | None = None`，不破坏现有调用点。

### 3. PaperBrokerLedger 实现（`app/services/paper_broker_ledger.py`）

`BrokerLedger` 协议放 `app/trade/broker.py`（抽象层）；实现放 service 层，避免 `app/trade` 反向依赖
`app/repositories`。`PaperBrokerLedger` 构造绑定 `(db, account_id, repository)`，读
`paper_account` / `paper_position` / `paper_order` 翻译成协议快照。为此 `PaperTradingRepository`
新增两个只读方法：`get_order(db, order_id)` 与 `filled_quantity_for_order(db, order_id)`。

### 4. 命名

计划书写作 `SimulatedBrokerAdapter`，本项目既成实现名为 `PaperBrokerAdapter`。**保留现有命名**，
不引入别名（避免两个名字并存造成混淆）；本决策文档即命名演进的口径依据。

## 风险与保留项

- **实盘适配尚未实现**：本决策只落地抽象契约 + 模拟实现，不接任何真实券商。真实订单默认关闭
  （`TRADE_LIVE_ENABLED=false`），真实订单与模拟订单在存储与 API 上强制分区，仍属后续 T2 评审范围。
- **执行算法拆单 / TWAP / VWAP** 与 P4 参与率参数联动，属 P6 第 2 点，本决策不展开。
- **OMS 订单状态机**（`client_order_id` 幂等键、created→submitted→…全状态迁移）属 P6 第 1 点，本决策
  不新增 `paper_order` 字段；`cancel` 的 `order_id` 在模拟盘映射为 `paper_order.id`。

## 验收

1. `BrokerAdapter` 协议五方法齐全，`PaperBrokerAdapter` 全部实现；`ruff` 全绿。
2. 测试覆盖：撤单四态（`not_found` / `already_filled` / `cancelled` 幂等 / `not_cancellable`）、
   查询持仓、查询资金、成交回报订阅回调触发、ledger 未配置抛异常、`get_positions`/`get_cash`
   经 `PaperBrokerLedger` 读库正确。
3. 现有 `paper_*` 测试与全量 pytest 不回归；文档状态索引 `--check` 通过。
