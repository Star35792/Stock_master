# V1 可信日线数据中心架构

[只读研究湖](../data/20261229-0715-research-ducklake.md)按有效版本去重后检查可信状态，固定快照与控制库补录分开，原市场层保留权威地位。

聊天维护入口复用原raw→market、前复权发布与因子生产闸门；维护专用权限不会开放研究或组合写入。写前确认与创建锁内都比较预检身份，日期和证券范围变化不得自动扩大。实际结果保留原任务与发布引用，部分失败只保存观察，不视作全部问题修复。见[聊天维护决定](../plans/20261120-1551-agent-chat-data-maintenance.md)。

2026-10-28 边界补充：研究回测详情、利润状态、基准与失败重跑计划显式从独立研究库读产物，行情仍取主库；测试以无 strategy 表的主库验证该边界。研究库启动初始化也协调研究写锁。写锁使用常驻 `.guard` 文件的 OS 互斥，不按年龄抢占活跃任务，崩溃后由 OS 释放；不要删除 `.guard`。估值 ORM 研究读取排除 `_research_batch_id` 观察，默认 `pit_verified=false`，与温层一起保留来源，不因进入可信库而认证历史首次可得性。

## 1. 背景

Stock Master 的第一阶段不把任何单一外部数据源视为可靠真源。免费接口、网页接口、第三方 SDK、券商本地数据和手工 CSV 都可能存在以下问题：

- 字段缺失或字段含义变化。
- 行情延迟、停更或历史回填不完整。
- 交易日历、停牌、除权除息口径不一致。
- 前复权、后复权、不复权混用。
- 成交量、成交额单位不一致。
- 同一证券同一交易日，多来源价格不同。

因此 V1 的目标不是“接入某个接口”，而是建立一个本地可信日线数据中心：所有来源先留痕，再清洗、校验、对账、修复，最终产出可供策略和回测使用的 `market` 层数据。

## 2. 设计目标

V1 需要满足：

1. **多源导入**：支持 CSV、API、AKShare、QMT/MiniQMT、手工补录等来源逐步接入。
2. **原始留痕**：外部数据先写入 `raw`，保留来源、批次、原始字段和导入上下文。
3. **标准化输出**：`market` 层使用统一字段契约，屏蔽来源差异。
4. **质量校验**：对完整性、交易日、OHLC、成交量、复权、多源冲突等问题进行检测。
5. **可追溯修复**：人工修复必须记录修复前后值、原因、处理人和关联来源。
6. **消费隔离**：因子、策略、回测、API 查询只能读取 `market` 层可信数据。

## 3. 当前边界

本文最初定义 V1 可信日线数据中心。当前代码已经在该底座上继续推进到因子、回测、组合、风控、模拟盘和运维工作台。V1 的非目标仍表示“可信日线数据中心本身不直接承担这些职责”，不表示仓库当前没有这些能力。

V1 数据中心本身暂不承担：

- 分钟线、Tick 数据。
- 因子平台的研究方法设计。
- 策略 DSL 或完整研究平台。
- 日线数据中心不执行交易，自动下单与熔断由后续 P6 交易域负责。
- 对所有历史财务数据的一次性完整建模。

这些能力在日线可信数据中心稳定后再逐步扩展。

## 4. 三层数据架构

```text
外部数据源
  │
  ├── CSV / Excel
  ├── API / 网页接口
  ├── AKShare
  ├── QMT / MiniQMT
  ├── 手工补录
  └── 付费源 / 交易所文件
          │
          ▼
raw 原始层
  - import_batch
  - raw daily bar
  - 原始 payload
  - 来源和批次
          │
          ▼
清洗、标准化、质量校验、对账、修复
          │
          ▼
market 可信层
  - security
  - trading_calendar
  - daily_bar
  - source_compare
  - manual_correction
          │
          ▼
factor / strategy / portfolio / risk / trade
          │
          ▼
运维概览 API / Vue3 工作台 / 查询 API
```

### 4.1 raw 层

`raw` 是事实留痕层，不代表可信。

职责：

- 保存每次导入批次。
- 保存来源返回或文件解析得到的原始数据。
- 保存 `raw_payload` 以便追溯源字段。
- 允许存在重复导入、冲突数据、异常数据。
- 不直接被策略和回测读取。

### 4.2 market 层

`market` 是可信消费层。

职责：

- 保存统一字段契约下的证券主数据、交易日历和日线数据。
- 每条可信日线应可追溯到一个或多个 `raw` 来源。
- 记录质量状态、质量评分、是否人工修复。
- 给因子、策略、回测和 API 查询提供稳定接口。

### 4.3 system 层

`system` 是任务、质量和审计层。

职责：

- 记录导入任务、清洗任务、校验任务、修复任务和因子计算任务（`system.job_log`）。
- 记录数据质量问题。
- 记录来源配置、任务状态、异常信息。
- `scheduler.daily_loop` 每次运行留下 running → success/failed/partial 记录，支撑调度排障。

## 5. 核心数据流

```text
DataSource Adapter
      │
      ▼
ImportService
      │  创建批次、读取来源、标准化来源元信息
      ▼
raw.import_batch + raw.daily_bar
      │
      ▼
NormalizeService
      │  统一 symbol、日期、单位、复权类型、字段名
      ▼
ValidationService
      │  完整性、OHLC、交易日历、成交量、涨跌幅等规则
      ▼
system.data_quality_issue
      │
      ▼
ReconciliationService
      │  多源对账、来源选择、冲突标记
      ▼
market.daily_bar
      │
      ▼
API / Factor / Strategy / Backtest
```

## 6. 关键约束

[全收益收盘专用路径](../data/20261228-0310-csi300-total-return-contract.md)从 raw 原件和可信日历、价格对照生成独立历史序列。只作事后比较，不填充日线或参与因子。

[红利全收益风格比较](../data/20261229-2135-dividend-index-receipt.md) 只在冻结账户结算后使用。主库仅读交易日，单份受限原件回执在内存按批次、正文和市场层逐日出处离线复验，不追加主库，不参与选股。

### 6.1 数据源不允许直接写 market

