---
doc_type: decision
status: current
as_of: 2026-12-17
note: >-
  P6 自动交易执行链路第一步：风险熔断（kill switch）。盘点模拟盘现状后确认
  风控→审批→执行→权益→台账链路已完备，唯一明确缺失的安全件是全局熔断；
  本决定定义熔断模型、服务、接入点与验收，其余 P6 件（BrokerAdapter 扩展、
  拆单、真实券商适配）按依赖顺序保留。
---
# 自动交易执行：风险熔断（kill switch）

对应[量化维度补全计划](../plans/20261217-1454-quant-dimension-expansion-plan.md) P6 的「风险熔断」子项，
以及[研究监控与交易执行边界](../research/20261217-1630-research-monitoring-and-execution-boundaries.md)
确立的「真实订单默认关闭、熔断解除须人工确认」边界。

## 现状盘点（实施前核对）

模拟盘全链路已存在且带幂等与哈希审计，非从零开始：

- 风控：`PortfolioRiskService.check_plan` → `PreTradeRiskEngine` → `risk.risk_check` + `risk.risk_check_order`
  （逐规则结果、行业/个股权重、ADV、服务端哈希与幂等键）。
- 审批：`PaperExecutionApprovalService.create` → `trade.paper_execution_approval`
  （`pending → consumed | expired | revoked`，TTL 5 分钟，创建/撤销独立幂等键）。
- 执行：`PaperExecutionService.execute` → `trade.paper_execution_batch` + `paper_order` + `paper_fill` + `paper_position`
  （确定性全量成交、先卖后买、T+1 可卖性、涨跌停/停牌/ST 可交易性、账户状态前后哈希、并发冲突重试）。
- 权益：`PaperEquitySnapshotService.capture` → `trade.paper_account_equity_snapshot`
  （高水位、回撤、append-only、三类哈希）；台账 `paper_ledger_audit`。
- 抽象：`BrokerAdapter`（当前仅同步 `execute`）+ `PaperBrokerAdapter`。

缺口是**没有全局熔断**：任一环节都无法「一键停止接单」，也没有日亏损自动熔断或持久化的熔断状态。
本决定补这一件。

## 设计

### 模型 `trade.trading_circuit`（单行全局）

单用户单机平台只保留一行 `scope='global'` 的熔断状态，持久化、重启不丢：

- `status`：`armed | halted`；`halt_reason`：`manual | daily_loss_limit`（armed 时为空）。
- `daily_loss_ratio_limit`：日亏损阈值（比例，`(0,1]`），由服务配置，默认 0.02。
- `halted_at / cleared_at / halted_by / cleared_by`：时间与操作人，可审计。
- `halt_idempotency_key / halt_request_hash / clear_idempotency_key / clear_request_hash`：
  熔断与解除各自幂等，重复提交同键回放、异键冲突拒绝。
- 约束：`scope='global'` 唯一；`status`、`halt_reason`、`daily_loss_ratio_limit` 范围 check。

### 服务 `TradingCircuitService`

- `is_halted(db)` / `assert_not_halted(db)`：只读判断，熔断抛 `TradingHalted(reason)`。
- `halt(db, *, reason, actor, idempotency_key)`：置 `halted`，幂等；已熔断时同键回放、异键冲突。
- `clear(db, *, actor, idempotency_key)`：置 `armed`，仅人工解除；幂等。
- `configure(db, *, daily_loss_ratio_limit, actor)`：改写阈值，仅 `armed` 时允许。
- `check_daily_loss(db, *, prior_equity, current_equity)`：单日亏损比例 `1 - current/prior`
  达阈值即 `halt(reason='daily_loss_limit')`，幂等键由日期确定性派生；供日循环在权益快照后调用。

### 接入点

- `PaperExecutionApprovalService.create` 在建审批前 `assert_not_halted` —— 停止接新单。
- `PaperExecutionService.execute` 在成交前 `assert_not_halted` —— 阻断在途单（已过审批的挂起单不成交，
  自然随 TTL 过期，等效「在途撤单」语义）。

真实订单路径复用同一熔断检查；`TRADE_LIVE_ENABLED=false` 默认关闭不变，熔断解除始终人工。

## 验收

- 熔断后新建审批被 `TradingHalted` 拒绝；已建审批在熔断期间执行被拒。
- `halt`/`clear` 幂等：同键重放、异键冲突；`check_daily_loss` 触发后状态持久为 `halted`，重复调用不回写。
- `configure` 在熔断态被拒绝；阈值非法被拒。
- 单行全局约束：并发/重复初始化不产生第二行。
- 新增测试 + 既有 paper 测试全绿，`ruff` 通过。

## 保留项（本决定不实现，按依赖顺序）

- `BrokerAdapter` 扩展（撤单/查询持仓/查询资金/成交回报订阅）——真实券商适配前不需要，先预留接口。
- 执行算法拆单、TWAP/VWAP——二期；与 P4 参与率参数联动。
- QMT/miniQMT、PTrade、easytrader 实盘适配——真实订单默认关闭，另行评审。
