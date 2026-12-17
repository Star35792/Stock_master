---
doc_type: decision
status: partially_superseded
as_of: 2026-11-30
superseded_by:
  - plans/20261217-1454-quant-dimension-expansion-plan.md
note: >-
  接入同花顺投资账本 MCP，把用户自己的记账账本流水同步进本机持仓账本。
  不连券商、不下单；只读的是用户手工记的账本，不是券商账户。
  2026-12-17 项目级券商边界更新，本账本接口继续只读且无交易权限。
---
# 决策：同花顺投资账本 MCP 接入与持仓同步口径

- 日期：2026-11-30
- 决策级别：T2（持仓管理口径 + 数据契约 + schema）
- 决策者：用户（选择「流水重放权威 + 快照校验」与「写入 position_trade」）

## 背景与触发原因

用户要求「把 https://tzzb.10jqka.com.cn/mcp 接进后端，跟踪我的持仓」。该端点是
同花顺投资账本开放的远程 MCP（OAuth 2.1 + PKCE + 动态客户端注册），提供 15 个
只读工具，返回用户**自己手工记账**的账户、资金流水、持仓、盈亏与清仓记录。

## 实测数据面（决定口径的证据，2026-11-30 21:19 同步后）

三个股票账户（182616609 / 178638008 / 194268579），无两融、无基金账户。同日
147 笔流水（买入 79、卖出 67、转入 1），账本历史起点 2026-06-25。

| 端点 | 返回 | 结论 |
| --- | --- | --- |
| `queryStockPosition` | 三账户 `holdings: []`、`totalMarketValue=0`、`availableFunds=54939.91` | **持仓为空，不可作唯一事实源** |
| `queryMoneyHistory` | 147 笔买卖流水，逐账户可归因 | **可重放，且与当日盈亏完全吻合** |
| `queryDayProfitSummary` | 6 只标的当日盈亏 | 全部落在重放结果内，唯一多出的 `131800` 是国债逆回购（本无当日盈亏） |
| `queryPnlSummary` | 单账户返回全 0，多账户有值 | 聚合口径不稳定，不入账 |

流水重放（把「转入」按只增数量计）得到 7 只持仓、**无任何负净额**：002747 埃斯顿
300、131800 R-003 130、158041 创业板算力ETF 7200、159957 创业板ETF华夏 4000、
562820 集成电路 31900、601728 中国电信 400、601916 浙商银行 3200。

## 决策

1. **权威口径 = 资金流水重放**（`queryMoneyHistory` → `position_trade` → `replay_ledger`）。
   `queryStockPosition` 只写 `position_source_snapshot` 做交叉校验，**为空或冲突时告警，
   不覆盖重放结果**。
2. **写入方式 = 同一个 ledger 契约，独立托管账本**。同步绑定一个 `external_key='ths_ledger'`
   的账本：优先复用已绑定账本；本机只有一个空手工账本时把它升级为托管账本；否则新建。
   **已有手工流水的账本一律拒绝绑定**（409），同步不会覆盖用户手记。
3. **`transfer_in` 语义**：账本「转入」是份额折算或转托管流入，**只增加数量、不加成本**
   （总成本不变，每股成本被摊薄）。当成零成本买入会把总成本凭空抬高；
   159516 的实测案例（买 4100 + 转入 4100 → 卖 8200）就是这条路径。
4. **原始响应留痕**：`raw.import_batch`（数据集 `money_history` / `stock_position`）+
   `raw.vendor_snapshot`（按 `(source, dataset, snapshot_date, row_hash)` 幂等）。
5. **幂等键**：`ths:{account_id}:{sha256(日期/方向/代码/数量/价格/金额/费用/备注)[:40]}`
   + 同日同要素出现序号；写入走 `idempotency_key` 唯一索引，重复同步不产生重复流水。
6. **失败语义**：账本同步并入 `daily_loop`，失败降级为 `partial` 并写 reason code
   `THS_LEDGER_SYNC_DEGRADED`；「本地没令牌」记为 `not_authorized` 并**不降级**整轮。
7. **存储边界不变**：不动 DuckDB 主库表域；positions.db 只新增来源字段与快照表。