任何外部来源必须先进入 `raw`，再经过清洗和校验后进入 `market`。

禁止：

```text
AKShare / CSV / QMT  →  market.daily_bar
```

允许：

```text
AKShare / CSV / QMT  →  raw.daily_bar  →  校验/对账  →  market.daily_bar
```

### 6.2 策略和回测不读取 raw

`raw` 中可能包含错误、重复、冲突和未标准化数据。策略和回测只能读取：

- `market.daily_bar`
- 已有的 `factor.*`
- 已有的 `strategy.*`（产物位于独立研究库）

### 6.3 market 数据必须可追溯

`market.daily_bar` 需要记录：

- 最终采用的数据源。
- 参与对账的数据源数量。
- 质量评分和质量状态。
- 选中的 `raw` 记录 ID 或关联关系。
- 是否人工修复。

### 6.4 人工修复必须审计

人工修复不能静默覆盖。每次修复必须记录：

- 修复字段。
- 修复前值。
- 修复后值。
- 修复原因。
- 修复人。
- 修复时间。
- 关联问题或来源。

### 6.5 采集时点准入：盘中快照不得标 trusted（2026-11-11 新增）

`trusted` 的含义是「这根 bar 是一个完整交易日的终值」，不是「数值看起来合理」。因此质量服务除数值校验外，还要校验**采集时点**：

- 判据是 `raw.daily_bar.imported_at`，不是 market build 的运行时刻。
- 若 `imported_at` 早于该 bar 自身交易日的 **15:30 Asia/Shanghai**（15:00 收盘 + 定稿缓冲），该 bar 记为 `suspect` 并附 `INTRADAY_SNAPSHOT` 问题行，同一交易日另记一行 `INTRADAY_SNAPSHOT_BATCH` 给出处置动作。
- 与该 bar 自己的交易日比较，而不是与「今天几点」比较：次日早上补抓前一日完整时段是合法回填。
- 缺失 `imported_at` 不降级——查不到采集时间不等于盘中采集。

理由与完整推演见 `20261111-0300-intraday-snapshot-guard.md`。一句话：盘中快照数值自洽，只有出处能证伪它；而一旦以 `trusted` 进入估值锚或因子截面，错误不会报错，只会静静算出一个自信的结论。

## 7. 模块边界

建议代码分层如下：

```text
backend/app/
├── api/            # HTTP 接口，只调用 service
├── data_sources/   # CSV/API/QMT/AKShare 等来源适配器
├── services/       # 导入、清洗、校验、对账、修复流程
├── repositories/   # 数据库读写、upsert、查询
├── models/         # SQLAlchemy ORM 模型
├── quality/        # 数据质量规则、评分、校验器
├── scheduler/      # 定时任务
└── database/       # Base、Session、schema、连接
```

依赖方向：

```text
api / scripts / scheduler
        ↓
services
        ↓
repositories
        ↓
models / database
```

`data_sources` 只负责获取和初步解析外部数据，不负责写 `market`。

## 8. 示例闭环：CSV 与 API 冲突

场景：同一只股票同一天，CSV 收盘价为 `10.25`，API 收盘价为 `10.80`。

处理流程：

1. CSV 导入生成一个 `raw.import_batch`，数据写入 `raw.daily_bar`。
2. API 导入生成另一个 `raw.import_batch`，数据也写入 `raw.daily_bar`。
3. 标准化后发现两条记录的 `symbol + trade_date + adjust_type` 相同。
4. 对账服务计算价格差异并写入 `market.daily_bar_source_compare`。
5. 质量服务生成 `SOURCE_CONFLICT` 问题，状态为 `open`。
6. 若差异超过阈值，不允许自动覆盖 `market.daily_bar`。
7. 人工选择可信来源或手工输入修正值，写入 `market.manual_correction`。
8. `market.daily_bar` 更新为 `manual_fixed` 或 `trusted` 状态。
9. 回测只读取修复后的 `market.daily_bar`，不直接读取 CSV 或 API 原始记录。

## 9. 后续演进

V1 稳定后已经扩展出的能力：

- 复权因子和除权除息事件。
- ETF、指数、行业指数统一建模。
- 因子工厂。
- 策略引擎。
- 回测系统。
- 组合和风控。
- Vue3 可视化平台。

日线数据中心的职责边界

- QMT/MiniQMT 等行情适配器只采集数据，仍经 raw 留痕与 market 质量校验。行情连接及研究结果不附带交易授权。
- 可选券商接入由 [P6](../plans/20261217-1454-quant-dimension-expansion-plan.md) 单独评审。模拟与实盘共用订单状态机，存储与 API 分区。真实订单默认关闭，须显式启用并逐单确认。
- 分钟线、Tick 和高频交易超出本日线链路范围。

## 10. 存储与工具边界

- 智能体Skill只提供专业方法，按需加载随代码发布的正文和Markdown引用，不执行任意脚本；身份与检查摘要落既有agent.db，业务事实仍取原服务。计划绑定包哈希，技能变化使批准失效并在后台重验；材料齐备不改变数据/研究资格，goal_verified保持false。见[技能决定](../plans/20261120-1233-agent-skills-and-evidence-loop.md)。
- 智能体研究分支继承所选提问之前的公开对话文本及来源位置。来源会话独立保留任务、预检、确认与技能证据；分支计划须从分支内用户原话核对关键参数。继承文本供模型理解问题，业务事实和证据继续从原服务获取。

- 智能体是既有业务 service 上方的受限编排入口，工具、模型输出和用户记忆均不成为 `market` 可信来源。独立 SQLite `data/agent.db` 保存有界会话/确认状态/显式记忆；第二阶段的结构化计划与批准复用会话 JSON。生成与批准不读写业务数据库，计划来源只是拟读取服务，用户字面输入核验不构成金融事实或执行授权。第三阶段显式执行复用原服务，写动作绑定计划/步骤/参数/预检身份逐项确认，后台与运维通用入口重验授权；执行JSON仅存有界检查点/摘要/ID，原事实不复制，见[阶段3决定](../plans/20261119-1457-agent-permissions-and-execution.md)。写执行默认关闭；后续采集和修复必须复用原 raw→market、预检、审计和复查，不提供直接改 SQL 或关闭无关质量问题的权限。参见[整体需求](../plans/20261119-1049-agent-overall-plan-and-sqlite.md)和[阶段2决定](../plans/20261119-1405-agent-reviewable-plans.md)。

