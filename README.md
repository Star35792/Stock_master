# Stock Master

本地 A 股和 ETF 量化工作台，支持行情、选股、回测、人工持仓账本和模拟调仓。目标是从研究到执行、对账与风险熔断的全自动链路，默认使用本地模拟盘。当前版本只执行模拟订单。[P6 交易执行计划](aiDoc/plans/20261217-1454-quant-dimension-expansion-plan.md)预留可选券商适配，真实订单默认关闭，需显式启用并逐单人工确认。

## 快速启动

准备 Python 3.13、uv 和 Bun。Bun 版本见 [frontend/.bun-version](frontend/.bun-version)。

1. 在仓库根目录安装后端依赖。首次使用时，把配置模板复制为 `backend/.env`。[配置模板](backend/.env.example)

   ```sh
   uv sync --locked --project backend --extra dev --extra data
   ```

2. 从仓库根目录开一个终端启动后端。请在 `backend/` 下运行，并保持单 worker。

   ```sh
   cd backend
   uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
   ```

3. 从仓库根目录开另一个终端启动前端。

   ```sh
   cd frontend
   bun install --frozen-lockfile
   bun run dev
   ```

启动后打开[工作台](http://127.0.0.1:5173/overview)或[后端健康检查](http://127.0.0.1:8000/health)。新库需要先导入数据才会显示行情。使用同花顺自动同步时，在 `backend/.env` 配置 `HITHINK_FINANCE_API_KEY`。

## 大表存储

因子值和证券状态历史可用 ZSTD 压缩的 Parquet 保存。查询仍用原表名，新增记录先写入主库。已迁移的 `backend/data/stock_master.duckdb` 与 `backend/data/control_parquet/` 必须一起保留。移动项目路径前先回迁。

在 `backend/` 停止服务和读写任务后运行 `uv run python -m scripts.maintenance.parquet_control_plane` 预检。加 `--apply` 执行首次迁移或合并后续增量，加 `--restore --apply` 恢复原生表。[校验与恢复流程](aiDoc/relations/trusted-daily-data-center.md#控制面大表归档)

## 常用入口

- 价值投资选股可调用 `POST /api/v1/strategy-research/value-investing/screen`。响应的 `growth_path_count` 统计成长达标且 ROE 偏低或缺失的候选，`growth_path_audit` 分列证据阻断、仅因 PE 超限排除、实际新增达标及治理后入围数。在 `backend/` 运行 `uv run python -m scripts.research.screen_value_investing --audit-only --as-of 2026-12-10` 可用已登记策略只读复查。[口径和限制](aiDoc/research/20261217-1022-value-investing-growth-audit.md)
- 复核近期盈利变化时，在 `backend/` 运行 `uv run python -m scripts.research.screen_value_investing --audit-only --review-symbol 600686.SH`。可重复传入代码，未入选也可查。接口的 `price_freshness` 显示行情时效，`quarterly_review` 按财报期汇总，个股 `metrics.quarterly_profit` 分开显示累计和单季归母净利同比。[季报复核说明](aiDoc/research/20261217-1430-value-investing-quarterly-review.md)

- 查行情、看缺口或排查同步失败。[行情](http://127.0.0.1:5173/market) · [数据质量](http://127.0.0.1:5173/quality) · [运维](http://127.0.0.1:5173/operations)
- 选股、查回测或管理持仓。[研究](http://127.0.0.1:5173/research) · [回测](http://127.0.0.1:5173/backtests) · [持仓](http://127.0.0.1:5173/positions)
- 在[因子工作区](http://127.0.0.1:5173/factors)确认因子方向后，可多选交易板块，使用资金预设或输入自定义金额，再预检或发起回测。回测详情会显示当次设置。

因子回测 `POST /api/v1/strategy-research/factor-selection/backtests`、同路径的 `/preflight`、`/batch`（每项分别配置）及 `POST /api/v1/strategy-research/rolling-backtests` 接受 `initial_cash`（元，正十进制金额，最多 4 位小数）和可选 `allowed_boards`（非空数组，可选 `sh_main`、`sz_main`、`chinext`、`star`、`bse`）。省略板块字段即不限板块。填写时只保留指定板块内的股票，并要求 `allowed_security_types` 包含 `stock`。

运维日线同步的任务结果 `recheck` 显示目标交易日、实际覆盖日和复查原因。目标日覆盖达到 95% 才闭合。 [同步复查说明](aiDoc/research/20261128-2331-stock-signal-sync-target-recheck.md)

## 智能体会话与可审阅计划

在 `backend/.env` 配置 `DEEPSEEK_API_KEY` 并重启后端，就可以在[聊天助手](http://127.0.0.1:5173/agent)里问「概览最近的数据质量问题」或「查通达信 600519.SH 在 2026-11-10 的日线对账」。

在输入框键入 `/` 可以选择数据质量、因子回测或持仓风险技能。想用同一个问题测试另一组假设，在已保存的提问下点击「从此处分支」，改好草稿再发送。分支继承该提问之前的对话，原计划和任务可通过「返回来源对话」查看。较长的对话会提示本轮使用的上下文范围，早期对话仍可查阅。分支接口为 `POST /api/v1/agent/sessions/{session_id}/fork`，传入公开会话里从零开始的 `message_index`。

「采集腾讯 600519.SH 的报价」会生成采集计划。执行需保留本机 `a-stock-data-main/SKILL.md`，设置 `AGENT_DATA_MAINTENANCE_ENABLED=true` 并重启后端。随后批准计划、运行预检并确认该步骤。结果显示采集时间，报价时点和鲜度未核实。[采集与留痕说明](aiDoc/data/source-ingestion-policy.md)

## 文档与开发

[交互式 API 文档](http://127.0.0.1:8000/docs) · [项目文档](aiDoc/README.md) · [路线图](aiDoc/plans/roadmap.md)

从仓库根目录运行 `uv run --project backend --extra dev python scripts/ci_check.py --scope all` 检查后端和前端。

项目代码采用 [AGPL-3.0-only](LICENSE)。第三方组件和数据依各自条款使用。
