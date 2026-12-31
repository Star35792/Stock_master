# 决策评审与文档同步（硬约束）

> 本文件与根 [`AGENTS.md`](../../AGENTS.md) 共同构成项目级 AI 协作规则真源，承载完整条款；执行变更分级、提交或文档同步时必读。

## 决策评审与提交

- 拟修改代码、规则或文档时，先按 [`../plans/decision-review-protocol.md`](../plans/decision-review-protocol.md) 判定 T0、T1 或 T2；纯只读问答无需变更分级。T2 是影响分级，不自动要求固定人数；独立复核按实际风险和受影响边界触发。
- T2 包括规则、路线或 MVP、架构边界、公共 API、schema、数据契约与血缘、因子与策略口径、回测假设、组合、风控、持仓管理和核心金融计算变化；**项目级 AI 规则变更自身始终按 T2 处理**。
- 执行 `git commit` 前必须检查 staged diff 并重新判级：T2 必须完成项目现状评审并关闭 P0；P1 只有经用户明确接受并记录后才可附条件提交，并给出有证据的优化建议。T0/T1 只做轻量 diff、测试、敏感信息和文档影响检查。
- 评审结论必须包含触发原因、项目现状、证据、风险等级、阻断项、验证结果和文档同步；评审不替代测试，也不得借机扩大当前任务范围。
- AI 代办的提交标题、正文以及类型和范围前缀默认全部使用中文，不使用 `chore`、`fix` 等英文前缀；用户明确指定其他语言时以用户要求为准。
- 本门禁约束 AI 代办的提交。若要强制拦截用户或其他工具的手工提交，必须另行建设 Git hook 或 CI，不得声称仅靠文档规则已经实现。

## 文档同步门槛

每次完成任务前做一次"文档影响检查"，只更新确实受影响的文件：

| 变更内容 | 必须同步 |
| --- | --- |
| AI 文档入口、约束层、标准样例或记忆分层 | `aiDoc/README.md`、对应子目录 `README.md`、`aiDoc/constraints/` 对应分篇、`aiDoc/examples/` 或 `aiDoc/memory/` |
| 阶段定位、路线、优先级、MVP 边界 | `aiDoc/plans/roadmap.md`，必要时 `README.md` 和 `aiDoc/plans/README.md` |
| 架构边界、数据流、存储事实源、外部工具边界 | `aiDoc/relations/trusted-daily-data-center.md`，并同步 `aiDoc/relations/system-map.md` |
| schema、ORM、索引、约束或表域 | `aiDoc/modules/schema-plan.md`，并同步 `aiDoc/modules/module-index.md` |
| API 路由、请求/响应 schema 或前端依赖的接口 | `README.md` 的核心 API 面，必要时 `aiDoc/README.md` |
| 数据源、导入、质量规则、修复、血缘或回填策略 | `aiDoc/data/` 对应文档 |
| 因子、策略、回测、组合、风控、选股与持仓管理 | `aiDoc/plans/roadmap.md` 和相关 `aiDoc/research/` 文档 |
| 研究资格门槛、阈值、检查项或晋级条件 | `aiDoc/plans/research-qualification-gates.md`，并同步 `../../scripts/research_qualification_gate.py` 与 `../../backend/tests/test_research_qualification_gate.py` |
| 长期稳定的项目事实、踩坑经验或用户偏好 | `aiDoc/memory/` 对应分篇（`long-term.md` / `preferences.md` / `pitfalls.md`），不要写进入口或正式产品文档 |
| 新决策推翻或改写既有时间戳文档的事实 | 新写一份 `yyyyMMdd-HHmm-` 文档，并把被取代文档的 `status` / `superseded_by` / `note` 改掉，再运行 `../../scripts/doc_status_index.py` 重新生成索引 |
| 局部 bug fix 且不改变外部行为、架构、schema、API 或产品能力 | 不强行改文档，在最终回复说明"文档无影响" |