- 智能体恢复仅核对原任务与原产物身份，不重新采集、不重算收益、不补造旧产物血缘。参数、数据资格及金融门失败不自动重试；partial/failed/unknown不推进下游，核验verified不提升研究资格。只读瞬时失败的三次上限与绝对截止期保存在SQLite检查点，取消不声称回滚已开始业务。见[第四阶段合同](../plans/20261119-1448-agent-recovery-and-evidence.md)。
- 单股腾讯报价是经过逐项确认的来源观察，原始快照和采集批次留在 `raw`。聊天展示采集时点、结果状态和来源引用。通达信对账查询复用已有市场对账事实；可信发布和研究资格沿用各自闸门。见[数据源导入策略](../data/source-ingestion-policy.md#1-支持来源分类)。
- [行业基金日线](../data/20261228-1217-industry-etf-evidence.md)与[换股观察](../data/20261228-1217-002013-exchange-evidence.md)采用固定研究版本。主库 `raw` 保存完整原件和来源时间，核对后在隔离内存通过既有模型和构建服务重建市场事实。日线须双源一致、质量检查通过、按日回读。研究只消费核验后的 `market` 投影。内存行号不能作永久来源，批次、原件摘要和临时市场摘要均须留存。 [老百姓分派](../data/20261228-1253-603883-distribution.md)仅在同日两条源记录完全匹配时，允许已核内存观察用于结算。 [三笔配股](../data/20261228-1319-main-board-rights.md)分别记录发行与除权结果披露日期，结果只供事后核对。 [深市转增](../data/20261228-1404-sz-grants.md)只在隔离市场核验七位公告金额及转增分配方式。

存储已从 PostgreSQL 单库切换到 DuckDB 分层湖（clean cut，不搬运历史分析数据）。当前实际形态：

- 主 DuckDB（`backend/data/stock_master.duckdb`）经 SQLAlchemy ORM 承载 `raw -> market -> factor`、`portfolio/risk -> trade` 与控制面（物理表如 `metadata.job_log`，历史逻辑域称 `system`）。`strategy` 回测与训练产物存独立 `data/research.duckdb`，手工真实持仓账本存 SQLite `data/positions.db`；估值仍消费主库可信行情。`daily_loop` 编排器实际读写的是这一路径。可信性仍由数据契约、质量校验和血缘语义定义，不因换库而放宽。
- `backend/app/lake` 是 Parquet/DuckDB 温层工具（`curated/prices_qfq`、`fundamentals_pit`、`factor` release）。`curated/prices_qfq` 已接入 `daily_loop`：置真 `factor_reads_curated` 且 `adjust_type='qfq'` 时，先从 warm history + control hot window 构建临时数据集，因子通过绑定该临时路径的 `CuratedDailyBarReader` 计算。发布闸门通过后先切换正式目录并暂留旧树，两条 release 激活事务提交成功后才回收旧树；激活或提交失败则回滚数据库并恢复旧树，新树退回暂存供诊断。关闭开关时仍走 ORM。其余 curated 数据集仍由离线脚本驱动。
- `lake.release` 的新 ID 对内容及不可变血缘共同取 SHA-256：数据集、checksum、schema、日期范围、行数、父 release、代码版本和元数据全部参与。相同事实幂等复用；已存在的旧短 ID 若所有不可变字段相同也复用原行，避免升级后首次重跑重复登记。相同内容若父链或代码版本不同则形成新 release，旧行不得重写。已拒绝的 release 不得靠重跑或激活翻为可信。旧短 ID 保留供历史引用，不做启动迁移。
- 容量边界：本机只保留各职责的必要事实，不自动复制整库。`curated/prices_qfq` 的旧物化目录仅在发布切换期间临时存在，发布失败恢复旧目录，发布成功删除本次明确替换的旧目录。普通构建不按名称或年龄自动清理历史暂存、替换或备份目录；清理前必须核验活动任务、当前读路径、manifest/行数和研究审计引用。温层 `exported` 的有效父链、增量层和被研究/审计引用的 release 必须保留，不能按时间直接清空。
- 持续写入边界：HiThink API 的回看窗口和公司行为 dump 重跑按同源业务键与内容版本幂等写入 `raw`，旧值修订仍新增版本；可信日线只有字段或选中来源变化时才更新。离线 Parquet 分区压缩经行数核验后切换，旧文件只在成功发布后回收。主库必要的新交易日与有效温层 delta 仍会随事实增长，不能用按年龄删 raw 或有效 release 伪造容量稳定。
- `export_warm_layer.py` 逐表校验失败即停，只在所有选定表通过后原子写可消费的 release summary；失败时尝试删除本次未发布目录，重用已存在 tag 会直接拒绝，不覆盖既有事实。硬中断或删除受阻留下的无效目录需后续核对清理；旧版本清理仍需检查 active、父链及研究引用。
- 东财研究估值历史采集同样拒绝覆盖已发布的 release tag，发布前检查成功父链和深度。当前研究温层是估值历史明细的权威数据；该流程的 `raw.vendor_snapshot` 仅留页哈希、行数及抓取时间，不足以从 raw 重建已删除的 Parquet 明细。
- 估值筛选全量 JSON 只供最新工作台与当前跟踪使用；每次发布保留最新报告和冻结 cohort，旧任务日志保留摘要及快照哈希，清除旧文件引用后回收旧 JSON。历史全量报告无法精确回看是用户接受的容量取舍；原始供应商证据仍在 `raw`，此清理不改变 PIT/质量状态。
- `libs/hithink_sdk/marketdb` 是独立 DuckDB SDK/toolkit，适合 notebook、离线研究和 HiThink dump 使用，不直接等同于后端 `market` 可信层。

分层存储最初决策见 `aiDoc/relations/20260722-1721-tiered-storage-architecture.md`；当前还包含 [SQLite 账本例外](20261023-1925-position-ledger-sqlite.md) 与 [独立研究库](20261024-1427-research-database-split.md)，不再以早期“纯单库、无 SQLite”描述全部存储。`curated/prices_qfq` 已接入 `daily_loop`（`factor_reads_curated` 开关），`fundamentals_pit`、factor release 与完整 Parquet release 发布/校验仍属后续切片。

### 共享 JSON 正文迁移

主库中的原始快照、因子诊断和运行参数可使用[同一份内容字典](../modules/schema-plan.md#原始快照与因子运行的共享正文)。仅完全相同的 JSON 文本复用。无外部存储服务或文件级压缩。全新控制库在初始化时建立该布局，已有原生库仍按旧方式读写，须离线迁移。

从 `backend/` 运行 `uv run python -m scripts.maintenance.deduplicate_json` 预览。停下主库读写与研究回放，确认无 WAL，预留至少 32 GiB 及源库大小的四倍可用空间。

1. 加 `--prepare` 构建唯一的同目录 `.json-candidate` 文件。指定 `--restore` 为回到原生表的方向，准备与发布时方向须一致。主库写锁保护各阶段，临时溢写限 16 GiB。
2. 检查输出的源库与候选库 SHA-256、行数及大小。核对所有表、索引、默认序列、视图、原有归档引用和冻结研究依赖。两个变更表按 ID 核对每列，JSON 按原文摘要比较。未通过不得切换，主库仍为原件。仅当确认候选为本次未发布产物且无 WAL 时才可清除它。
3. 加 `--publish <候选库SHA256>` 再次校验并原子替换。完成后复查 ORM 读取、归档、研究输入和现有锁。不自动保留旧主库。反向迁移恢复逻辑数据，不能还原原文件的物理哈希。

冻结研究快照 131 的既有 READY 只读入口另接受这一次已核验的主库指纹对。原始文件 7,892,119,552 字节，SHA-256 为 `6938b27fbd1952a6e18326c819336e10e9e4e10be18f6a5bd67ddabbdcd051c7`。对应共享布局 4,282,658,816 字节，SHA-256 为 `334fb44fdcd6e1a945da7b6a5634112f3da3626ac903a87ed061c3808e59ee7f`。原始清单、湖文件与 PIN 保持不变，进入和退出时核对实际依赖。其他变化仍须重新审查，新建、续迁不能使用该例外。

### 共享快照 131 的物理文件

限定在已封存的 `research_lake/20261226-v1`。旧发布 ID、摘要、目录、父链与 manifest 表示当时的逻辑版本，`.ducklake-131` 标记指出实际文件由固定 READY 清单寻址。应用验证清单、catalog、无 WAL、文件成员与摘要。持久视图通过显式文件列表读取，经 DuckLake 131 只读快照逐列对照。严禁修改、清理或重写该代湖文件。湖、同目录清单和主库须一起保留。

- 前复权发布 `f00314ac…` 共 10,611,926 行，证券状态 11,241,099 行。新行情发布替换原逻辑目录，自然停止使用该标记。
- 因子控制档和 `20261222-1540-coverage-refresh` 共用同一组 42,853,738 行。只选 2026-09-30 至 2026-12-21 有运行 ID 的记录，并排除 390、391、462、1249、1250、1323、1414。范围只适用于这一份已验证快照，不能用于未来导入。历史研究记录不变。
- 从 `backend/` 离线运行 `uv run python -m scripts.maintenance.share_ducklake --prepare`。仅接受指定前置库和完整输入清单。核对候选 SHA、行数及公开读取，按代码中已评审的完整新清单指纹验证，再传 `--publish <SHA256>`。切换时停止读写任务。仅既有 READY 131 允许新完整输入指纹，未放宽新建和续迁条件。
- 本机已核验的候选主库为 3,717,738,496 字节，SHA-256 为 `280254b94017f13cf0042c01712c306f625f436363a38b1f754126006c4dc2d1`。绑定后的完整依赖摘要为 `a849a71b91e70a0d82cec810548db9e315b74208433a2ead0a82740942397da5`。后续正常写入将改变该身份，不能沿用冻结重放授权。
- Windows 发布可加 `--wait-seconds N` 等待读取结束。长时间只读比对不占用写锁。两把写锁内保留原件到重开验证结束。成功后保留 `data/ducklake-131-transition.json`，仅退役按清单验证的旧文件。若中断留下 `.retiring-131`，停止所有读写，核对新旧主库摘要、目录、标记与清单。未验证新布局前须恢复原件，禁止按目录清理。后续折叠仅替换独占增量，普通恢复只恢复控制表，温层仍引用湖。

### 第三期共享历史与原始证据

- 在 `backend/data/shared_lake/v3` 下单独封存 DuckLake 快照 21。历史文件按清单逐个绑定，关闭小表内联，新写湖文件为 UNCOMPRESSED。只读研究快照 131 的内容和原有选择条件不变。两份清单、目录、数据文件、首份日线原件、发布元数据和业务库须配套保留。主库、研究库与两个 SQLite 库继续承担各自的事务和审计职责。
- 3A 将 8,239 份可逐字节还原的原文拆成证券条目、有序观测、状态序列、修订对象与正文引用。主库热表按摘要命中后再核对正文。历史正文 ID、业务引用和精确 JSON 表示不变。视图定义、字典编号或依赖不符时拒绝读取。见[表结构](../modules/schema-plan.md)。
- 3B 将 20261027 原始日线还原为首份供应商原件、批次常量、额外引用和差异行的组合。保留旧批次和空 ID，不把可见顺序当作观测顺序。原件始终由原始层拥有，数据源、缓存和增量规则见[采集策略](../data/source-ingestion-policy.md)。
- 3C 的 10 个行情、复权、因子和财报旧层以快照 131 为底，按已验证的成员、排除键及旧值还原。加上 3B 共 11 层、42,829,649 行。层目录的 `.shared-v3` 绑定到固定 READY 和逻辑路径，按原发布顺序覆盖。原 manifest、导出摘要和回放指纹继续标识原始分区，核对实际依赖后才能引用。SQL 与 DuckDB 版本亦固定，升级先复验。对此次验证集以外的历史不推断成员。
- 空 ID 不能作为去重键。20261111 的 0215、0250 两个版本各有 27,841 条空 ID 日线，逐列证明均为 5818 批次的再次导出。只有完整基线和实际分区摘要匹配时合并视图才省去这些重复行。独立版本及原始文件仍可逐层读取。
- 增量导出按业务键逐层查找最近父版本。判重前检查父链成功状态、分区校验值及检查点内容摘要。仅在键唯一、类型及全列值相同的情形继承，修订回到更早的值也要写入。完全继承的表不生成新目录，汇总中的 `inherited_rows` 记录继承数。快照仍是独立完整的逻辑表。
- 普通发布只复用同一表同一相对分区下、已成功发布且大小和 SHA-256 完全一致的文件，采用同卷硬链接。各版本保留独立清单。禁止原地改写已发布文件，修订必须使用新发布路径。容量按文件身份去重计算。
- 离线维护从 `backend/` 运行。`vault_build.build_part` 按 evidence、vendor、versions 顺序创建候选。`vault_control.prepare` 逐表比对类型、行数及带重复数的全部值，核对主库正文、引用、DDL 和其余表。独立核对候选、版本清单和 SQL 摘要后才允许 `scripts.maintenance.publish_vault --publish <READY文件SHA256>`。按指定原库和前置清单执行一次，禁止在已封存目录追加。主库后续写入会改变源身份，不自动授权冻结研究重放。
- 切换等待空闲、持构建锁和两把写锁。同卷移动原件后核验实际读取清单，再写 `data/shared-v3-transition.json` 并清退。普通异常在回执提交前逆序还原。硬中断出现 `.retiring-v3` 时停止服务、保留现场。未提交时按 READY 中排序的层名、旧 manifest 和原库摘要逆序核对恢复。已提交时先验证现库、绑定、硬链接和回执，再处理回执明确列出的未清退原件。摘要不符或身份不明时停止，不直接删除暂存目录。

本次切换回读时，主库为 2,712,154,112 字节。清退 1,565 个旧分区，486 个相同分区共享文件，计入新湖和回执后净减少 2,371,988,065 字节。绑定后的完整依赖摘要为 `db2ff8fb1406a99ac4e9191b7f6b3a57d9f1c06184062c1c9270a125b150312c`。普通入口重放 3,360 个账户，与 `20261229-0703-lake-source` 及 `20261229-0811-lake-control` 两份基准的输入证据、1,288,131 条逐日记录校验链和结果一致。这里只验证存储切换等价，不改变研究资格。

### 第四期早期版本去重

- 4B 的 `shared_lake/v4b` 快照 1 固定六张无压缩成员表。`20261021-1800/raw/daily_bar` 复用同次发布的行情和第三期固定原始层，按批次、原 ID、例外及原始格式还原 10,995,458 行。旧 13 因子从 `20261024-selfevo-seg2022-ext16` 取值，按旧名称、版本、运行 ID 和时间保留 5,978,366 行。后版提供相同的物理值，不参与旧版选股或时点资格。
- 主库、研究库、原清单、检查点及快照 131 不改写。以文件清单、读取 SQL 摘要和引擎版本校验依赖，缺失即中止。保留版本使用 `release_dependencies`，含物理提供方及其父链。发布与研究验证使用 `release_sources`，仅含原逻辑链和检查点。新增发布继续按完整行和当前父层判断继承，改动使用新版本。
- 从 `backend/` 运行 `scripts.maintenance.legacy_layers --prepare`，分年核对列类型、行数、重复数、分区年月及原始 JSON 字节。只允许向空目录构建，未封存的完整候选可用 `--verify-existing` 重新检查。核对源、候选与完整依赖摘要后在空闲窗口使用 `--publish <READY文件SHA256>`，取得构建锁和双写锁，回读后写 `shared-v4b-transition.json`。
- 本地已核对 353 个旧分区，退役 338,651,828 字节，含新目录、标记与回执后净省 323,166,094 字节。迁移前后 485 个交易日、13 个因子、6,300 组 IC 和秩 IC 摘要同为 `a3f5fbcb27c074304a56c20539c6e392f6cda1e90938ba7933a191d93237e420`。主库、研究库及既有 139 份回测文件摘要未变。
- 回执前普通失败逆序恢复。硬中断保留 `.retiring-v4b` 并停写。无完整回执时按 READY 的层名排序核对 `layer-0`、`layer-1`、清单与标记，恢复原目录并复核前置摘要。已有完整回执时核对发布后摘要和所有依赖，再逐一比对剩余旧件大小和哈希，仅清退已核实名单。遇到未识别文件或摘要变化立即停止。

### 第四期原件与参数

- 4A 以 4B 为父代。原始文件只按可逐字节还原的边界拆分。PDF 保留原文件流、其余字节和排列次序，JSON 保留原始 UTF-8 的空白、转义、顺序和重复项。只把可逆的单字段 PDF 封装转为二进制，读取时恢复原 JSON。原始层、因子运行及既有快照的业务 ID、批次与时钟不变。
- `shared_lake/v4a` 快照 1 保存封存的 PDF、响应与参数及各自的重复片段字典，未启用额外压缩。第三期结构化证据继续引用原文件。主库只登记封存正文的 ID、摘要和存储方式。新到内容先按摘要查找，命中后逐字节核对。不同版本保留各自引用，复用已有片段，新增片段及引用同事务写主库。回滚时不遗留字典项，已封存文件不追加、不改写。
- 从 `backend/` 运行 `scripts.maintenance.originals --prepare`，中断后完整的未封存产物可用 `--verify-existing` 重验。核验每份原件、每个正文 ID、每条原始快照和因子运行的实际返回值及其他表全量数据，独立重建并重开空目录结构进行比对。固定代次与研究输入摘要后，空闲时使用 `--publish <READY文件SHA256>`，同卷替换并确认新库读回成功才退役旧库。
- 本地已核对 2,563 份 PDF、25,403 份 JSON 响应、619 份参数及 8,239 份第三期结构化正文，共 36,824 个正文 ID。按业务 ID 比对 36,332 条原始快照和 3,624 次因子运行的公开值，另核验 51 张保留表、索引和序列。主库由 2,712,154,112 降到 641,740,800 字节，计入封存目录及回执后净省 297,135,320 字节。
- 4A 和 4C 回执前普通失败逆序恢复。硬中断发现 `.retiring-v4a` 或 `.retiring-v4c` 时保留现场，停止所有新写入。核对相应 READY 中的旧库与候选摘要、`stock_master.duckdb`、暂存原库及 `shared-<代次>-transition.json`。无完整回执时按摘要将未提交候选放回候选位置，恢复原主库并重验旧输入。回执完整时先复核现库、全部依赖和输入摘要，方可清退已核实的旧库。身份或摘要不符时保持停写。

### 第四期控制面历史与原始记录

- 4C 以 4A 为父代。主库的六类行情与财务表保留原有名称、字段和 ID，历史行从已核对的快照 131 和第三期版本投影还原。日线取退市补齐版本并合入已核实的额外尾部，复权因子和财报取固定刷新版本，估值、财务指标及财报修订取封存成员。历史数据更正、同日多来源顺序和回测输入不按最新标签重算。
- `shared_lake/v4c` 快照 1 将三个既有发布批次的四组、共 46 个原始日线和财报文件登记到 DuckLake。只使用已验证的控制窗口及明确的行号范围。外部文件原位保留，不复制、不重写。即使活动指针改变，`WarmLayerStore.release_dependencies` 仍须保留这些实体和清单。读取发布链仍按 `release_sources` 的父子语义，不能把保留依赖额外拼进当前版本。
- 八个公开视图合并封存历史和本地事务增量。普通更新按键处理实际命中的行，未改动的行在提交前重新引用历史。批量复权只变更发布标签时只保存标签和时间。重复采集以逐字段和原文字节一致为前提，按 ID 保留批次与采集时间。更正先解除相关引用，回滚恢复全部记录。封存文件只读，新增独有事实暂存主库，不双写第二份湖文件。
- 在 `backend/` 用 `uv run python -m scripts.maintenance.market_history` 的 `--prepare` 构建候选，已有完整未封存目录使用 `--verify-existing`。核对成员文件、全表双向差集、原始字节、唯一键与序列、估值并列顺序及财报口径，独立重建目录并重开验证。固定 READY 和研究清单摘要后，用 `--publish <READY文件SHA256>` 在读者退出且持有写锁时切换。中断恢复与 4A 相同，未核实前禁止重建空库或继续写入。
- 在封存的 4C 输入尚未发生业务变化时，运行 `uv run python -m scripts.maintenance.verify_history_replay` 复核默认读取路径，加 `--lake` 复核快照 131。两次均只读重放 7 个窗口的 3,360 条账户记录，按两份既有归档核对批次、日历、逐日状态和中断原因，不产生新的回测副本。

### 第五期历史版本复用

- 5A 只改变四个旧层的物理读取。11 月 11 日 02:15 的因子、复权和原始日线使用 02:50 的相同内容，日线保留空 ID 和 ID 不超过 11275687 的行。只有已含 10 月原批次的读取链才跳过已核实的匿名重复。旧清单、采集时间、版本资格和行数不变。
- 10 月 22 日的旧因子从两年版按证券、因子和日期范围读取，应用一条原值例外并恢复原版本和时钟。供体仅进入保留依赖。读取校验文件哈希与投影指纹，缺失或混放文件立即停止。见[切换和恢复](system-map.md#第五期历史版本切换)。

5A 的[原位登记](system-map.md#历史文件目录)以物理文件身份去重。发布链、原始供体与失败证据分开寻址。目录里的文件集合不能用作交易、策略或回测的直接输入，须按原始发布范围、可信状态和时间资格查询。

### 控制面大表归档

控制库的 `factor.factor_value` 与 `market.security_status_event` 可由原生表切换为[同名视图](../modules/schema-plan.md#控制面大表的两种物理布局)。独占历史或共享布局下的增量文件位于主库同目录的 `control_parquet/`，增量写入 DuckDB。文件名按代次固定，按清单精确读取。研究层固定 tag、温层父链、`lake.release`、原件和研究库的职责不变。历史修订必须经仓储在同一事务屏蔽旧行并写入新值，手写 SQL 不得绕过仓储向热表补录。

在 `backend/` 停止后端及读写任务，再选择以下命令。新库启动不自动归档。

| 操作 | 命令 |
| --- | --- |
| 检查行数、现有文件校验值和可用空间 | `uv run python -m scripts.maintenance.parquet_control_plane` |
| 首次归档，或将后续增量重新合并到 Parquet | `uv run python -m scripts.maintenance.parquet_control_plane --apply` |
| 将当前有效数据全部恢复为 DuckDB 原生表 | `uv run python -m scripts.maintenance.parquet_control_plane --restore --apply` |

迁移独占主库写锁，拒绝有 WAL 的库。先只读检查业务键、ID 与序列，复制 schema 后只在同盘暂存一份目标库，排序临时空间上限 16 GiB。发布前重开候选库，比较各表列、索引、默认值、序列、行数与每行全值，核对文件行数、归属和 SHA-256。最后检查源库未变并原子替换。反向迁移需容纳重建后的大表及全部索引。反向迁移只改变存储布局，不撤销归档后提交的业务变更。

发布前失败时原库仍有效。发布后只回收原清单中由本库独占且已替换的文件。硬中断或文件占用可能留下 `.parquet-build-*` 或未引用分片，先核对活动任务、当前库的 `control_archive.files`、视图、哈希与引用，禁止按目录年龄删除。归档采用绝对路径，移动仓库前先回迁。仅复制主库文件无法生成独立数据集，缺失分片时应停止写入并恢复原文件。旧 `compact_control_plane` 与 `slim_metadata_db` 拒绝处理视图库。

### 10.1 研究读路径（2026-10-22 新增）

回测与因子研究的**读**路径已经可以直接读温层 Parquet，**写路径仍然只走 ORM**，控制面不因研究读而变大。

- `app/repositories/research_read.py` 的 `WarmResearchReadRepository` 是 ORM 仓库的只读孪生实现，暴露 `list_daily_bars` / `list_factor_values` / `load_execution_calendar` / `coverage` / `total_trading_days` / `max_exported_date` / `tradability_coverage`。日线读取时会用 `app/market/price_limit.py` 补齐 `limit_up` / `limit_down`（对缺少供应商限价的记录推导，不据此声称历史状态证据完整）。
- `app/services/backtest.py` 与 `app/services/strategy_research.py` 通过 `_research_read()` / `_factor_read()` 上下文管理器切换数据源，`research_read_source=warm|control`。**单元测试固定用 `control`**（`tests/conftest.py` 设置 `RESEARCH_READ_SOURCE=control`），否则临时测试库无法自己 ATTACH 自己。
- 两道 fail-closed 闸门：`research_min_trading_days`（默认 200，release 被截断时直接失败）与「窗口末日不得超过 `max_exported_date`」。不要为了让回测跑起来而调低它们。
- 回测和策略研究入口显式使用 `attach_control=False`，纯 Parquet 读取避免 DuckDB 句柄冲突。公司行为与日历另走 ORM。冻结研究输入还要固定 release tag。指定 tag 并附加控制库时，仍沿用旧的表级日期尾窗，不能视作冻结快照。
- `WarmLayerStore.connect()` 默认附加控制库。未指定 tag 时，连接只解析一次最新成功父链。日线、复权因子、因子值、财报按各表完整业务键合并，已发布同键优先，控制库只补缺键，包括早于导出末日的补录。修订同键仍须经受控 delta 发布。原始日线仅对非空 ID 补缺并检查可比字段冲突，旧版空 ID 可能折叠，不能用联读总数认证 raw 完整性。
- 日级前复权重算显式启用 `live_control=True`。同键采用本轮控制库因子，历史前缀通过独立归档视图与控制库在重叠日换算。暂存文件通过[复权校验](../data/quality-validation-and-repair.md#47-复权口径)后才能交给因子服务。该路径不会改写温层父链。
- 子 release 只发布变更表，其余表通过 `WarmLayerStore.base_release_tag` 从父 release 继承，避免每次复制约 700 MB Parquet。
- release 中每张表显式标记 `snapshot` 或 `delta`：snapshot 完整覆盖祖先同表，delta 与祖先按业务键合并且新层优先，禁止父子 `UNION ALL` 产生重复事实。导出目标目录已存在时 fail-closed，必须换新 release tag；失败 summary 的 `all_ok=false` 不会成为最新事实源。
- 控制面 CTAS 收缩不保留序列/default；`initialize_database` 与收缩脚本会按保留表最大 ID 重建模型序列并恢复列默认值，避免收缩后重复 ID 或下一次 ORM 写入失败。

温层研究读取缺少上限的股票日线时，可用当日自身 `pre_close` 按交易日与板块推导双边价带。严格状态审计在推导前另存原始边界。相邻收盘推算只用于单列敏感性场景。指数不套用股票价带。比例、生效日和例外见[日线契约](../data/daily-bar-contract.md)与[创业板历史修正](../research/20261228-0118-chinext-historical-limits.md)。

任何会进入策略、回测、组合和持仓推演的生产数据，仍应以经过质量校验和血缘追踪的 `market` / `factor` 层为准。

API 启动后的日线维护由 `scheduler/auto_data_sync.py` 的后台线程执行，调用
`services/auto_data_sync.py` 编排参考数据刷新、HiThink dump 幂等导入和可信日线构建。
全量 dump 的集合式 market 构建只负责可直接判定的基础行；存在第二来源、量额缺失或一零一正、停牌/非法 OHLC/负量额等硬拒绝、价格连续性/极端涨幅警告、以及 raw 早于自身交易日 15:30 上海时间采集的日期，必须在同一事务提交前回到公共质量与对账服务，保证批量和逐行路径产生相同的可信状态及问题证据。近期 QFQ 补采在下载前分页生成分类计划，只自动处理确认缺行和量额不完整；状态未知、上市日未知、状态冲突与其他 suspect 保持未解决，部分结果不得记为完整成功。
批量日线构建在存在任一独立 raw 或历史冲突的日期会再次执行通用多源对账；
真实冲突使已有非人工修复的 market 行降为 `suspect`，保留数值和 raw 血缘，
不再提供给可信读取。通达信目前承担独立对账，不承担主源接口失败时的自动切换。
首次使用历史包建立处理基线，之后按成功任务水位与近期包实际窗口判断增量或历史回补，
通过 `JobLog` 留痕；任务失败不推进水位。原始记录已经存在时仍可恢复缺失 market，
已人工修复的数据不被自动覆盖。自动链在未复权日线通过最新日股票覆盖闸门后，只继续到版本固定的 QFQ、curated 价格与因子值；不触发研究结论、组合或交易。因子族没有上游数据时记为 `empty/partial`，不得用零值补齐。
生命周期任务不阻塞 API 启动，退出时等待当前任务结束；单 worker 部署，避免并行写库脚本。

价值研究另设独立的晚间输入准备链。它先要求同日 `auto_data_sync` 成功且 SH/SZ/BJ 日历齐备，再将东方财富估值与业绩报表 ROE 的每页原始响应写入 `raw.vendor_snapshot`，批次记录在 `raw.import_batch`。目标交易日取上海本地当天且仅在 21:00 后采集，分页及发布前再次检查日期，跨午夜不发布；当前 clist 接口不可用时，只能从供应商标注**同日** `TRADE_DATE` 的估值分析分页退回，仍须与可信未复权收盘价相差至多 0.01 元。ROE 使用已公告的加权平均净资产收益率，季度初空报告期向前查找，保留报告期、公告日、披露时刻与原始页哈希；没有完整首次可得和修订版本证明。分页总数、去重、沪深北各自的证券及日线覆盖、供应商市场码、价格、有效 PE/PB 与 ROE 覆盖验收通过后，才写入带 `_research_batch_id` 的研究观察行；通用估值因子、市值读取和晚间 ROE 因子写入均与之隔离。失败批次保留供审计。旧东方财富估值直写入口已禁用。午夜报告要求同日成功准备任务和绑定的 raw 批次，缺输入时阻断，不使用旧日估值；该报告不获得历史 PIT 或自动执行资格。证券参考数据本身也先入 raw，HiThink 上市日低覆盖时有限重取，未知 ST 仍逐股阻断。

指定历史交易日的补采另走东方财富估值分析日期接口，独立批次只写 raw 和任务日志，逐页保存原始 JSON、响应哈希与真实 UTC 观察时间。供应商 `TRADE_DATE` 是其数据标签，不证明该版本在当日已可得。当前通用估值因子按交易日期消费未标研究隔离的 `market.valuation_snapshot`，因此历史补采在可得时间和修订血缘落地前不得发布到 market、factor、筛选或回测。

**估值历史研究层（2026-10-26）**。上一段的禁止针对的是「发布到 `market` 可信层」，研究层另有落点：估值历史补采发布为温层 Parquet 研究表 `research.valuation_history`，由 `scripts/ingest/eastmoney/collect_valuation_history.py` 执行，判定标准见 `aiDoc/modules/schema-plan.md` §17。它按交易日逐日通过双闸门才发布——价格与可信日线**零容差**逐笔一致，且供应商股票池覆盖可信个股池不低于 95%（分母只含 `security_type='stock'`）；任一标的不符或同一 `(symbol, trade_date)` 出现重复，该交易日即被拒收。供应商分页必须用复合排序 `sortColumns=TRADE_DATE,SECURITY_CODE` + `sortTypes=1,1`：只按 `TRADE_DATE` 排序时服务端对同一交易日内部的行序不作保证，实测跨页重复 571 键并同量丢行，会以「覆盖率不足」的形式伪装成供应商缺数据。

该表的全部行 `pit_verified=false`：它们是今天对历史日期的观测，不是当时可知的证据。字段级判定为 `close` / `pe_ttm` / `ps_ttm` / 股本市值类为真 PIT，`pb_mrq` 按报告期末切换、最多前视 120 天因而**不可**作为可交易证据。消费路径是 `WarmResearchReadRepository.list_valuation_history` → `scripts/factors/compute_value_factor_ic.py` → `factor.factor_profile`；ORM 孪生 `app/repositories/research_valuation.py` 读控制面 `market.valuation_snapshot`，两处刻意的不等价（`pb_mrq` 报 `None`、`pit_verified` 报 `true`）由测试固定。**ST 历史时点仍不可得**——供应商历史行的证券简称是**当前值**（2018 与 2026 变化数均为 0），字段因此直接不取；该结论只约束证券简称本身。**行业时点已补齐（2026-11-11）**：同一「历史行只有当前值」的缺陷曾把行业也判为不可得，那只否证「用东财 `BOARD_NAME` 反推」这条路；现由 `market.security_industry_history` 的申万时点区间修复，行业因子读数按生效区间回推、缺区间显式回退当前标签（行业族与财务族把回退标的写入运行元数据，估值行业内分位与截面中性化路径只回退不记录），详见 `20261111-1810-industry-point-in-time-history.md`。详见 `aiDoc/data/20261026-valuation-history-backfill.md`。

**归档股本只读核验**。显式开启 `--review-archived-shares` 后，[采集侧](../../backend/scripts/ingest/eastmoney/valuation_share_evidence.py)独立查验既有单日证据，要求整日未发布、交集收盘完全相等且双向覆盖均达到 95%。[研究侧](../research/20261228-1745-archived-shares.md)仅接收受限股本观察与核验摘要，单列换手代理，不替代已发布结果。晚到观察保持 `pit_verified=false`，无写入和自动晋级路径。采集期间可[只核对已发布日线及股本字段](../research/20261228-1939-stock-publication-gaps.md)。该查询不读取原件、主库日历、身份或公司行为，不计算因子。

[五分钟样本对账](../research/20261228-1816-intraday-impact.md)由采集侧核对单日请求和归档，只传递回执及日汇总。研究入口使用固定温层逐项核对，不能把一致的原件认作已发布分钟行情。分组均价、[十五日波动带](../research/20261228-2002-intraday-noise.md)和[二十日价量相关性](../research/20261228-1845-intraday-correlation.md)与归档隔离，无原件到指标的通道。

### A 股公司行为日期补证据边界（2026-10-27）

同花顺调整事件已提供 A 股除权除息日、每股现金分红与送股比例；此处补采同一事件的登记日和派息日。

自动同步每轮结束时，可独立于当轮日线结果按缺日期证券限量抓取公司行为证据。每次来源尝试独立建立 `raw.import_batch`，将完整响应、UTC 观察时间、供应商版本与内容哈希保存到 `raw.vendor_snapshot`；同内容重采保留批次但不重复保存快照。失败只影响证据采集结果，不回滚已通过认证的价格/因子发布。采集所得是晚采历史原始证据，未完成公告时间、实施日期、金额单位和跨源事件配对的校验，不进入 `market.corporate_action`，不改变策略/回测的拒绝门槛。

### 多源证据兜底（2026-10-28）

公司行为、换手率和退市名单现由各自的 Service 按字段契约兜底，手工入口与自动同步复用同一 Service。分红顺序为 Tushare → 巨潮（AKShare）→ 东方财富（AKShare），东财缺派息日只能给部分证据；换手率按可信未复权收盘价核对后从 Tushare 切东财；退市名单从 Tushare 切交易所接口，其中上交所的“暂停上市日期”不能当退市日期。每次尝试保留批次、失败原因、接口和真实抓取时间，原始响应只进 `raw`。自动任务限量及冷却规则见 [专项导入与回补第 14–16 节](../data/20261227-2359-source-ingestion-events-and-status.md)；`market` 的字段级血缘和 PIT 认证尚未完成，这些证据不供因子与策略直接读取。
