---
doc_type: decision
status: current
as_of: 2026-12-27
note: >-
  收录导入策略第 14–19 节的分字段补证与回补口径，实测覆盖仅代表各次核验时点。
---
# 数据源导入 · 公司行为、换手率与交易状态

返回[数据源导入策略](source-ingestion-policy.md)。沿用原章节编号，通用导入、幂等、血缘和估值发布见主文档第 1–13 节。

## 14. 公司行为登记日与派息日补证据

510300.SH 的受控历史发布使用固定 raw 快照收据与上海开市日历核对，全日期双源比价，两日收盘差异采用经额外来源核对的同花顺未复权报价。发行人公告 PDF 与东财快照交叉校验十次分红，发布到 `market.corporate_action` 并引用原公告收据。选中行情按日标准化进入 `raw.daily_bar`，再经公共构建器发布 `market.daily_bar`。完整重试复用既有行，缺行或数值、血缘冲突阻断覆盖。固定范围、快照与批次见 [510300 研究证据](../research/20261121-1450-etf-trend-challenger.md)。

510300.SH 的[前瞻单日续接](20261121-1521-etf-forward-source-publication.md)只接收已结算开市日，先收录两家原始行情与公告核对摘要，再发布四价精确相符的未复权行情。待核对分红、拆分、停复牌或价格分歧保留 raw 证据，可信发布和观察资格等待核验。已发布同键按凭证、时点和市场行校验重试。

510300.SH 的[新增现金分红核验](20261121-1700-etf-forward-dividend-review.md)将发行人 PDF 正文与东财索引、明细逐项交叉核对。原件和对照先留 raw，追加事件后单独核实除息开盘前实际可见。当天已采原始行情可在事件确认后首次发布；已发布行情出现后续异议时保留原证据并阻断认证。日检要求已批准公告和对照仍然匹配。

511010.SH 的[历史发布证据](../research/20261121-1717-equity-treasury-etf-allocation-challenge.md)以交易所 3,319 条未复权日线为基准，逐日由新浪或腾讯独立佐证，七笔发行人现金公告与东财逐项匹配。正式行情行绑定对应原始分片与该日独立对照，冻结快照供研究读取，已发布事实的完全重复复用原引用。

518880.SH 的[单标的历史发布](20261203-0605-etf-518880-historical-publication.md)以交易所 3,237 条场内未复权日线为基准，逐日核对新浪四价、沪市日历、公告分页与基金权益。按日绑定两个行情分片，进入公共质量构建器，研究读取主库可信行情。

[中行大陆挂牌存款基准](../research/20261121-1750-boc-deposit-opportunity-cost.md)将 14 份官网表的原始表格片段、链接和校验摘要限量留在 `raw.vendor_snapshot`，绑定导入批次。冻结研究输入保留取值、挂牌日期和原始收据，只用于和 ETF 回测比较机会成本。

510300.SH 的[上市早窗补证](../research/20261121-1539-etf-trend-early-stress.md)以交易所完整原行发布 2012 年 5 月至 2016 年 7 月的 1,013 个开市日，逐日匹配至少一家行情商的四价。三处外部收盘价冲突由交易所裁决并保留来源版本。四份发行人分红公告单独归档，按公告、登记、除息及到账日期绑定。市场发布范围止于原历史快照开始前，早窗研究经主库可信层读取。

2026-11-21 定向核对日照港 600017.SH 的登记和发放日期，巨潮来源原始快照为 11594。另将秦港股份 601326.SH 停复牌公告 PDF 留在原始快照 11595、11596，保留公告 URL、原字节 SHA-256 和采集记录。市场层未发布新日期、停牌标记或补造日线，连续研究情景显式引用以上证据。 [连续持仓证据](../research/20261121-1409-volume-stability-continuous-scenario.md)

