# 文档维护与上下文预算（硬约束）

> 本文件与根 [`AGENTS.md`](../../AGENTS.md) 共同构成项目级 AI 协作规则真源，承载完整条款；调整文档结构、命名或索引时必读。

- 项目内每份 Markdown 文档（`.md` 扩展名不区分大小写，含规则、历史文档和生成索引）必须同时满足 **不超过 500 行**、**不超过 50 KB（50,000 字节）**。按文件实际字节计大小，空行、YAML 头和末尾无换行的最后一行均计入行数。预计超限时按主题或完整章节拆分，原入口保留导航，分篇回链并核对原有引用和历史口径。生成物在生成器中拆分。
- **上下文预算（常驻层上限）**：根 `AGENTS.md` ≤ 8,000 B、`aiDoc/README.md` ≤ 2,000 B、模块 `AGENTS.md` ≤ 4,000 B、`aiDoc/constraints/` 各分篇 ≤ 8,000 B、[文档状态索引](../20261115-1649-doc-status-index.md)主索引 ≤ 4,000 B。常驻层只放红线、路由与摘要，不放细则、清单或明细表；`../../backend/tests/test_context_budget.py` 逐项断言。
- **`aiDoc/` 分层与渐进式披露**：`aiDoc/` 是结构化 AI 约束层，按「入口 → 约束 → 样例与记忆 → 证据」组织，按任务逐层展开，不把规则、设计、示例与历史证据堆在同一入口。
  1. **入口**：`aiDoc/README.md` 给读取顺序与目录指针，子目录 `README.md` 只留 ≤700 B 的纯文件指针，不放目录说明、常用入口表或维护原则。根 `AGENTS.md` 给跨模块红线与约束层路由表，按任务触发对应分篇。
  2. **约束（living docs）**：无时间戳文档承载当前状态、契约与设计约束，随代码回写；达 25 KB 或 300 行启动拆分评估，达 35 KB 必须按主题或完整章节拆分为无时间戳分篇。主文件保留「当前状态摘要 + 分篇导航 + 回链」，细节迁入分篇且不复制正文；被外部引用的章节标题与锚点须留在主文件，以摘要 + 分篇链接承接，避免悬空引用与同一事实两处维护。
  3. **样例与记忆**：`aiDoc/examples/` 放讲解型标准样例，说明各层按什么标准组织与书写，不进入常规阅读路径；`aiDoc/memory/` 入口只做导航，稳定事实、工作偏好与踩坑经验分篇承载，业务需求或稳定事实变化时同步更新。
  4. **证据**：带 `yyyyMMdd-HHmm-` 前缀的时间戳文档留在原位承载决策与证据历史，不因入口收敛而迁移；落定后不回改正文事实，引用前查 YAML `status`，用 `python ../../scripts/doc_status_index.py --query <关键词>` / `--status <状态>` / `--doc <文件名>` 按需查询，**不整表读入索引页**；新决策推翻既有事实时新写一份并改旧状态，再重建索引。
  拆分 living doc 或记忆分篇产生的无时间戳分篇是下一条时间戳命名规则的既定例外，与主文件共同承载当前状态，不作为独立决策或证据记录；500 行 / 50 KB 仍是不可越过的硬上限。
- `../../backend/tests/test_markdown_limits.py` 随后端 pytest 检查 Git 跟踪的文档和未被忽略的新增文档；`../../backend/tests/test_context_budget.py` 检查常驻层预算与约束层路由完整性。修改后可在 `backend/` 运行 `uv run --extra dev pytest -q tests/test_markdown_limits.py tests/test_context_budget.py --basetemp=.pytest_tmp/markdown`。
- 本文件只保留高层、稳定、跨任务的规则；模块级命令与边界写进模块 `AGENTS.md`；产品、架构、数据、schema、研究和路线设计统一写入 `aiDoc/`，并按主题分文件，避免入口文件膨胀。
- `aiDoc/` 是结构化 AI 约束层：入口与子目录 `README.md` 只做导航，不承载完整设计；项目级规则先写本约束层与根 `AGENTS.md`，细节再拆到 `aiDoc/` 对应子目录；临时会话草稿不入库，只有变成长期知识时才记录。
- 需要新建文档文件时，文件名必须以前缀时间戳开头，时间从当前系统获取、精确到分钟，格式为 `yyyyMMdd-HHmm-`；拆分 living doc 或记忆分篇产生的无时间戳分篇见上文「`aiDoc/` 分层与渐进式披露」的既定例外。已存在的两份 `20261019-low-price-rebound-backtest.md`、`20261026-valuation-history-backfill.md` 是缺分钟的历史例外，只保留不改名（改名会让既有引用失效）。
- 文档分两层：无时间戳的 living docs（`roadmap.md`、`system-map.md`、`module-index.md`、`schema-plan.md`、`data/daily-bar-contract.md`、`memory/long-term.md` / `preferences.md` / `pitfalls.md` 等）承载**当前状态**，随代码回写；`memory/README.md` 与子目录 `README.md` 只做导航；`yyyyMMdd-HHmm-` 前缀文档承载**决策与证据的历史层**，落定后不再回改正文事实。
- 每份时间戳文档头部必须有 YAML frontmatter：`doc_type`（`decision`/`plan`/`evidence`/`analysis`/`config`/`index`）、`status`（`current`/`snapshot`/`partially_superseded`/`withdrawn`）、`as_of`（口径最后核实日），以及按需 `superseded_by`、`note`。`superseded_by` 的路径**相对 `aiDoc/`**，`../` 开头表示仓库根方向。引用前先查状态，不用整篇重写来标注陈旧。
- [文档状态索引](../20261115-1649-doc-status-index.md) 由 `uv run --project backend python ../../scripts/doc_status_index.py` 从各文档 frontmatter 生成，主索引与分表均不手工编辑；新增时间戳文档、改 `status`/`as_of`/`superseded_by`/`note` 或移动文件后必须重新运行，并用 `--check` 确认无漂移。`../../backend/tests/test_doc_status_index.py` 会挡住缺 frontmatter、悬空取代引用和索引未再生成三种违约。状态真源是各文档自己的 frontmatter，索引只做聚合。
- 开发协作的长期事实与业务经验放在 `aiDoc/memory/`；产品内由用户明确保存的智能体记忆放在 `backend/data/agent.db`，两者不互作事实源。项目级 AI 规则变化时先改本约束层与根 `AGENTS.md`，再按需更新模块 `AGENTS.md` 与适配层。
- 过程文件与交付物统一落在项目既有目录：文档与评审写 `aiDoc/`（按主题分 `research/`、`plans/`、`data/` 等），可复现交付物写 `deliverables/`，脚本写 `scripts/` 或 `backend/scripts/`，测试写 `backend/tests/`；不往 `.workbuddy/` 写交付物或过程文件，不为单个任务或单个 agent 新建独立文件夹。`.workbuddy/memory/` 是系统工作记忆，不属交付物、不迁移、不删除。
