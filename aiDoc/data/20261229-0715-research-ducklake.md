---
doc_type: decision
status: current
as_of: 2026-12-29
note: 单一冻结代的只读研究入口。原发布链、元数据与默认应用入口仍保留各自职责。
---

# 本地 DuckLake 的研究读取边界

[快照 131 验收与文件摘要](20261229-1206-ducklake-verification.md) · [执行计划](../plans/20261229-0405-ducklake-holdings-selection-plan.md) · [纯股预登记](../research/20261229-0705-lake-pure-freeze.md)

## 选择和版本

本机 Python 3.13，DuckDB 1.5.4，官方签名 core 扩展 ducklake，实测元数据版本 1.0。见 [DuckDB 1.5 官方说明](https://duckdb.org/docs/1.5/core_extensions/ducklake)、[连接参数](https://www.ducklake.select/docs/stable/duckdb/usage/connecting)、[迁移](https://www.ducklake.select/docs/stable/duckdb/migrations/duckdb_to_ducklake)、[快照](https://www.ducklake.select/docs/stable/duckdb/usage/snapshots)。未升级项目依赖。旧发布层有覆盖和缺字段，且仍由旧链保留。仅对合并后的有效投影写独立 Parquet，避免把旧文件注册为新湖可清理的资产。

- 固定 20261226-1755-delisted-daily-backfill 与上游 20261223-0926-checkpoint。依 WarmLayerStore 的业务键和优先级消解 29 个物理层，共 1,372 个文件。逐层核验内容、汇总、来源与大小。两层旧因子无独立 manifest，依检查点的全量内容摘要和物理行数核验。审计、原始数据、订单、实盘账本、智能体状态、画像中的未来收益和未验证估值历史保留在原有边界。
- 有效日线只收可信、非可疑、未复权行。先决定覆盖关系，再检查质量。复权因子仅收可信行。单独核对 curated.prices_qfq 活动版本 f00314ac…、文件集和 SHA-256。前复权不用于模拟成交。财报原表及修订链分别保留，财报终版不能回填为当时已知。因子按已有定义、版本和运行血缘保存，factor_run 的大块诊断 metadata 和错误日志仅留原库，迁移一致不等于各因子已通过时间点资格审查。
- 原库 status 视图和 factor 控制视图通过现行视图读取，保留归档和遮罩语义。固定版本之外的控制库新键仅进 tail，缺省研究回放不读 tail。显式 current_keys=True 才合并已冻结的控制增量，并不跟随后续变化。研究库只取 #89–94 的参数、状态及数据版本。动态股票池取证仍复查原始锚点。ETF 归档只用于兼容既有回放和校验，账户不得持有 ETF。
- 位于 backend/data/research_lake/20261226-v1。source.json 固定依赖，catalog.ducklake 与 files/ 保存湖表，audit.batches 将批次证据和数据在同一事务提交。按键日期或财年分批，逐批检查空键、重复、字段、DECIMAL、JSON、时区、空值及双向 EXCEPT ALL。关闭重开指定快照并复查各列和内容摘要，源指纹仍相同才写 READY.json。reconcile.json 另存现行视图对账、查询耗时与回退验证。禁止直接把未就绪目录用于研究。
- 输入变更或写入冲突即停。检查主库和研究库写锁及 WAL，库只读，独立湖持迁移域锁。内存 3500MB，临时盘上限 12GB，至少保留 32 GiB 可用空间。不清理 WAL、旧湖、原库或仍被引用的发布层。不向应用注册新库，不添加后台任务。

## 运行和回滚

从 backend/ 运行，使用已有 .venv 的 Python。缺扩展时只使用官方 INSTALL ducklake。日期前缀取运行电脑本地时间，已有研究归档禁止覆盖。

```powershell
$python = ".\.venv\Scripts\python.exe"
& $python -m scripts.research.lake_inputs
& $python -u -m scripts.research.migrate_research_lake --limit 1
& $python -u -m scripts.research.migrate_research_lake
& $python -u -m scripts.research.lake_verify_views
$first = Get-Date -Format 'yyyyMMdd-HHmm'
& $python -u -m scripts.research.lake_replay_audit --store $first
$second = Get-Date -Format 'yyyyMMdd-HHmm'
& $python -u -m scripts.research.lake_replay_audit --compare $first --store $second --candidates
# 复算本次已封存的结果，无需重跑账户
& $python -m scripts.research.lake_paired_report 20261229-0811
& $python -m scripts.research.lake_execution_bounds
# 新回放使用上一步打印的两个压缩档 SHA-256 在核对后重算
# & $python -m scripts.research.lake_paired_report $second --source $first --trial-sha256 $trialHash --control-sha256 $controlHash --store
```

重跑不带 limit 的迁移命令会检查来源，跳过同代已提交批次。已就绪时只核实封存文件、目录末端版本、表统计与事务账本。缺失、内容差异或来源移动须隔离诊断，不能手改指纹或补造完成标记。需要新版本时另审输入与目录。回滚只需退出 lake_market.snapshot() 或不提供 --compare，下一次 prepare_market 恢复原始路径。异常不会触发两条读取路径混用。策略晋级仍受原有硬门禁约束。
