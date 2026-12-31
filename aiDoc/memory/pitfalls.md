# 项目记忆 · 已知风险与踩坑

返回[项目记忆](README.md)。本分篇记录影响数据、研究与工程判断的已知风险和踩坑经验；带日期的历史结论不可外推为当前状态。

## 已知风险
本分篇按主题拆分为四份分篇，外部引用的 `已知风险` 锚点保留在本页；带日期的历史结论不可外推为当前状态。

## 分篇导航

| 分篇 | 主题 |
| --- | --- |
| [数据、时点与存储踩坑](pitfalls-data-time-and-storage.md) | 数据可信性、行业/财务/估值时点、存储与日线约束。 |
| [因子、温层与 DuckDB 踩坑](pitfalls-duckdb-and-warm-layer.md) | 因子方向、回测成本、ORM、温层 release、锁与 DuckDB 限制。 |
| [WAL 恢复与维护踩坑](pitfalls-wal-and-maintenance.md) | WAL 无损回放、序列、任务租约、存储维护与历史清理。 |
| [因子池、账本与环境踩坑](pitfalls-factor-ledger-and-env.md) | 数据质量、因子池与表缺陷、持仓账本/MCP、研究环境 ACL。 |

