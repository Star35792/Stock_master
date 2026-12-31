# aiDoc

`aiDoc/` 是本仓库的结构化 AI 文档层，把长期有效的项目上下文从工具私有目录中抽离出来，并按主题拆分成可维护的约束文档。

## 使用方式

1. 先读根 [`AGENTS.md`](../AGENTS.md)（跨模块规则唯一真源）。
2. 再读本索引，按任务只打开相关子目录的 `README.md` 与直接相关的文档；不要全量重读。
3. 历史决策与证据按 YAML `status` 和[文档状态索引](20261115-1649-doc-status-index.md)按需查阅，不把 `snapshot` 当作当前口径。
4. 不再把项目级规则塞回 `.codex/`、`.claude/`、`.cursor/`、`.trae/` 等工具私有目录。

## 目录说明

- `relations/`：架构、数据流、存储事实源、系统关系与存储运维
- `modules/`：后端分层规则、模块职责、Schema 规划与索引
- `data/`：数据源、导入、质量规则、温层与数据湖契约、验收证据
- `plans/`：路线图、阶段计划、评审协议与研究资格门槛
- `research/`：因子与策略研究设计、回测对照及历史实验证据（按状态索引查）
- `strategy/`：产品定位、投资者评估与策略定义
- `examples/`：讲解型标准样例，说明各层按什么标准组织与书写
- `memory/`：项目记忆层，分长期事实、工作偏好与已知风险

## 常用入口

| 入口 | 用途 |
| --- | --- |
| [路线图](plans/roadmap.md) | 当前阶段、近期优先级与分阶段交付 |
| [决策与提交评审协议](plans/decision-review-protocol.md) | T0/T1/T2 分级、独立复核与提交前现状评审 |
| [研究资格门槛](plans/research-qualification-gates.md) | G1~G8 当前状态与晋级条件 |
| [系统关系](relations/system-map.md) | 主数据链路、事实源边界与工具边界 |
| [可信日线数据中心架构](relations/trusted-daily-data-center.md) | raw→market→factor 契约、存储与工具边界 |
| [Schema 规划](modules/schema-plan.md) | 表域、约束、索引与温层研究表判定 |
| [模块索引](modules/module-index.md) | 后端模块职责与 Schema 域清单 |
| [数据源导入策略](data/source-ingestion-policy.md) | 来源分类、批次、血缘与导入规则 |
| [决策因子体系设计](research/decision-factor-framework.md) | 因子域、时点防穿越与证据资格 |
| [项目记忆](memory/README.md) | 稳定事实、工作偏好与踩坑经验 |
| [标准样例](examples/README.md) | 各层文档的组织与书写标准 |
| [文档状态索引](20261115-1649-doc-status-index.md) | 459 份时间戳文档的生成式状态聚合 |

## 维护原则

- 稳定规则放本层；项目级规则先写根 `AGENTS.md`，细节再拆到对应子目录。
- 临时会话草稿不入库，只有变成长期知识时才记录；每轮工作证据写入对应主题目录并标注状态。
- 入口只给导航与当前状态摘要，细节按渐进式披露下沉分篇，不复制同一事实；同步门槛见根 `AGENTS.md`。
