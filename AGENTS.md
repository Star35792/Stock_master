# Stock Master · AI 协作规则

本文件是本仓库跨模块 AI 协作规则的唯一真源，采用 AGENTS.md 开放格式（https://agents.md）的分层嵌套约定。模块 `AGENTS.md` 只补充本模块规则；`AGENT.MD` 只作旧路径兼容入口。工具配置、会话记忆和专项 Skill 不构成第二份项目规则；新增工具适配文件只引用本文件，不复制规则正文。

## 作用域与读取顺序

1. 先读本文件，再读编辑目标所在目录链上的 `AGENTS.md`（`backend/`、`frontend/`、`scripts/`、`libs/`）。模块规则补充本文件；同一事项冲突时以本文件的跨模块约束为准。
2. 再读 `aiDoc/README.md` 的入口索引，按任务类型只打开相关子目录的 `README.md` 与直接相关的 `aiDoc/` 文档。不要为普通改动全量重读文档、测试或源码；优先 `rg` 定位，再读入口文件和受影响文件。
3. 用户当前的明确指令优先于本文件中的所有规则。

## 项目边界（硬约束）

- Stock Master 是 Python 3.13 + FastAPI 的单机单用户个人量化平台，目标是**像实盘一样的全自动交易能力**：选股研究、组合构建、订单执行、对账与风险熔断构成完整链路。默认运行形态是本地模拟盘全链路；券商实盘接入通过适配层（如 QMT/miniQMT、恒生 PTrade、easytrader）作为可选扩展，真实订单默认关闭，需显式开关与人工确认（2026-12-17 用户确认：原「不接实盘」是券商接口可得性问题而非意愿问题，边界解除）。
- `trade` 域表示本地模拟推演账户与券商适配层的统一抽象：模拟撮合与实盘适配走同一条订单状态机代码路径；订单幂等状态机、券商回报对账、kill switch 属于本项目建设范围，但真实账户相关实现默认关闭、与研究产物强制分区。
- 存储事实源（四个库都在 `backend/data/` 下）：主库 `backend/data/stock_master.duckdb` 承载业务控制面、事务事实与温层 release 链；研究库 `backend/data/research.duckdb` 承载 strategy 回测产物；人工记录的真实持仓账本 `backend/data/positions.db` 与智能体状态库 `backend/data/agent.db` 使用 SQLite。智能体状态库只保存会话、计划、确认检查点和用户明确保存的长期记忆；业务任务结果以原任务审计和研究产物为准，只保留有界摘要与来源 ID，不复制整份行情历史、持仓流水或研究产物作为另一事实源。大体量列式历史落本地 Parquet 温层。除此之外不引入 PostgreSQL、MinIO 或 Redis。
- 后端应用、数据维护和研究脚本必须以 `backend/` 为工作目录。库路径、`data_lake_root` 与 `.env` 按当前工作目录解析；从仓库根运行后端代码会静默另建一份空库、另一把写锁并跳过 `backend/.env`。仓库级 `scripts/ci_check.py` 会自行设置各步骤的工作目录，可从仓库根调用；前端命令按 `frontend/AGENTS.md` 执行。
- 阶段状态与近期优先级以 `aiDoc/plans/roadmap.md` 为准。保持可信数据中心规则，不把项目实现为依赖单一 AKShare、Tushare 或网页接口的数据脚本。

## 工程规则

### 分层架构

依赖方向固定为 `api / scripts / scheduler → services → repositories → models / database`。

- API 层只处理 HTTP 语义、参数校验与响应，不直接写 SQL；Service 层编排业务流程，不处理 HTTP 请求对象；Repository 层负责数据库读写与查询，不承载业务决策；Model 层只定义 ORM 表结构与关系。
- 外部数据源适配器只负责获取和初步解析数据，不直接写 `market`。
- 当前 schema 由各库 ORM 初始化、主库显式兼容桥与专项维护脚本维护，尚无完整版本化迁移与回退体系；schema 变更仍须经过既定评审、幂等升级与验证，不得把启动初始化当作任意改库授权。

### 数据中心

- 任何外部数据源默认不可靠。CSV、API、AKShare、QMT、手工补录都必须先进 `raw` 留痕。
- `market` 是唯一可信消费层，供查询、因子、策略和回测使用；策略和回测不得直接读取外部接口或 `raw`。
- `system` 域记录任务、质量问题、来源配置和修复审计；人工修复不能静默覆盖，必须写审计记录。