## 边界说明（相对 2026-10-23 ADR 的受控修订）

原 ADR 写「不引入真实账户只读适配器」，指的是**券商账户**。本次接入的是用户在
同花顺投资账本里**手工记录**的账本（App 端手动记账/同步后上传），不提供委托通道、
不返回券商实时回报、不产生订单。项目边界（不连券商、不做实盘、不发单）**没有变化**；
变化的只是「人工记账」多了一个输入通道。

## 影响

- 新增：`app/data_sources/mcp_client.py`（标准库实现的 MCP Streamable HTTP + OAuth 2.1）、
  `app/data_sources/ths_ledger.py`、`app/services/ths_ledger_sync.py`、
  `scripts/ingest/ths_ledger_auth.py`（一次性交互授权 + 工具面探查）。
- schema：`position_book` 加 `source_name`/`external_key`/`last_synced_at`；
  `position_trade` 加 `source_name`/`security_name`，`side` 放开 `transfer_in`、
  `price_quants >= 0`；新增 `position_source_snapshot`。SQLite 侧由
  `apply_positions_schema_compatibility()` 幂等升级（重建交易表前校验行数）。
- API：`POST /api/v1/position-books/{book_id}/sync-ths-ledger`；错误映射
  401（授权失效）/502（MCP 失败）/409（账本冲突、写锁被占）。
- 前端：持仓页新增「同步同花顺账本」按钮、来源徽标、最后同步时间与校验告警列表。
- 配置：`THS_LEDGER_MCP_URL` / `THS_LEDGER_TOKEN_PATH` / `THS_LEDGER_TIMEOUT_SECONDS` /
  `THS_LEDGER_HISTORY_START` / `THS_LEDGER_SYNC_IN_DAILY_LOOP`。
- 测试：`tests/test_ths_ledger_sync.py`（19 项）+ `tests/test_daily_loop.py` 的降级用例。
- 同步：`aiDoc/modules/schema-plan.md` positions 域；本文件；`aiDoc/20261115-1649-doc-status-index.md` 重新生成。

## T2 评审记录

由主代理自查完成，**未做独立角色复核**（单会话内无独立复核条件），如实标明。

**风险等级**：中。影响真实持仓展示与 `get_holdings` 估值链路，但不动主库表域、不产生订单。

**已关闭的 P0**

1. 同步覆盖用户手工账本 —— `resolve_book` 对已有手工流水的账本直接 409，需显式另建账本。
2. 手工期初流水与同步流水重复计入 —— 同步固定落在独立托管账本 + 幂等键唯一索引。
3. 转入/份额折算被当作零成本买入，抬高总成本 —— `transfer_in` 只加数量，并有单测锁定。
4. 持仓接口为空被当成真空仓 —— 记为 `empty` 并写 warning，`replayed_positions` 仍以流水为准。
5. SQLite CHECK 变更可能丢行 —— 重建前统计行数，拷贝不一致即中止；重建后按 ORM 补回索引。

**已知 P1（记录在案）**

- ETF 与国债逆回购不在 `market.security`、`market.daily_bar` 也无行情，三只 ETF 与
  `131800` 只能按成本估值并标 `price_stale`；名称来自流水 `security_name` 兜底。
- `THS_LEDGER_HISTORY_START` 之前建立的持仓无法重放；若真实存在会表现为负持仓告警，
  届时需要把起点前移后重同步。
- OAuth 令牌以明文 JSON 存放在 `backend/data/`（已 gitignore），未做系统级加密。
- 快照交叉校验目前只有单向（`queryDayProfitSummary`），因为 `queryStockPosition` 返回空。

## 验证结果

- `ruff check` 全绿；`pytest tests/test_ths_ledger_sync.py` 19 项通过；
  `tests/test_daily_loop*.py`、`tests/test_position*.py`、`tests/test_job_log.py` 全部通过。
- 真实同步两次：首次插入 147 笔、第二次插入 0 / 重复 147 笔（幂等成立）；
  持仓 7 只、总权益 113650.37（现金 54940.03 + 持仓 58710.34）；任务 `partial`
  且 reason 仅为「快照为空」，与实测一致。
