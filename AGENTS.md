# Stock Master · AI 协作规则

本文件与 [`aiDoc/constraints/`](aiDoc/constraints/) 共同构成项目级 AI 协作规则唯一真源（采用 AGENTS.md 开放格式 https://agents.md 的分层嵌套约定）。本文件只保留跨模块红线、读取顺序与约束层路由，完整条款在约束分篇；模块 `AGENTS.md` 只补充本模块规则，`AGENT.MD` 仅作旧路径兼容入口。工具配置、会话记忆和专项 Skill 不构成第二份项目规则，新增工具适配文件只引用本文件，不复制规则正文。

## 作用域与读取顺序

1. 先读本文件，再读编辑目标所在目录链上的 `AGENTS.md`（`backend/`、`frontend/`、`scripts/`、`libs/`）。模块规则补充本文件；同一事项冲突时以本文件的跨模块约束为准。
2. 再读 [`aiDoc/README.md`](aiDoc/README.md) 的入口索引；按任务只打开下方路由表对应的约束分篇与直接相关的 `aiDoc/` 文档。不要为普通改动全量重读文档、测试或源码；优先 `rg` 定位，再读入口文件和受影响文件。
3. 用户当前的明确指令优先于本文件中的所有规则。

## 跨模块红线

- **定位**：Python 3.13 + FastAPI 单机单用户个人量化平台，覆盖选股研究、组合构建、订单执行、对账与风险熔断；默认本地模拟盘全链路，券商实盘为可选适配层，真实订单默认关闭、需显式开关与人工确认。
- **事实源**：四库均在 `backend/data/`——`stock_master.duckdb`（控制面/事务/温层 release）、`research.duckdb`（回测产物）、`positions.db`（人工真实持仓账本）、`agent.db`（智能体状态，只留有界摘要与来源 ID，不复制行情/流水/研究产物）；大体量列式历史落本地 Parquet 温层。不引入 PostgreSQL、MinIO 或 Redis。
- **工作目录**：后端应用、数据维护与研究脚本必须以 `backend/` 为工作目录，否则会静默另建空库、另开写锁并跳过 `backend/.env`。
- **分层与数据链**：依赖方向 `api / scripts / scheduler → services → repositories → models / database`；外部数据先入 `raw` 留痕，`market` 是唯一可信消费层，策略与回测不得直读外部接口或 `raw`；核心价格/金额/比率用定点类型，不得用浮点。
- **研究门槛**：研究产物默认 `research_only: true`，晋级必须运行 `scripts/research_qualification_gate.py` 默认 fail-closed 模式全项通过；不得调低阈值、跳过检查或伪造证据。门槛不替代 PIT、可交易性、T2 评审与交易授权。
- **存储容量**：每项必要事实只保留一份权威数据；不自动建全库备份或长期 `.backup-*`；清理前核对 active 指针、父链、引用与校验值，不凭文件名/时间/体积删除。
- **验证入口**：从仓库根运行 `uv run --project backend python scripts/ci_check.py --scope all`（可选 `backend`/`frontend`）；Windows 不用裸 `python`；改公共门须同步 `backend/tests/test_ci_check_runner.py`。
- **协作与提交**：非平凡任务按影响范围 T0/T1/T2 分级，T2 与项目级 AI 规则变更必做现状评审与触发式独立复核；`git commit` 前检查 staged diff 并重新判级，关闭 P0，AI 提交标题/正文默认中文、不用英文类型前缀。

## 约束层路由（触碰对应边界时必读）

| 任务边界 | 必读分篇 |
| --- | --- |
| 项目边界、四库事实源、工作目录、外部参考隔离 | [项目边界](aiDoc/constraints/project-boundaries.md) |
| 分层架构、数据中心、存储容量、代码风格、验证入口 | [工程规则](aiDoc/constraints/engineering.md) |
| 研究资格门槛、策略优化验收、金融协作角色与交易逻辑 | [研究、协作与交易](aiDoc/constraints/research-and-trading.md) |
| 决策评审与提交、文档同步门槛 | [评审与提交](aiDoc/constraints/review-and-submission.md) |
| 文档维护、上下文预算、命名与索引 | [文档维护](aiDoc/constraints/document-maintenance.md) |

### 量化策略优化验收

完整验收条款见[研究、协作与交易](aiDoc/constraints/research-and-trading.md#量化策略优化验收)：按[用户现行费表](aiDoc/memory/long-term.md#稳定事实)预登记对照，选股/持仓拆开验证，收益与风险同时改善，按证据迭代，不达门槛不切换默认策略或下单。

## 文档维护

- 每份 Markdown ≤ **500 行 / 50 KB**（硬上限）；living docs 达 25 KB 或 300 行启动拆分评估，达 35 KB 必须拆分为无时间戳分篇，主文件保留外部引用锚点、摘要与分篇链接。
- 常驻上下文预算由 `backend/tests/test_context_budget.py` 锁定：本文件 ≤ 8 KB、`aiDoc/README.md` ≤ 2 KB、模块 `AGENTS.md` ≤ 4 KB、约束分篇 ≤ 8 KB、状态索引主索引 ≤ 4 KB；索引明细不进阅读路径，用 `python scripts/doc_status_index.py --query <词> / --status <状态> / --doc <文件名>` 按需查询。
- 新建决策与证据文档须以 `yyyyMMdd-HHmm-` 开头并带 YAML `status` / `as_of`；拆分产生的无时间戳分篇为例外。完整规则见[文档维护与上下文预算](aiDoc/constraints/document-maintenance.md)。
- 不往 `.workbuddy/` 写交付物或过程文件；`.workbuddy/memory/` 是系统工作记忆，不迁移、不删除。
