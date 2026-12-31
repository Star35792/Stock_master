# relations · 系统关系

承载架构、数据流、存储事实源与系统边界。入口文档见[系统地图](system-map.md)；历史关系决策与证据按状态索引查阅。

| 入口 | 职责 |
| --- | --- |
| [系统关系](system-map.md) | 主数据链路、事实源边界、工具边界与调度 |
| [可信日线数据中心架构](trusted-daily-data-center.md) | `raw -> market -> factor` 契约、质量与存储边界 |
| [项目画像](repo-profile.md) | 项目定位与结构速览 |
| [持仓账本 SQLite ADR](20261023-1925-position-ledger-sqlite.md) | 真实持仓账本独立存储决策 |
| [研究库拆分 ADR](20261024-1427-research-database-split.md) | `research.duckdb` 分库与写锁协调 |
| [本机存储保留与清理交接](20261112-1341-local-storage-retention-and-cleanup.md) | 单份数据保留与清理判据 |

## 渐进式披露分篇

[可信日线数据中心架构](trusted-daily-data-center.md)第 10 节拆分为[共享湖历史与原始证据](trusted-daily-storage-lake-history.md)与[控制面归档与研究读路径](trusted-daily-storage-control-and-read.md)，主文件保留各子节标题与锚点。

本目录包含多份带时间戳的架构决策与验收证据；引用前核对 YAML `status`。