2026-12-03 核对量能稳定性整手回放的六笔已知现金事件及珠免集团 600185.SH 停复牌，新增巨潮原始快照 11766–11774。停牌期间的持仓结转限于研究情景的观察日，市场原行情和事件保留原有记录。 [连续回放和收据明细](../research/20261203-0634-volume-stability-lookback-comparison.md)

同日为 10 月 26 日、11 月 5 日的 CV20 调仓核对原始未复权昨收，39 条 BaoStock 日线及 Tushare 两个日期摘录留 raw 快照 11775–11815。推导价带只用于固定研究情景。 [数据来源和回放复核](../research/20261203-0657-volume-stability-opening-band-and-risk-weight.md)

同日核对双信号混合回放涉及的两笔已记录现金分红，吉林敖东和青岛港公告原文留 raw 快照 11816、11817。两份证据分别核对每股现金、登记、除息和派付，供研究事件会计对账。 [两笔公告与模拟账本](../research/20261203-0759-volume-stability-drawdown-signal-mix.md)

现有同花顺 A 股 `adjustment-factors` 接口和全市场调整包已经提供除权除息日 `ex_date_ms`、每股现金分红 `dividend_per_share`、送股比例 `per_share_bonus`，并已进入 `raw.corporate_action` / `market.corporate_action`。2026-10-28 对 `600519.SH` 的 REST 实测返回 30 条事件，字段并集仅有 `ticker/ex_date_ms/dividend_per_share/per_share_bonus`；本地调整包列也没有登记日或派息日。因此这里补的是**同一 A 股事件**的股权登记日与实际派息日，不重复计算已有的除权除息日期和分红金额。同花顺的基金分红接口虽另有登记/派息日，但基金事件不能代替 A 股公司行为。

- `CORPORATE_ACTION_EVIDENCE_SYNC_ENABLED` 开启后，`AutoDataSyncWorker` 每轮对缺登记日或派息日的证券按 Tushare `dividend` → AKShare 巨潮 `stock_dividend_cninfo` → AKShare 包装的东方财富 `stock_fhps_detail_em` 尝试。Tushare 每轮最多 1 只且最近一次尝试未过 65 分钟时跳过；巨潮每轮默认最多 10 只，东财仅在前两者缺完整日期时请求。主源报错、空结果或**当前待补除权日**没有有效登记/除权/派息日期时切换；该证券旧事件的完整行不能算当前事件已补齐。东财接口没有派息日，最多标记 `partial`，不能算完整公司行为。手工入口 `python -m scripts.ingest.collect_corporate_action_evidence --source auto` 共用服务层逻辑；维护脚本写主库前持有 DuckDB 写锁。
- 每次请求先建 `raw.import_batch`，记录证券、接口、UTC 抓取时间和 `raw_only/pit_verified=false`；供应商完整行数组保存在 `raw.vendor_snapshot`，按来源、证券、接口和响应内容计算 SHA256。内容不变只记新批次，内容修订追加新快照；空响应和失败均留批次。令牌只在 `.env`/settings 中，绝不写请求参数、原始 payload 或日志。
- 原始记录尚未按公告日、实施进度、除权日、每股/每 10 股分红和送转口径逐事件配对，也未完成跨源冲突核验，因此不得自动写 `market.corporate_action`、不得把晚采历史记录标成当时已知、不得解除价格价值回测的公司行为事件会计拒绝闸门。历史 ST/行业与退市宇宙缺口仍独立存在。

## 15. 换手率因子输入的分阶段验收

