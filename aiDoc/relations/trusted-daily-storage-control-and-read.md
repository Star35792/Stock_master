# 控制面归档与研究读路径（分篇）

返回[V1 可信日线数据中心架构](trusted-daily-data-center.md#10-存储与工具边界)。本分篇承载控制面大表归档、温层研究读路径、公司行为日期补证据与多源证据兜底的完整细则。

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
