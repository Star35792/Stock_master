# aiDoc

结构化 AI 文档层，按「入口 → 约束 → 样例与记忆 → 证据」组织；入口只做导航，不承载细则。

## 读取顺序

1. 根 [`AGENTS.md`](../AGENTS.md)：跨模块红线与约束层路由（必读）。
2. 本索引：目录指针；按任务只打开对应约束分篇与直接相关文档，不全量重读。
3. 历史决策与证据查 YAML `status`：`python scripts/doc_status_index.py --query <词> / --status <状态> / --doc <文件名>`，不整表读入索引页。

## 目录指针

| 目录 | 入口 |
| --- | --- |
| `constraints/` | [项目边界](constraints/project-boundaries.md) · [工程规则](constraints/engineering.md) · [研究协作与交易](constraints/research-and-trading.md) · [评审与提交](constraints/review-and-submission.md) · [文档维护](constraints/document-maintenance.md) |
| `relations/` | [导航](relations/README.md) |
| `modules/` | [导航](modules/README.md) |
| `data/` | [导航](data/README.md) |
| `plans/` | [导航](plans/README.md) |
| `research/` | [导航](research/README.md) |
| `strategy/` | [导航](strategy/README.md) |
| `examples/` | [导航](examples/README.md) |
| `memory/` | [导航](memory/README.md) |

常用入口：[路线图](plans/roadmap.md) · [系统关系](relations/system-map.md) · [评审协议](plans/decision-review-protocol.md) · [研究资格门槛](plans/research-qualification-gates.md) · [文档状态索引](20261115-1649-doc-status-index.md)。