### 存储容量与单份数据

- 本机每项必要事实只保留一份权威数据：不得自动创建全库备份、长期 `.backup-*` 副本或无限增长的临时产物。主库、研究库、持仓账本、智能体状态库与有效温层 release 链各有职责，不互为备份。
- 调试、测试、采集、修复、导出前优先只读查询、内存处理与摘要输出。确需落盘时先明确唯一用途、受控目录、大小或数量上界、事实源/引用与清理时机；同来源、同业务键、同内容的重复采集须幂等，真实变化的原始版本仍须留痕。
- 每次任务收尾盘点本轮新增和变大的数据、测试与临时文件：成功和失败路径都要清理自身生成且无引用的可再生产物，并保留必要的审计摘要、哈希与错误记录。不能证明可删的来源证据、WAL、有效温层 release、研究引用不适用自动清理规则。
- 清理前核对 active 指针、温层父链 snapshot/delta 语义、研究/审计引用和必要 raw 血缘，并验证行数、manifest 或校验值；不得仅凭文件名、时间或体积删除。执行环境拒绝删除时报告阻断，不用改名、脚本包装或其他工具绕过。

### 代码风格

- 使用 Python 3.13、FastAPI、SQLAlchemy 2.x。字段命名 snake_case；证券代码统一 `symbol`、交易日期统一 `trade_date`、复权类型统一 `adjust_type`。
- 核心价格、金额和比率必须使用精确定点类型：DuckDB 用 `Numeric`/`DECIMAL`，Parquet 用 `DECIMAL`，不得用浮点保存核心金融数据。
- 同一类可机械识别的错误反复出现时，优先改进代码结构、类型约束、lint、测试或 CI；文字规则和 Skill 主要承载仍需判断的事项，不堆叠同义提醒。

### 研究产物晋级门槛

- 研究产物默认 `research_only: true`，只可用于研究与诊断，不得直接作为模拟盘、实盘、加仓或对外业绩决策依据。晋级前必须运行 `scripts/research_qualification_gate.py` 默认（fail-closed）模式并得到全项通过；`--report` 只作状态报告，不能替代晋级判定。
- 门槛的当前状态、阈值与判定证据以 `aiDoc/plans/research-qualification-gates.md` 为准，机读检查与契约测试分别在 `scripts/research_qualification_gate.py`、`backend/tests/test_research_qualification_gate.py`。不得通过调低阈值、跳过检查项或伪造证据字段刷绿。
- 门槛不替代 PIT/可交易性/幸存者偏差验证、T2 评审或用户对高风险动作的授权；门槛全通过只表示可进入下一阶段评审。

## 验证入口

- 本地与 CI 共用同一入口。从仓库根运行 `uv run --project backend python scripts/ci_check.py --scope all`（也可选择 `backend` 或 `frontend`）；脚本自行进入对应模块目录，按步失败即停并保留退出码。Windows 上不要用裸 `python`（可能是商店别名，只会静默失败）。
- 单模块命令与门写在该模块自己的 `AGENTS.md`；改公共门本身必须同步更新契约测试 `backend/tests/test_ci_check_runner.py`。
- backend 门另挂 `scripts/research_qualification_gate.py --report`：报告研究资格门槛状态而不把研究未达标转成构建失败；晋级判定仍用默认 fail-closed 模式。

## 协作与提交门

### 长期协作团队

非平凡开发任务由主代理按影响范围统筹各专业角色。项目经理定优先级和验收节奏，产品经理定用户流程与 MVP，后端工程师核对分层、幂等与审计，前端工程师核对交互和构建。**数据库专家**负责数据维护、存储结构调整和读写优化的方案与评审，兼顾数据完整性、存储空间、性能、可用性和故障恢复。

量化策略优化由**量化研究负责人**牵头，金融团队分工如下。

