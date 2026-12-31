# data · 数据与导入

承载数据源、导入、质量规则、温层与数据湖契约，以及数据采集与验收证据。

| 入口 | 职责 |
| --- | --- |
| [数据源导入策略](source-ingestion-policy.md) | 来源分类、批次、幂等、血缘与导入细则 |
| [日线契约](daily-bar-contract.md) | `market` 可信日线字段与质量契约 |
| [质量验证与修复](quality-validation-and-repair.md) | 质量问题分级、修复与审计闭环 |
| [本地 DuckLake 的研究读取边界](20261229-0715-research-ducklake.md) | 冻结研究代、只读入口与回放恢复 |
| [快照 131 验收](20261229-1206-ducklake-verification.md) | 离线湖迁移验收与文件摘要 |
| [历史三表补采证据](20261230-0605-period-statements-and-market-coverage.md) | 2016–2019 回测输入与近期补采对账 |

## 渐进式披露分篇

[数据源导入策略](source-ingestion-policy.md)按主题拆分为[raw 与导入格式](source-ingestion-formats.md)、[自动增量补齐](source-ingestion-auto-sync.md)与[晚间估值观察值](source-ingestion-valuation.md)，主文件保留来源分类、血缘与锚点。

本目录多数文档为带时间戳的采集与验收证据（`snapshot` 或 `current`），引用前看 YAML `status` 与[文档状态索引](../20261115-1649-doc-status-index.md)。