- `Tushare daily_basic` 可以按交易日获取全市场 `turnover_rate`，口径为流通股本换手率的**百分数值**；`turnover_rate_f` 是自由流通股本换手率，二者不得互换。AKShare `stock_zh_a_hist(adjust="")` 可按证券获取未复权行情与换手率，亦为百分数值。新入口 `python -m scripts.ingest.collect_turnover_evidence --source tushare --trade-date YYYY-MM-DD` 或 `--source akshare --trade-date YYYY-MM-DD --symbol 600519.SH` 先写 `raw.import_batch/raw.vendor_snapshot`，包含接口、参数、UTC 观察时刻、完整返回行、响应哈希与同日可信未复权收盘价对账统计。
- 同一证券/日期重复、缺换手率、非有限或超出 0%~100%、供应商收盘价与可信收盘价相差超过 0.01 元，分别计入异常；缺可信 bar 单独统计。返回行和验收报告均保留为 `raw_only/pit_verified=false`。晚采历史数据缺当时快照与修订链，不能把对账通过等同于 PIT 通过。
- 当前 `market.daily_bar` 仍无字段级换手率来源引用；整行 raw 发布器会一起替换可信 OHLCV。因此本阶段不把供应商换手率发布到 market/curated，也不生成 `turnover_rate`、`turnover_percentile_120` 或依赖它们的拥挤度生产因子。后续需先补字段级血缘、历史 120 个交易观测与两条 curated 构建路径，再进行发布评审。
- `--source auto --trade-date YYYY-MM-DD --symbol 600519.SH` 对同一证券先尝试 Tushare 全市场 `daily_basic`，再尝试东财（经 AKShare）逐股 `stock_zh_a_hist`。仅当有有效换手率且未复权收盘价与可信 bar 相差不超过 0.01 元时停止切换。`TURNOVER_EVIDENCE_SYNC_ENABLED` 开启后，每轮对目标日可信未复权 bar 中缺换手率的证券轮转补采，默认最多 20 只；Tushare 全局最近一次请求未过 65 分钟时跳过，单轮最多请求一次，余下逐股走东财。结果仍仅是 raw 证据。

## 16. 退市信息的分字段兜底

- `python -m scripts.ingest.collect_delist_evidence --source auto --exchange SZ` 或 `SH` 优先尝试 Tushare `stock_basic(list_status=D)`；失败或该交易所缺有效退市日期时，改采 AKShare 包装的交易所名单。深交所 `stock_info_sz_delist(symbol="终止上市公司")` 的 `终止上市日期` 可以作为退市日期候选。上交所 `stock_info_sh_delist(symbol="全部")` 的 `暂停上市日期` 仅是暂停上市日期，不能用来填 `delist_date`；此时返回 `partial`，不宣称退市信息补齐。
- `DELIST_EVIDENCE_SYNC_ENABLED` 开启后，每 24 小时最多运行一次；Tushare 全市场名单只请求一次，再按 SH/SZ 判断是否需要交易所兜底。每个请求均保存独立 `raw.import_batch`、原始快照、抓取时刻、哈希、失败原因及字段语义。`market.security` 尚未建立字段级来源/历史有效期校验，故不自动发布，亦不解除退市样本偏差闸门。

### 16.1 退市候选核查与历史行情小样本

在 `backend/` 执行以下命令。默认只读主库，按原快照复算结果。Excel 清单仅供核查，不参与导入。以下流程不写 `market`，不改变 Parquet 发布或历史回测股票池。

```powershell
uv run --no-sync python -B -m scripts.ingest.probe_delist_history --audit-lists
uv run --no-sync python -B -m scripts.ingest.probe_delist_history
```

名单核查固定读取 Tushare、沪市、深市三份 `delist_evidence` 快照，默认编号依次为 11234、11516、11517。可用 `--ids` 按此顺序指定其他三份快照，`--details` 输出逐条分类。先校验来源、批次、字段语义、采集时间和内容哈希。以 Tushare 原代码逐项对照，保留重复匹配的所有候选，禁止按最后一行覆盖。北交所换码、转板和非标准代码需单独核实。沪市暂停日期不作为摘牌日，深市上市与终止日期都一致也仅代表两份名单相符。

小样本使用 002089.SZ、600695.SH、600555.SH 和 603996.SH 各一个不超过 31 个自然日的固定窗口。两源必须使用相同代码、起止日和未复权口径。