- **量化研究负责人**提出可证伪的收益假设，确定基准和实验顺序，组织归因与复验，对扣费后增量、失效原因和下一轮取舍负责。
- **金融因子专家**研究盈利质量、估值、现金流、预期变化等信息，核验当时可得性、预测期与持有期、信号衰减及相对已有因子的独立贡献。
- **组合与风险专家**研究持仓、退出、风险预算和资金占用，分解市场与风格敞口、集中度、回撤、换手和交易摩擦，核对最坏账户。
- **独立金融审计专家**承接[评审协议](aiDoc/plans/decision-review-protocol.md)的“金融行业专家”全部独立复核职责。审计者不得参与被审方案的设计、调参或实现，独立核查偏差、过拟合、成本、可交易性、复现及资金风险，可阻断不合格结论和晋级。

T0 只做常规检查，T1 只核对受影响的视角。T2 按评审协议中的风险触发条件选择独立复核角色，重合结论可直接复用。无独立复核条件时，由主代理自查并如实标明，不把分角色自查称为独立评审。

### 量化策略优化验收

1. **先定假设和对照。** 优先改善纯股选股和持仓。按[用户现行费表](aiDoc/memory/long-term.md#稳定事实)完整重放纯股基准和候选，保留原始基准，并与当前已验证的研究基线配对。运行前登记收益来源、失效情形、主检验、参数、样本划分、成本压力、达标与停止条件。变更费表时同口径重跑，不把降费计作策略增益。
2. **拆开验证。** 选股、持仓分别做单项对照，再检验组合。ETF、择时及附加风控须单独证明增量。固定其他条件，按相同资金、股池、起点、结算和执行约束逐户相减再汇总，披露计划数、可比数、中断原因与缺失指标。解释净收益来自选股、仓位、行情还是成本。
3. **同时看收益与风险。** 报告累计和年化净收益、最大回撤、夏普及其配对差、同户共同改善数、最坏回撤、换手和费用。主检验须按预登记要求在基础和压力成本下同时改善净收益、回撤和夏普，最坏回撤不恶化。逐段检验稳定性，保留全部尝试和失败证据。事后反复使用的历史、重叠起点不得冒充独立样本外验证。
4. **按证据迭代。** 未达标的规则停止叠加，记录失败原因，提出新假设。缺少未参与选型的数据时只报告历史发现，冻结候选等待独立验证。研究对照通过不替代研究资格门槛、独立复核或交易授权，不能据此切换默认策略或下单。

交易逻辑须分别解释买入依据、继续持有的条件和卖出触发事件，逐笔区分信号、委托、拒单、成交及未决状态。定期换仓与单纯涨跌信号可留作对照，不能仅因到期或离开候选名单判定投资理由失效。决策所需数据不足时，先查覆盖并按可信数据链补采、对账，保留首次观察与修订，未核实的历史版本不得回填成当时已知。

### 决策评审与提交

- 拟修改代码、规则或文档时，先按 `aiDoc/plans/decision-review-protocol.md` 判定 T0、T1 或 T2；纯只读问答无需变更分级。T2 是影响分级，不自动要求固定人数；独立复核按实际风险和受影响边界触发。
- T2 包括规则、路线或 MVP、架构边界、公共 API、schema、数据契约与血缘、因子与策略口径、回测假设、组合、风控、持仓管理和核心金融计算变化；**项目级 AI 规则变更自身始终按 T2 处理**。
- 执行 `git commit` 前必须检查 staged diff 并重新判级：T2 必须完成项目现状评审并关闭 P0；P1 只有经用户明确接受并记录后才可附条件提交，并给出有证据的优化建议。T0/T1 只做轻量 diff、测试、敏感信息和文档影响检查。
- 评审结论必须包含触发原因、项目现状、证据、风险等级、阻断项、验证结果和文档同步；评审不替代测试，也不得借机扩大当前任务范围。
- AI 代办的提交标题、正文以及类型和范围前缀默认全部使用中文，不使用 `chore`、`fix` 等英文前缀；用户明确指定其他语言时以用户要求为准。
- 本门禁约束 AI 代办的提交。若要强制拦截用户或其他工具的手工提交，必须另行建设 Git hook 或 CI，不得声称仅靠文档规则已经实现。

### 文档同步门槛

每次完成任务前做一次"文档影响检查"，只更新确实受影响的文件：

| 变更内容 | 必须同步 |
| --- | --- |
| AI 文档入口、子目录导航、标准样例或记忆分层 | `aiDoc/README.md`、对应子目录 `README.md`、`aiDoc/examples/` 或 `aiDoc/memory/` |
| 阶段定位、路线、优先级、MVP 边界 | `aiDoc/plans/roadmap.md`，必要时 `README.md` 和 `aiDoc/plans/README.md` |
| 架构边界、数据流、存储事实源、外部工具边界 | `aiDoc/relations/trusted-daily-data-center.md`，并同步 `aiDoc/relations/system-map.md` |
| schema、ORM、索引、约束或表域 | `aiDoc/modules/schema-plan.md`，并同步 `aiDoc/modules/module-index.md` |
| API 路由、请求/响应 schema 或前端依赖的接口 | `README.md` 的核心 API 面，必要时 `aiDoc/README.md` |
| 数据源、导入、质量规则、修复、血缘或回填策略 | `aiDoc/data/` 对应文档 |
| 因子、策略、回测、组合、风控、选股与持仓管理 | `aiDoc/plans/roadmap.md` 和相关 `aiDoc/research/` 文档 |
| 研究资格门槛、阈值、检查项或晋级条件 | `aiDoc/plans/research-qualification-gates.md`，并同步 `scripts/research_qualification_gate.py` 与 `backend/tests/test_research_qualification_gate.py` |
| 长期稳定的项目事实、踩坑经验或用户偏好 | `aiDoc/memory/` 对应分篇（`long-term.md` / `preferences.md` / `pitfalls.md`），不要写进入口或正式产品文档 |
| 新决策推翻或改写既有时间戳文档的事实 | 新写一份 `yyyyMMdd-HHmm-` 文档，并把被取代文档的 `status` / `superseded_by` / `note` 改掉，再运行 `scripts/doc_status_index.py` 重新生成索引 |
| 局部 bug fix 且不改变外部行为、架构、schema、API 或产品能力 | 不强行改文档，在最终回复说明"文档无影响" |

## 文档维护

- 项目内每份 Markdown 文档（`.md` 扩展名不区分大小写，含规则、历史文档和生成索引）必须同时满足 **不超过 500 行**、**不超过 50 KB（50,000 字节）**。按文件实际字节计大小，空行、YAML 头和末尾无换行的最后一行均计入行数。预计超限时按主题或完整章节拆分，原入口保留导航，分篇回链并核对原有引用和历史口径。生成物在生成器中拆分。
- **`aiDoc/` 分层与渐进式披露**：`aiDoc/` 是结构化 AI 约束层，按「入口 → 约束 → 样例与记忆 → 证据」组织，按任务逐层展开，不把规则、设计、示例与历史证据堆在同一入口。
  1. **入口**：`aiDoc/README.md` 给读取顺序、目录说明、常用入口与维护原则；每个子目录 `README.md` 只给本目录职责与文档指针，宜 ≤2 KB。根 `AGENTS.md` 作为跨模块规则真源不受此建议值约束，但仍只保留高层稳定规则。
  2. **约束（living docs）**：无时间戳文档承载当前状态、契约与设计约束，随代码回写；达 25 KB 或 300 行启动拆分评估，达 35 KB 必须按主题或完整章节拆分为无时间戳分篇。主文件保留「当前状态摘要 + 分篇导航 + 回链」，细节迁入分篇且不复制正文；被外部引用的章节标题与锚点须留在主文件，以摘要 + 分篇链接承接，避免悬空引用与同一事实两处维护。
  3. **样例与记忆**：`aiDoc/examples/` 放讲解型标准样例，说明各层按什么标准组织与书写；`aiDoc/memory/` 入口只做导航，稳定事实、工作偏好与踩坑经验分篇承载，业务需求或稳定事实变化时同步更新。
  4. **证据**：带 `yyyyMMdd-HHmm-` 前缀的时间戳文档留在原位承载决策与证据历史，不因入口收敛而迁移；落定后不回改正文事实，引用前查 YAML `status` 与[文档状态索引](aiDoc/20261115-1649-doc-status-index.md)，新决策推翻既有事实时新写一份并改旧状态，再重建索引。
  拆分 living doc 或记忆分篇产生的无时间戳分篇是下一条时间戳命名规则的既定例外，与主文件共同承载当前状态，不作为独立决策或证据记录；500 行 / 50 KB 仍是不可越过的硬上限。
- `backend/tests/test_markdown_limits.py` 随后端 pytest 检查 Git 跟踪的文档和未被忽略的新增文档。修改后可在 `backend/` 运行 `uv run --extra dev pytest -q tests/test_markdown_limits.py --basetemp=.pytest_tmp/markdown`。
- 本文件只保留高层、稳定、跨任务的规则；模块级命令与边界写进模块 `AGENTS.md`；产品、架构、数据、schema、研究和路线设计统一写入 `aiDoc/`，并按主题分文件，避免入口文件膨胀。
- `aiDoc/` 是结构化 AI 约束层：入口与子目录 `README.md` 只做导航，不承载完整设计；深入内容按任务只打开相关子目录，历史决策与证据按状态索引按需查阅。项目级规则先写本文件，细节再拆到 `aiDoc/` 对应子目录；临时会话草稿不入库，只有变成长期知识时才记录。
- 需要新建文档文件时，文件名必须以前缀时间戳开头，时间从当前系统获取、精确到分钟，格式为 `yyyyMMdd-HHmm-`；拆分 living doc 或记忆分篇产生的无时间戳分篇见上文「`aiDoc/` 分层与渐进式披露」的既定例外。已存在的两份 `20261019-low-price-rebound-backtest.md`、`20261026-valuation-history-backfill.md` 是缺分钟的历史例外，只保留不改名（改名会让既有引用失效）。
- 文档分两层：无时间戳的 living docs（`roadmap.md`、`system-map.md`、`module-index.md`、`schema-plan.md`、`data/daily-bar-contract.md`、`memory/long-term.md` / `preferences.md` / `pitfalls.md` 等）承载**当前状态**，随代码回写；`memory/README.md` 与子目录 `README.md` 只做导航；`yyyyMMdd-HHmm-` 前缀文档承载**决策与证据的历史层**，落定后不再回改正文事实。
- 每份时间戳文档头部必须有 YAML frontmatter：`doc_type`（`decision`/`plan`/`evidence`/`analysis`/`config`/`index`）、`status`（`current`/`snapshot`/`partially_superseded`/`withdrawn`）、`as_of`（口径最后核实日），以及按需 `superseded_by`、`note`。`superseded_by` 的路径**相对 `aiDoc/`**，`../` 开头表示仓库根方向。引用前先查状态，不用整篇重写来标注陈旧。
- [文档状态索引](aiDoc/20261115-1649-doc-status-index.md) 由 `uv run --project backend python scripts/doc_status_index.py` 从各文档 frontmatter 生成，主索引与现行文档分表均不手工编辑；新增时间戳文档、改 `status`/`as_of`/`superseded_by`/`note` 或移动文件后必须重新运行，并用 `--check` 确认无漂移。`backend/tests/test_doc_status_index.py` 会挡住缺 frontmatter、悬空取代引用和索引未再生成三种违约。状态真源是各文档自己的 frontmatter，索引只做聚合。
- 开发协作的长期事实与业务经验放在 `aiDoc/memory/`；产品内由用户明确保存的智能体记忆放在 `backend/data/agent.db`，两者不互作事实源。项目级 AI 规则变化时先改本文件，再按需更新模块 `AGENTS.md` 与适配层。
- 过程文件与交付物统一落在项目既有目录：文档与评审写 `aiDoc/`（按主题分 `research/`、`plans/`、`data/` 等），可复现交付物写 `deliverables/`，脚本写 `scripts/` 或 `backend/scripts/`，测试写 `backend/tests/`；不往 `.workbuddy/` 写交付物或过程文件，不为单个任务或单个 agent 新建独立文件夹。`.workbuddy/memory/` 是系统工作记忆，不属交付物、不迁移、不删除。

## 历史模板与外部参考隔离

- 凡是描述 Go、Gin、GVA、gin-vue-admin、`server/`、`web/`、`enter.go` 的内容，不作为当前 Stock Master 实现规范，除非文档明确说明它只是历史参考。
- 未纳入版本管理的顶层目录（如 `OSkhQuant-main/`、`a-stock-data-main/`、`同花顺数据来源参考/`）是外部下载参考，不是本项目实现规范；`libs/hithink_sdk/` 是上游 SDK 副本，其文档口径不代表本仓库实现。
