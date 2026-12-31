# 数据源导入策略

[历史三表补采](20261230-0605-period-statements-and-market-coverage.md)仅入 `ashare_period_statements_v1`，不认证首发版本。

[历史文件目录](../relations/system-map.md#历史文件目录)只登记外部文件。原始同花顺下载、晚采估值和隔离证据不因登记获得可信资格。短期行情及复权下载沿用现有缓存路径，已登记的旧版保留固定硬链接，下载回到相同版本时复用原文件。

历史复用沿用[5A 固定成员](../relations/trusted-daily-data-center.md#第五期历史版本复用)。已核实的重复日线复用正文，原始批次、导入时间、空 ID 和原始报文字节保持不变。供体时间不参与旧版本可得性判定。

[增量发布](../relations/system-map.md#温层增量发布)按已验证父层的可见键去重。原始回执仅在封存供体和全部正文字段一致时引用，JSON 逐字节核对。研究估值仍先记原始页证据并通过价格、覆盖及重复键检查。仅观察时刻变化时保留新时刻，数值和来源沿用原件，`pit_verified=false`。无运行编号的价量因子同版本同值重算保留初次计算时钟，本次尝试记入发布汇总。版本变化、真实修订和带运行编号的记录不适用这一时钟例外。

当前研究补采采用显式 `current_research_catchup` 模式：只针对按上海三所日历确认的最新完整交易日，使用供应商按 `TRADE_DATE` 标注的日期接口，不将无日期 clist 的当前估值与昨日收盘拼接。逐页 raw 留痕后，必须重新验证证券归属、同日可信收盘价格、指标与分所覆盖，才能发布带 `_research_batch_id` 的隔离研究观察；失败保留证据和阻断原因。报告保存 `price_as_of`（价格日期）、`financial_as_of`（财务研究日期）、`analysis_at`（真实分析截止时刻）和 `observed_at`（真实采集时刻），均不得回拨；财务公告、采集和修订版本必须在实际分析时刻前可得。准备任务的复用须同时匹配观察模式与日期，不能借用同日晚间准备成功状态绕过补采校验。

此模式明确标注“当前补采研究观察，非当晚历史名单”，固定 `pit_verified=false`，不进入通用估值/ROE因子或历史回测。原 `same_evening` 的同日晚间采集约束保持；`collect_historical_valuations.py` 仍只写 raw，历史归档成功不自动触发当前补采发布。补采只完善输入，不放宽原有鲜度、基础数据、走势与盈利现金流研究门槛。

双低一高补数入口（2026-10-28）：`python -m scripts.ingest.prepare_quality_value_financials --all-market --workers 4 --skip-complete --output outputs/quality_value_financial_prep.json`。网络抓取最多8路并行，数据库只在持共享写锁的主线程中串行复用 `HithinkFinancialCollectionService`，保留raw、批次和财报修订。年度取4期、季度取7期；每阶段独立核对具体期末和三表覆盖，源未返回最近期则记incomplete，不能因请求成功宣称补齐。不可用季度指标接口与报表补采分离，不填零或用前期指标代替。证据齐备后用 `scripts.research.screen_quality_value_database` 只读导出覆盖及名单；raw历史估值仍只留证据，不自动转可信或认证PIT。

长时间补采依赖 `duckdb_write_lock` 的OS guard互斥：活跃写进程不因锁文件超过30分钟而失去所有权；进程崩溃后OS释放guard，遗留诊断可安全恢复。`.guard` 文件不可删除，不能混跑仍按文件mtime抢锁的旧版维护脚本；各维护进程须从同一更新后的checkout启动。

进度报告在Windows被读者短暂占用时有界重试原子替换；中断后在相同日期、范围、输出路径加 `--resume` 续跑未尝试证券并保留原阶段状态。重跑失败/不完整证券可另用 `--skip-complete` 不加resume，不能把未重试的失败状态改成成功。通用现金流比不向已识别金融行业映射，金融模型继续阻断。

本文定义 Stock Master V1 如何接收外部数据。核心原则：任何数据源默认不可信，所有来源必须先进入 `raw` 层，再经过清洗、校验、对账和修复后，才能进入 `market` 可信层。

## 1. 支持来源分类

V1 和后续阶段可能接入：

| source_type | 示例 | 说明 |
|---|---|---|
| `csv` | 本地 CSV / Excel 导出 | 首批优先支持，适合手工导入和券商软件导出 |
| `api` | 东方财富、新浪、腾讯等接口 | 稳定性取决于接口变化，必须记录请求参数 |
| `akshare` | AKShare 包装的数据接口 | 作为一种 API 来源，不作为绝对真源 |
| `qmt` | QMT / MiniQMT 本地数据 | 后续接入，需明确复权和本地缓存口径 |
| `manual` | 人工补录 | 只用于少量修复，必须审计 |
| `vendor` | 付费源 | 仍需校验和血缘追踪 |

聊天助手通过内置腾讯报价适配器（`backend/app/data_sources/tencent.py`）采集单只已登记的人民币 A 股报价。预检校验证券和内置报价协议就绪状态，实际请求显式携带交易所。每次确认执行生成独立 `raw.import_batch`，以 `tencent_quote_capture` 保存解析后的原始响应到 `raw.vendor_snapshot`。按来源、采集日和内容哈希复用同一快照，本次批次仍保留实际采集时间和原快照引用。批次、快照和终态任务同事务提交，恢复只核对原引用。采集时间与供应商报价时点分别对待，当前适配器未提供可核实的报价时点。陈旧或无效快照留原始证据并标部分完成，空响应或请求失败记失败。此类快照用于查看来源，可信日线、估值发布和因子仍走各自准入流程。

通达信对账工具按完整证券代码和交易日只读已有未复权 `market.daily_bar_source_compare`。空样本表示无对账记录。工具状态和调用路径见[智能体接口说明](../../README.md#智能体会话与可审阅计划)。

## 2. 总原则

1. 外部数据不得直接写入 `market.daily_bar`。
2. 每次导入必须生成导入批次。
3. 每条原始记录必须记录来源名称、来源类型、批次 ID 和导入时间。
4. 原始数据尽量完整保存到 `raw_payload`。
5. 来源优先级只能作为候选选择因素，不能替代质量校验。
6. 导入失败、部分成功、重复导入都必须可追踪。
7. 在[共享正文布局](../modules/schema-plan.md#原始快照与因子运行的共享正文)中，`raw.vendor_snapshot.raw_payload` 以实际写入的完整 JSON 文本判重，与因子运行诊断和运行参数共用字典。保留原文键序、空白和数值表示。不同来源、时间、批次的观察仍按各采集合同保留，业务 `row_hash` 的计算与用途不变，不能用它代替正文摘要。采集仍通过 ORM 写入。
8. 只有单字段标准封装 `{"pdf_base64": "..."}`、严格解码为 PDF 且重新编码能逐字节还原的正文才用 BLOB 存储。含附加修订信息、嵌套行、其他响应或不同空白的封装仍保存原文。证据类别由原始数据集、批次和引用列区分，不影响观察时间、可信状态或回测可见性。

## 3. 导入批次

每次导入都应创建 `raw.import_batch`。

建议字段：

| 字段 | 说明 |
|---|---|
| `batch_no` | 批次号，唯一 |
| `source_name` | 来源名称，例如 `csv`、`akshare`、`qmt` |
| `source_type` | 来源类型 |
| `dataset` | 数据集，例如 `daily_bar` |
| `file_path` | 文件来源路径，可空 |
| `request_params` | API 请求参数 JSON，可空 |
| `started_at` / `finished_at` | 开始和结束时间 |
| `status` | `running` / `success` / `failed` / `partial` |
| `row_count` | 原始行数 |
| `accepted_count` | 接收行数 |
| `rejected_count` | 拒绝行数 |
| `error_message` | 错误信息 |

批次用于回答：

- 数据什么时候来的？
- 从哪里来的？
- 请求或文件是什么？
- 成功多少行，失败多少行？
- 后续 market 记录能追溯到哪个导入任务？

## 4. 来源导入格式与专项补采

`raw.daily_bar` 字段、CSV、API / AKShare、QMT / MiniQMT、手工补录与已冻结成交缺口的分阶段补采细则见[raw.daily_bar 与来源导入格式](source-ingestion-formats.md)（分篇回链本节）。任何来源仍须遵守第 2、3、9 节的 raw 留痕、批次与幂等规则。

| 小节 | 内容 |
| --- | --- |
| [4. raw.daily_bar 原始记录](source-ingestion-formats.md#4-rawdaily_bar-原始记录) | 字段契约、另类数据先批次后 raw 再发布 market、HiThink 幂等与修订 |
| [5. CSV 导入策略](source-ingestion-formats.md#5-csv-导入策略) | 标准字段、日期、代码标准化、编码与重复行 |
| [6. API / AKShare 导入策略](source-ingestion-formats.md#6-api--akshare-导入策略) | 请求留痕、失败处理与 6.1–6.4 冻结缺口补证 |
| [7. QMT / MiniQMT 导入策略](source-ingestion-formats.md#7-qmt--miniqmt-导入策略) | 复权、停牌、单位与代码映射 |
| [8. 手工补录策略](source-ingestion-formats.md#8-手工补录策略) | 处理人、原因、前后值与问题关联 |

## 9. 幂等与重复导入

导入系统需要支持重复执行。

建议做法：

- 批次号唯一。
- 每条 raw 记录计算 `row_hash`。
- `source_name + symbol + trade_date + adjust_type + row_hash` 可用于识别内容重复。
- 同一来源重新导入同一时间段，不应无声覆盖已有可信数据。

HiThink Parquet dump 的批量导入进一步约定：

- 公司行为调整包的所有行先保留在 `raw.corporate_action`；现金、送股、配股比例全部为零的行不发布到 `market.corporate_action`，不能靠默认分支误标为配股。既有误标行须单独审计，不在导入时静默删除。现有包只含除权日、金额和比例，不含登记日、支付日与源事件 ID，不能据此解锁回测的事件会计拒绝闸门。

- 先把价格、成交量和成交额转换为 `raw.daily_bar` 的目标 `DECIMAL` 精度，再判断内容是否相同。
- 同一 `source_name + symbol + trade_date + adjust_type` 下，`security_type`、OHLC、`volume`、`amount` 完全相同的记录不重复写入；历史快速导入留下的空 `row_hash` 也按这些业务字段兼容识别。
- 新写入记录保存供应商完整行的 `raw_payload`，并对包含代码、币种、周期、复权标记、时间、OHLCV 和成交额的 payload 计算 `row_hash`。
- 同一业务键任一内容发生变化时，必须新增 raw 版本，不能覆盖旧版本；同一 release 内同键冲突则整批失败，避免任意选择。
- dump 批次的 `row_count` 表示输入行数，`accepted_count` 表示新写入或修订版本数，完全重复数写入 `request_params.skipped_count`；即使新增数为 0，批次仍保留本次检查记录。
- market 回填不局限于本批新增 raw；缺失可信记录时可以复用既有同来源 raw 候选，但任何自动构建都不得覆盖 `manual_fixed`。
- 同花顺 dump 快速构建和共享日线构建实际替换市场行时，在同一事务写入 `updated_at`。原 `created_at` 和相同版本的重复构建保留既有时间。时点研究仍核对 raw 入库顺序及实际可得性，历史倒置须凭据核验。 [日线修订时间核对](20261128-1303-stock-daily-revision-timestamps.md)

## 10. 来源优先级

可以维护默认来源优先级，例如：

```text
manual < vendor < qmt < csv < api < akshare
```

数值上可用越小优先级越高。

但来源优先级不能单独决定最终结果。最终进入 `market` 应综合：

- 字段完整性。
- 价格逻辑。
- 交易日历。
- 复权口径。
- 多源一致性。
- 历史稳定性。
- 人工确认。

## 11. 数据血缘

从 `market.daily_bar` 应能追溯到：

- 采用的 `raw.daily_bar`。
- 参与对账的其他 raw 记录。
- 导入批次。
- 来源名称和类型。
- 质量问题。
- 人工修复记录。

这是后续排查回测异常和数据错误的基础。

## 12. 运行期间自动增量补齐

API 启动后后台串行执行 `auto_data_sync`，仅推进经 95% 最新日股票覆盖闸门的版本化 QFQ、curated 价格与因子；缺 key 或失败不阻止 API 提供已有数据。完整参考数据、日历、共享层源、质量构建与恢复细则见[运行期间自动增量补齐](source-ingestion-auto-sync.md)（分篇回链本节）。

## 13. 全市场相对估值的晚间研究观察值

上海交易日 21:00 后采集的东财估值、业绩报表 ROE 与腾讯 `pe_ttm` 第二来源，以及历史估值补采、研究隔离与主板价带原始观察，均只作为研究观察，不进入通用估值因子或历史回测。完整细则见[全市场相对估值的晚间研究观察值](source-ingestion-valuation.md)（分篇回链本节）。

## 第 14–19 节专项导入与回补

- [14. 公司行为登记日与派息日补证据](20261227-2359-source-ingestion-events-and-status.md#14-公司行为登记日与派息日补证据)
- [15. 换手率因子输入的分阶段验收](20261227-2359-source-ingestion-events-and-status.md#15-换手率因子输入的分阶段验收)
- [16. 退市信息的分字段兜底](20261227-2359-source-ingestion-events-and-status.md#16-退市信息的分字段兜底)
- [17. 历史交易状态及分钟行情样本](20261227-2359-source-ingestion-events-and-status.md#17-历史交易状态及分钟行情样本)
  - [五分钟归档对账](../research/20261228-1816-intraday-impact.md)只核对已有单日请求、收据和汇总。最多八只股票，默认十日，可显式[查十五日](../research/20261228-2002-intraday-noise.md)或[二十日](../research/20261228-1845-intraday-correlation.md)，候选仍限 240 份。无记录、失败、多版、聚合差异各自留痕，不联网、重采或发布。
- [18. 全市场退市日期、ST 与停牌日频状态](20261227-2359-source-ingestion-events-and-status.md#18-全市场退市日期st-与停牌日频状态)
- [19. 窗口内退市股历史日线回补（2026-12-26）](20261227-2359-source-ingestion-events-and-status.md#19-窗口内退市股历史日线回补2026-12-26)
- [中航机电换股公告](20261228-1217-002013-exchange-evidence.md)核对登记、未行权、零碎股和首次流通，主库只留原件。 [老百姓分派](20261228-1253-603883-distribution.md)按实施公告核验同日基础、特别分红和转增，仅追加一份原件。 [主板配股](20261228-1319-main-board-rights.md)仅核验三对发行与结果公告，显式存储只留六份原件。 [深市转增](20261228-1404-sz-grants.md)校验两份实施公告，分开核算零股和代派现金。
- [另外三组沪深配股](20261228-1413-mixed-rights-evidence.md)分开保存六份原始公告，按各自证据集复核，旧账本可接受的事件范围不变。
- [行业 ETF 研究原件](20261228-1217-industry-etf-evidence.md)保留沪市十二只基金的双源历史、上市与分配公告。只用完整版本在内存重建可信市场视图，留存批次与快照引用。

## 20. 上市公司原始披露与供应商报表

- 同花顺原生三表批量接口限定每次最多 10 只证券、至多 10 个连续财年。按合并年报、会计期末、证券与表名逐项确认。保留请求的安全字段与响应来源，不保存密钥或请求头。不能仅凭报告期取得就认定历史可见。
- 东财业绩摘要、三表和 F10 明细按同一提供方处理。限定响应大小，检查分页、重复代码、报表归属、精度和日期。空页、截断、错表与不支持的单位均不能用零值替代。已有东财调用未指定字节上限时保持原读取路径。
- BaoStock 财务查询按 0.9.4 的第四季度字段合同复核。实际没有印刷币种和修订时间时保留未知，按主板人民币的假定只供事后对账。供应商数字相符不能替代原始披露时间和历史版本证明。适配器只负责请求与验形，须先有原始回执，不能直接写入可信行情或下单。