- 加 `--collect` 才请求 Tushare，可用 `--symbol 002089.SZ --endpoint daily` 缩小到单次请求，报告仍覆盖四个窗口。默认四接口为 `daily`、`stk_limit`、`stock_st` 和 `suspend_d`。每个响应最多读取 64,001 字节，超出 64,000 字节记录错误。快照日是查询终日，UTC 实采时间单列。
- 每只证券独立提交一次，最多四份响应。网络请求和限速等待都在锁外，持主库写锁期间只将这一批脱敏回包或失败原因按 `delist_history_probe` 写进 `raw.import_batch` 和 `raw.vendor_snapshot`，关闭写连接后释放锁。写入异常回滚当批，保留先前已提交的收据。可重跑原命令，相同请求和内容复用收据，变化追加版本。接口失败照常留痕，采集返回非零。
- 对账使用独立只读连接，按证券代码和配对的起止日筛选两源快照，仅取 BaoStock 的成功日线，保留 Tushare 的失败收据。采集报告使用当次收据，收据未匹配时终止报告。离线复核选择编号最大的成功内容并列出失败收据，不据编号推断最后一次尝试时间。若只读开库遇到其他写进程占用，已提交的数据仍保留，待释放后可去掉 `--collect` 做离线复核。
- BaoStock 日线复用第 17 节的 `stock_execution_evidence`。用 `scripts.ingest.collect_baostock_execution_evidence` 按只读报告中的起止日期采集。只比较交易状态为 1 且有正量额的日线。按 [Tushare 日线单位](https://tushare.pro/document/2?doc_id=27)把样本成交量从手转换为股，成交额从千元转换为元。逐日对照开高低收、昨收、股数及成交额差异。窗口最后观察到成交的日期不能替代官方最后交易日。
- 缺源、空响应、接口拒绝和两源日期不重合分别报告。缺少风险警示、停复牌或价带证据时维持未知。全部结果为 `raw_only`、`pit_verified=false`，不能据此把历史证券标为当前在市，也不能认定历史可交易。

## 17. 历史交易状态及分钟行情样本

- BaoStock 官方 SDK 的独立样本入口只写 `raw.import_batch` 与 `raw.vendor_snapshot`，保留 UTC 采集时刻、请求范围、原始回包和内容哈希。相同内容复用既有收据，空响应或错误码单独留痕。采集范围和依赖见[主板决策时点审计](20261125-1006-stock-decision-time-evidence.md)。
- 暂不发布供应商历史字段。历史股票列表简称的当时可得性已经被反例否定；逐股日线 isST 样本与公告吻合仍需扩展审计。日线与分钟聚合低点冲突保持待核，不能直接当作条件单触发或成交证据。
- [短窗两份后采分钟样本](../research/20261128-2349-stock-short-window-minute-budget.md)按同一留存合同追加。两份四价聚合与可信日线均有差异，股数和成交额吻合，保留分源诊断。
- [预算递补的日线与分钟后采样本](../research/20261129-1123-stock-replacement-touch-timing.md)沿用同一 raw 契约。两份独立日线与可信日线价量相符，一份分钟聚合的高点不同。选定原件缺原始价带及 ST 字段，推算结果单列。

## 18. 全市场退市日期、ST 与停牌日频状态

`scripts.ingest.collect_baostock_status_history` 使用 BaoStock SDK 采集，只覆盖沪市和深市股票；北交所证券不在 BaoStock 返回范围内。

- `--collect-basic` 请求 `query_stock_basic` 全量列表，整份回包写 `raw.import_batch` 与 `raw.vendor_snapshot`（dataset=`baostock_security_basic`），保留 UTC 实采时间与内容哈希。结束时仍残留满页数据或较前次完整收据缺少任一股票代码时，保留失败证据。逐股历史翻页也核对满页终止异常。
- `--collect-history` 按证券逐只串行请求 `query_history_k_data_plus` 的 `date,tradestatus,isST`（未复权 `adjustflag=3`，默认 2016-10-26 至 2026-12-21）。每累计最多 200 只证券持写锁写一次 raw（dataset=`baostock_status_history`），可用快照写入 `success` 批次，失败快照另写 `failed` 批次留痕，避免成功批次混入不可用快照。相同内容复用既有收据，已成功采集的证券自动跳过；网络失败或超时后重新登录重试一次，仍失败则留痕待重跑。采集只写 raw，`publication_scope=raw_only`、`pit_verified=false`。
- `--publish` 才写 `market`，在同一事务内完成：
  - 由最新成功基础信息快照更新 `market.security`：已有股票按 BaoStock `outDate` 写入 `delist_date` 并置 `is_active=false`；本地缺失的退市证券按代码、简称、上市日、退市日补入 `is_active=false` 记录。已有 `delist_date` 与来源冲突时保留原值并报告。
  - 由最新成功逐股快照写入 `market.security_status_event` 日频状态：`tradestatus=0` 记 `suspended`，否则 `isST=1` 记 `st`，其余记 `normal`；退市证券在 `outDate` 之后的交易日补 `delisted`。BaoStock 只返回 0/1，`st` 与 `*ST` 未细分，非正常状态在 `note` 注明。
  - 与既有 Tushare 退市名单快照（11234）对账，差异逐条报告，不静默覆盖。
- 不回填 `market.daily_bar` 的 `limit_up`、`limit_down`、`special_treatment_status`。下游按 `security_status_event` 判断停牌、ST 与退市状态。发布不认证历史首次可得时间，`source_name='baostock'` 与 `batch_id` 保留血缘。

### 沪深逐日增量

逐股历史的本地成功收据覆盖至 2026-12-21。之后用 `scripts.ingest.baostock_daily_status` 追加独立的完整交易日。
两种收据分段核对，避免在同一窗口混用不同批次。见[四日状态补录与回测复核](20261227-0616-baostock-daily-status-refresh.md)。

基础列表最新批次失败时，逐日采集校验与发布预检均拒绝沿用上次成功结果。重新采集得到相同完整名单后，复用原始快照，在 `metadata.job_log` 写入一次 `baostock_basic_revalidation`，绑定失败批次、成功批次、快照、重采时间和摘要。重复重验不增加记录，再次失败则重新阻断。

1. 在 `backend/` 通过 `uv run --with baostock==0.9.4 python -m scripts.ingest.collect_baostock_status_history --collect-basic`
   更新基础列表。用相同 SDK 运行 `scripts.ingest.baostock_daily_status --collect`，显式给出
   `--start-date` 和 `--end-date`，每段最多 31 个自然日。按两所开市日调用
   `query_daily_history_k_AStock`，完整回包保留在 `raw.vendor_snapshot` 的 `baostock_daily_ashare` 数据集。
   仅用日期、代码、未复权标识及两项状态校验。相同内容复用收据，缺键和重复代码进入失败批次。
2. 在同一日期范围运行 `--preflight --release <固定温层版本>`，核对基础与逐日快照、主档、
   发布父链、交易日、逐日上市与退市边界、非停牌股票和可信未复权日线键。逐股成功批次重叠、
   来源冲突或需要改证券主档时停止。上市日未知且外部基础列表与日线均无记录的股票单列，不写状态。
3. 以 `--publish <plan_sha256>` 替换 `--preflight` 后持写锁复核，按原日期和发布版本只插缺行。
   发布与核对、任务审计同事务完成，失败回滚。重新预检应见 `missing=0`。不触发审批、订单或日线修改。

## 19. 窗口内退市股历史日线回补（2026-12-26）

`scripts.ingest.backfill_delisted_daily` 承接 [步骤 2 专项 T2](../plans/20261226-0814-delisted-history-backfill-t2.md)，
只解决数据层 P0（退市股历史行情缺失），不宣称幸存者偏差已消除。

- **范围（P0-1，2026-12-26 用户确认）**：`market.security` 中 `delist_date` 落在
  2022-01-01～2024-04-23 的 95 只，从 `max(list_date, 2022-01-01)` 到**逐只 LTD 代理**
  （`security_status_event` 中摘牌日前最后一个 `normal`/`st` 交易日），按**每只每年一段**
  （365 个自然日）请求 Tushare `daily`；公共探测器 `history_request` 的 31 日上限只用于
  退市后探测，回补脚本 `request_for()` 自行构造长窗口请求，`records`/`capture` 以显式
  `max_rows` 参数放行年度响应（默认 128 行的探测契约不变）。`000780.SZ` 窗口内全停牌、
  无可交易 LTD，列入不可覆盖清单；北交所符号不在 `[0-9]{6}.(SH|SZ)` 支持范围内。
  L0 覆盖率阈值取 **≥0.95**，分母为
  「95 − 无可交易日清单数」。
- **raw 契约**：每次请求一个 `raw.import_batch` + `raw.vendor_snapshot`
  （dataset=`delist_daily_backfill`），留 `observed_at_utc`、`response_sha256`、
  `publication_scope=raw_only`、`pit_verified=false` 与 **`source_adjust_flag='none'`**
  （Tushare `daily` 为未复权口径，防冒名 `none` 双重复权）；并按
  [分类清单](20261226-1700-delisted-reason-classification-and-backfill-policy.md) 附
  `delist_reason` / `delist_subtype` / `evidence_level` / `source_ref` 标签，B/C 级证据不得当 A 级机读使用。
  成功快照按 `(dataset, snapshot_date, row_hash)` 复用，失败单独留痕并限次重试；
  网络请求与限速等待都在写锁外，每窗口一个短事务（写锁 timeout 60 秒）。
- **发布口径**：`raw.daily_bar` 与 `market.daily_bar` 在同一事务内幂等写入
  （`source_name='tushare'`、`adjust_type='none'`、`quality_status='trusted'`、
  `selected_raw_id` 指向同批次 raw 行），沿用 `DailyBarRepository.upsert_from_raw` 的
  `manual_fixed` 保护；只 INSERT/upsert、不 CTAS 重建。`is_suspended` 与
  `special_treatment_status` 由 `security_status_event` 的**逐交易日 PIT 快照**映射
  （`st`→`st`、`normal`→`normal`），`suspended` 与状态缺失日跳过且计数留痕，不用当前值回填；
  `trade_date > ltd_proxy` 直接抛错。Tushare 的 `vol`/`amount` 按手/千元转股/元，
  `pre_close` 原样保留；`limit_up`/`limit_down` 保持 NULL，验收显式声明
  「涨跌停边界由 `pre_close` 推导」（见 [PIT 覆盖与涨跌停暴露](20261226-1656-delisted-window-pit-coverage-and-limit-exposure.md)）。
- **温层**：用 `export_warm_layer.py --include-table market.daily_bar --base-release-tag
  20261223-0926-checkpoint` 发新 release tag 作父链上的 delta 修订，不改写既有发布；
  消费链复用已闭合的 `--release-tag` 与 `WarmLayerStore` 三键去重视图。
- **验收入口**：`--plan` 只读列出窗口与清单，`--verify` 只读报告覆盖率、逐只 LTD 上界、
  `pre_close` 保留、`missing_limits` 声明、批次与快照哈希；温层侧的 Parquet 上界与
  manifest SHA-256 另按专项方案 §4 核对。
- **已知缺口**：95 只在回补窗口内 `market.corporate_action` 为 0 行，不能据此证明历史上
  无除权除息；消费端 `adjustments` 倍率对这些标的恒为 1 属未验证假设。换股合并权益转换
  不建模，属上游步骤 3 的 P1，见 [步骤 3/4 收紧方案](../plans/20261226-1705-upstream-p1-tightening-for-steps-3-4.md)。
