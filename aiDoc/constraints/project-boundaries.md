# 项目边界（硬约束）

> 本文件与根 [`AGENTS.md`](../../AGENTS.md) 共同构成项目级 AI 协作规则真源，承载完整条款；根文件只保留红线摘要与指针。触碰项目定位、存储事实源、工作目录或外部参考时必读。

- Stock Master 是 Python 3.13 + FastAPI 的单机单用户个人量化平台，目标是**像实盘一样的全自动交易能力**：选股研究、组合构建、订单执行、对账与风险熔断构成完整链路。默认运行形态是本地模拟盘全链路；券商实盘接入通过适配层（如 QMT/miniQMT、恒生 PTrade、easytrader）作为可选扩展，真实订单默认关闭，需显式开关与人工确认（2026-12-17 用户确认：原「不接实盘」是券商接口可得性问题而非意愿问题，边界解除）。
- `trade` 域表示本地模拟推演账户与券商适配层的统一抽象：模拟撮合与实盘适配走同一条订单状态机代码路径；订单幂等状态机、券商回报对账、kill switch 属于本项目建设范围，但真实账户相关实现默认关闭、与研究产物强制分区。
- 存储事实源（四个库都在 `backend/data/` 下）：主库 `backend/data/stock_master.duckdb` 承载业务控制面、事务事实与温层 release 链；研究库 `backend/data/research.duckdb` 承载 strategy 回测产物；人工记录的真实持仓账本 `backend/data/positions.db` 与智能体状态库 `backend/data/agent.db` 使用 SQLite。智能体状态库只保存会话、计划、确认检查点和用户明确保存的长期记忆；业务任务结果以原任务审计和研究产物为准，只保留有界摘要与来源 ID，不复制整份行情历史、持仓流水或研究产物作为另一事实源。大体量列式历史落本地 Parquet 温层。除此之外不引入 PostgreSQL、MinIO 或 Redis。
- 后端应用、数据维护和研究脚本必须以 `backend/` 为工作目录。库路径、`data_lake_root` 与 `.env` 按当前工作目录解析；从仓库根运行后端代码会静默另建一份空库、另一把写锁并跳过 `backend/.env`。仓库级 `scripts/ci_check.py` 会自行设置各步骤的工作目录，可从仓库根调用；前端命令按 `../../frontend/AGENTS.md` 执行。
- 阶段状态与近期优先级以 [`../plans/roadmap.md`](../plans/roadmap.md) 为准。保持可信数据中心规则，不把项目实现为依赖单一 AKShare、Tushare 或网页接口的数据脚本。

## 历史模板与外部参考隔离

- 凡是描述 Go、Gin、GVA、gin-vue-admin、`server/`、`web/`、`enter.go` 的内容，不作为当前 Stock Master 实现规范，除非文档明确说明它只是历史参考。
- 未纳入版本管理的顶层目录（如 `OSkhQuant-main/`、`同花顺数据来源参考/`）是外部下载参考，不是本项目实现规范；`libs/hithink_sdk/` 是上游 SDK 副本，其文档口径不代表本仓库实现。外部参考中有价值的数据协议须整理为 `backend/app/data_sources/` 下的原生实现，不保留外部目录依赖。
