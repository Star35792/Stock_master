# raw.daily_bar 与来源导入格式（分篇）

返回[数据源导入策略](source-ingestion-policy.md#4-来源导入格式与专项补采)。本分篇承载 raw.daily_bar 字段、CSV/API/AKShare/QMT/手工补录的具体格式与补采入口。

## 4. raw.daily_bar 原始记录

另类数据的当前采集先提交批次，再逐响应保存 raw，最后以独立事务发布 market。后续抓取、日期解析或标准化失败时，已收到的响应保留，market 回滚、批次标失败；非法业务日期仅以真实采集日归档 raw 并注明 `market_published=false`。同来源、dataset、快照日期和内容哈希复用原 raw ID，真实变化新增版本；采集时间保存在批次，不为内容强加变化的时间字段。

此路径批次 `row_count` 为收到的响应数，`accepted_count` 为本次新增 raw 数，复用计数及原 raw/batch 引用进入 `request_params.raw_snapshot_refs`；不是 market 质量通过数。空 dataset 仍为 partial。人工重试保留历史失败，并产生新的业务任务。历史 DuckDB 重复键/索引 FATAL 未重现，不把此次证据留存改进表述为其底层原因已经消除。

`raw.daily_bar` 保存所有来源的日线记录。

建议字段：

| 字段 | 说明 |
|---|---|
| `batch_id` | 关联导入批次 |
| `source_name` | 来源名称 |
| `source_type` | 来源类型 |
| `source_priority` | 默认来源优先级，越小优先级越高 |
| `symbol` | 标准化后的证券代码，尽量在导入阶段生成 |
| `raw_symbol` | 来源原始代码 |
| `security_type` | 证券类型 |
| `trade_date` | 交易日期 |
| `adjust_type` | 复权类型 |
| `open` / `high` / `low` / `close` | 来源解析后的 OHLC |
| `pre_close` | 前收盘 |
| `change_amount` / `pct_change` | 涨跌额、涨跌幅 |
| `volume` / `amount` | 成交量、成交额，导入阶段可先记录解析值 |
| `turnover_rate` / `amplitude` | 换手率、振幅 |
| `raw_payload` | 原始完整字段 JSON |
| `row_hash` | 行内容 hash，用于识别重复 |
| `imported_at` | 导入时间 |

`raw` 层允许存在重复和冲突，但必须可识别。

HiThink API 日线默认回看 14 日。重复同步时，按来源、证券、交易日、复权类型、
证券类型及 `row_hash` 识别已保存的同内容版本，整批预读当前窗口的内容索引，
只追加真正新到或内容变化的原始版本；旧行没有 `row_hash` 时才以定点 OHLC、
成交量和成交额比较。跳过的相同行数记入导入批次的
`request_params.skipped_unchanged_count`，批次 `row_count` 仍表示本轮观测数量。
HiThink 公司行为 dump 同样按来源、证券、除权日及内容哈希跳过重复行，
原始值发生变化时保留新版本。`raw.corporate_action` 保留全部内容版本；
`market.corporate_action` 是每个来源、证券、除权日的最新投影，修订会整体替换该日
旧投影，包括 `cash_dividend -> mixed` 等 action type 变化，避免调整因子同时消费新旧事件。
此幂等规则不合并跨来源冲突，也不删除历史批次证据。

## 5. CSV 导入策略

CSV 是 V1 优先支持的数据入口。

### 5.1 文件要求

建议标准 CSV 字段：

```text
symbol,trade_date,open,high,low,close,pre_close,volume,amount,adjust_type
```

可选字段：

```text
change_amount,pct_change,turnover_rate,amplitude,security_type,source_name
```

### 5.2 日期格式

允许解析：

- `YYYY-MM-DD`
- `YYYYMMDD`

进入数据库统一为 `date`。

### 5.3 代码标准化

导入时应把来源代码转换为标准 `symbol`：

| 原始代码 | 标准 symbol |
|---|---|
| `600519` | `600519.SH` |
| `000001` | `000001.SZ` |
| `159915` | `159915.SZ` |

无法判断交易所时，记录质量问题，不应直接进入 trusted market。

### 5.4 编码

优先支持：

- UTF-8
- UTF-8 with BOM
- GBK / GB18030（券商软件导出常见）

导入批次应记录实际识别或指定的编码。

### 5.5 重复行

同一 CSV 内出现重复 `symbol + trade_date + adjust_type`：

- 若内容完全一致，记录为重复但可保留一条候选。
- 若内容不同，生成 `DUPLICATE_BAR` 或 `SOURCE_CONFLICT` 问题。

## 6. API / AKShare 导入策略

API 类来源必须记录：

- 请求 URL 或接口名称。
- 请求参数。
- 时间范围。
- 复权类型。
- 返回行数。
- 错误和重试次数。

AKShare 只是一种 API 包装来源，不应在架构上享有特殊信任。

API 失败处理：

- 网络错误：批次状态为 `failed` 或 `partial`。
- 部分证券失败：记录失败列表到 `error_message` 或 `metadata`。
- 字段缺失：原始记录可进入 raw，但必须生成质量问题。

通达信独立盘后包的尝试须在发起网络请求前创建并持久化
`raw.import_batch`。下载超时、包不可用、解析后没有可比日线，均记失败批次及
请求交易日，不得记为成功或凭空生成 0 行可信数据。核心金额和价格从源值直接
转换为 `Decimal`，不增加一次浮点往返。该源当前提供独立**对账**，不作为
HiThink 失败时自动替代的权威日线；两源的指数成交量单位和历史覆盖仍不同。

### 6.1 已冻结成交的日线缺口

仅供[近期推算成交复核](20261228-0428-stock-inferred-fill-audit.md)使用。在 `backend/` 运行
`uv run --no-sync python -m scripts.ingest.collect_stock_fill_gaps` 只重放和报告缺口。
显式传入 `--collect` 才使用 BaoStock 补采。先复核成交、整日收据和原 51 个证券日的摘要。
仅可查询 2025-12-31 及 2026-07-06 尚缺的未复权日线，每次一个证券日，每组同日最多八个请求。
已有成功整日或覆盖当日的区间收据时拒绝重复请求，重跑跳过已验收的单日证据。

逐组持有主库写锁和同一连接。事务外获取，组内每个请求各存一个批次和至多 64,000 字节的原始快照，
相同内容复用，遇到失败回包保留证据并终止后续请求。组内写事务异常时整组回滚。提交后逐项读回
请求、时间、计数和原文并重算摘要，异常时停止并隔离核查已提交的记录。最后重新只读核对全部缺键。
证据仅写入 `raw`，保留原整日失败状态，不修订 `market`、历史信号、交易状态或成交。

### 6.2 五万元账户原起点的 31 个独立缺口

[五万元成交核对](20261228-0645-small-fill-coverage.md)与上节分开冻结请求范围。
在 `backend/` 用下列命令先重放 100 个账户并查看原起点计划，增加 `--collect` 才追加原始回执。

```powershell
uv run --no-sync python -m scripts.ingest.collect_small_stock_fill_gaps --decisions data/backtests/20261228-0605-small-matched-plans.json --study data/backtests/20261228-0541-small-drawdown-phases.json --frozen data/backtests/20261228-0635-small-fill-coverage.json
```

先验收初次审计字节、交易状态、市场与全部证券日摘要，只允许原起点 198 个证券日中已冻结的 31 个缺口。
日期限 2026-02-02、03-10、04-08、07-06、11-04。重跑只取尚缺的子集，不扩展至其他 19 个起点。
沿用上一节同日每组至多 8 个未复权请求、加锁查重、事务外抓取、原件反查、失败停止和仅写 raw 的约束。
写后按新截止时间复核全部账户，另用首次截止时间重放比对旧报告。获得回执不等于价格和量额匹配。

### 6.3 主板 60 日变仓的行情核验

[冻结 60 日成交的证据](20261228-0938-main-board-evidence.md)在回测结束后按证券日取整日、单日和已有多日原件。
哈希、请求、当时已完成批次、相交键和重复数据都要核对。仅输出最近变仓的缺键，成交额或成交量不同不得归为缺失。
此步骤只读，未将回执回流至策略或市场。

在 `backend/` 运行 `.venv/Scripts/python.exe -B -X utf8 -m scripts.ingest.collect_main_board_evidence` 默认只读。显式加 `--collect` 才使用可选的 BaoStock SDK 逐日补证，范围锁定为上述冻结报告最近段 60 日变仓趋势组的 518 个缺失证券日，重跑只取仍缺子集。每组同日最多 8 键、每键原件正文上限 64,000 字节。组内持写锁查重、事务外请求、分组写入 `raw` 后回读，异常中止，保留已提交记录。请求前和结束时（含异常）按旧截止重验摘要。已匹配或有差异的键均不补采，不覆盖旧版，不改 `market`，不产生交易信号。

[最近变仓补证结果](20261228-0955-main-board-receipts.md)逐键保留 11 个成交额差异。575 个证券日均取得行情对照，全段及其他方案的覆盖另列。

### 6.4 主板长线的连续缺口

`backend/` 下运行 `.venv/Scripts/python.exe -B -X utf8 -m scripts.ingest.collect_main_board_history` 默认只读。入口冻结上述补证结果的原始字节及时间，只处理 60 日变仓基础组严格完成的 47 条长路径中，仍无独立日线的 7,136 个证券日。相邻的同一股票缺口合并为 2,585 个请求，任一区间不超过 31 个自然日。补查不扩展到其他策略和日期。显式 `--collect` 才会写入原始凭据。

- 只取冻结和当前缺口的交集，新增缺口、行情或状态漂移即中止。每组最多 8 个请求，组内持写锁按沪深日历逐日对齐，检查已有整日和区间覆盖，网络请求在写事务外。所有成功回执必须与预定开市日序列逐日相符。正常交易行的价格、前收、量、额需为有限正数且价格范围合法。保留真实的跨源差异。缺行、错序、数字无效等在单份正文上限内保留为失败记录，停止后续请求。若正文超限或事务写入失败，整组回滚并中止。失败或成功路径都复核原截止。
- 每次响应正文上限 64,000 字节，首次全部请求的保守上限 165,440,000 字节，另计批次元数据和数据库页。已取内容不复制进报告。所有结果限定在 `raw` 和事后核验摘要。无行情修改、策略回流、真实下单或研究晋级。
- 在独立命令行进程中每 64 组结束一次供应商会话。仅该入口为 BaoStock SDK 0.9.4 的收包循环识别对端提前关闭，收到空字节立即报错并关闭连接。中断后先复核原截止及已提交的回执，再按剩余缺口续采。未提交的组不计入已核验范围。

[长线补证结果](20261228-1056-main-board-history.md)覆盖 7,530 个推算证券日，价格与状态相符。2,295 个量额差异保留在核验报告，主行情两端均有原始行编号的仅 266 键。

## 7. QMT / MiniQMT 导入策略

后续接入 QMT 时必须明确：

- 本地数据路径或读取方式。
- 数据下载时间。
- 复权口径。
- 是否包含停牌日；若包含，停牌记录必须能识别并导入 `market.security_status_event`，不得直接进入 `market.daily_bar`。
- 成交量和成交额单位。
- 证券代码到标准 `symbol` 的映射规则。

QMT 数据同样先进 `raw`，不直接覆盖 `market`。

## 8. 手工补录策略

手工补录只用于少量异常修复，不作为大规模数据入口。

要求：

- 必须记录处理人。
- 必须记录原因。
- 必须记录修复前后值。
- 必须关联数据质量问题或原始记录。
