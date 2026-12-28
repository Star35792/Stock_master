---
doc_type: plan
status: snapshot
as_of: 2026-12-27
note: >-
  保留 V1 初始设计，用于核查字段与约束沿革。
---
# V1 数据中心 · 初始表字段、约束与索引

返回[数据库 Schema 规划](schema-plan.md)。第 4–13 节沿用原编号，包括两个第 10 节。当前扩展表域与温层边界见主文档第 16、17 节，实际表结构以模型与初始化代码为准。

## 4. raw.import_batch

### 作用

记录每一次 CSV、API、QMT、手工补录等导入任务。

### 字段

| 字段 | 类型建议 | 必填 | 说明 |
|---|---|---:|---|
| `id` | `bigserial` | 是 | 主键 |
| `batch_no` | `varchar(64)` | 是 | 批次号，唯一 |
| `source_name` | `varchar(50)` | 是 | 来源名称 |
| `source_type` | `varchar(20)` | 是 | `csv` / `api` / `akshare` / `qmt` / `manual` / `vendor` |
| `dataset` | `varchar(50)` | 是 | 数据集，例如 `daily_bar` |
| `file_path` | `text` | 否 | 文件路径 |
| `request_params` | `jsonb` | 否 | API 请求参数或导入参数 |
| `started_at` | `timestamptz` | 是 | 开始时间 |
| `finished_at` | `timestamptz` | 否 | 结束时间 |
| `status` | `varchar(20)` | 是 | `running` / `success` / `failed` / `partial` |
| `row_count` | `integer` | 是 | 原始行数，默认 0 |
| `accepted_count` | `integer` | 是 | 接收行数，默认 0 |
| `rejected_count` | `integer` | 是 | 拒绝行数，默认 0 |
| `error_message` | `text` | 否 | 错误信息 |
| `created_at` | `timestamptz` | 是 | 创建时间 |

### 约束与索引

```sql
unique(batch_no)
index(source_name, dataset)
index(status)
index(started_at)
```

## 5. raw.daily_bar

### 作用

保存所有来源的原始日线记录。`raw` 层允许重复、冲突和异常，但必须可追溯。

### 字段

| 字段 | 类型建议 | 必填 | 说明 |
|---|---|---:|---|
| `id` | `bigserial` | 是 | 主键 |
| `batch_id` | `bigint` | 是 | `raw.import_batch.id` |
| `source_name` | `varchar(50)` | 是 | 来源名称 |
| `source_type` | `varchar(20)` | 是 | 来源类型 |
| `source_priority` | `integer` | 是 | 默认来源优先级 |
| `symbol` | `varchar(20)` | 是 | 标准证券代码 |
| `raw_symbol` | `varchar(30)` | 否 | 来源原始代码 |
| `security_type` | `varchar(20)` | 是 | 证券类型 |
| `trade_date` | `date` | 是 | 交易日期 |
| `adjust_type` | `varchar(10)` | 是 | 复权类型 |
| `open` | `numeric(18,4)` | 否 | 开盘价 |
| `high` | `numeric(18,4)` | 否 | 最高价 |
| `low` | `numeric(18,4)` | 否 | 最低价 |
| `close` | `numeric(18,4)` | 否 | 收盘价 |
| `pre_close` | `numeric(18,4)` | 否 | 前收盘价 |
| `change_amount` | `numeric(18,4)` | 否 | 涨跌额 |
| `pct_change` | `numeric(12,6)` | 否 | 涨跌幅 |
| `volume` | `numeric(24,4)` | 否 | 成交量 |
| `amount` | `numeric(24,4)` | 否 | 成交额 |
| `turnover_rate` | `numeric(12,6)` | 否 | 换手率 |
| `amplitude` | `numeric(12,6)` | 否 | 振幅 |
| `raw_payload` | `jsonb` | 否 | 来源原始字段 |
| `row_hash` | `varchar(64)` | 否 | 行内容 hash |
| `imported_at` | `timestamptz` | 是 | 导入时间 |

### 约束与索引

```sql
foreign key(batch_id) references raw.import_batch(id)
index(symbol, trade_date)
index(source_name, trade_date)
index(batch_id)
index(row_hash)
```

可选去重约束：

```sql
unique(source_name, symbol, trade_date, adjust_type, row_hash)
```

是否启用该唯一约束由实现阶段根据“是否允许完全重复 raw 留痕”决定。

## 6. market.security

### 作用

统一证券主数据，避免日线表重复存放名称、行业、上市状态等信息。

### 字段

| 字段 | 类型建议 | 必填 | 说明 |
|---|---|---:|---|
| `id` | `bigserial` | 是 | 主键 |
| `symbol` | `varchar(20)` | 是 | 标准证券代码 |
| `raw_symbol` | `varchar(30)` | 否 | 原始代码 |
| `name` | `varchar(100)` | 是 | 证券名称 |
| `security_type` | `varchar(20)` | 是 | `stock` / `etf` / `index` |
| `exchange` | `varchar(10)` | 是 | `SH` / `SZ` / `BJ` |
| `currency` | `varchar(10)` | 是 | 默认 `CNY` |
| `list_date` | `date` | 否 | 上市日期 |
| `delist_date` | `date` | 否 | 退市日期 |
| `is_active` | `boolean` | 是 | 是否仍在交易 |
| `industry` | `varchar(100)` | 否 | 行业 |
| `area` | `varchar(100)` | 否 | 地区 |
| `board` | `varchar(50)` | 否 | 主板/创业板/科创板/北交所等 |
| `source_name` | `varchar(50)` | 否 | 主要来源 |
| `created_at` | `timestamptz` | 是 | 创建时间 |
| `updated_at` | `timestamptz` | 是 | 更新时间 |

### 约束与索引

```sql
unique(symbol)
index(security_type)
index(exchange)
```

证券名称搜索使用包含匹配；约 5,000 只证券的主数据表无需单列名称索引。旧库的 DuckDB `ix_security_name` 在更新名称时可触发索引删除错误并使连接失效，启动兼容升级会幂等移除此索引，新库也不创建。`symbol` 唯一约束及证券类型、交易所索引保留。

## 7. market.trading_calendar

### 作用

记录交易所交易日历，用于判断缺失、节假日、停牌和异常交易日。

### 字段

| 字段 | 类型建议 | 必填 | 说明 |
|---|---|---:|---|
| `id` | `bigserial` | 是 | 主键 |
| `exchange` | `varchar(10)` | 是 | 交易所 |
| `trade_date` | `date` | 是 | 日期 |
| `is_open` | `boolean` | 是 | 是否交易日 |
| `previous_trade_date` | `date` | 否 | 上一交易日 |
| `next_trade_date` | `date` | 否 | 下一交易日 |
| `is_half_day` | `boolean` | 是 | 是否半日交易，A 股一般为 false |
| `source_name` | `varchar(50)` | 否 | 来源 |
| `created_at` | `timestamptz` | 是 | 创建时间 |
| `updated_at` | `timestamptz` | 是 | 更新时间 |

### 约束与索引

```sql
unique(exchange, trade_date)
index(trade_date)
index(exchange, is_open)
```

## 8. market.daily_bar

### 作用

可信日线表，供查询、因子、策略、回测使用。

字段契约见 `aiDoc/data/daily-bar-contract.md`。

### 约束与索引

```sql
unique(symbol, trade_date, adjust_type)
foreign key(selected_raw_id) references raw.daily_bar(id)
index(symbol, adjust_type, trade_date)
index(trade_date, security_type)
index(quality_status)
```

## 9. market.security_status_event

### 作用

记录每只股票在每个交易日的状态，作为区分“真实停牌”与“数据缺失”的事实源。

### 字段

| 字段 | 类型建议 | 必填 | 说明 |
|---|---|---:|---|
| `id` | `bigserial` | 是 | 主键 |
| `symbol` | `varchar(20)` | 是 | 证券代码 |
| `trade_date` | `date` | 是 | 交易日期 |
| `status` | `varchar(30)` | 是 | `normal` / `suspended` / `st` / `star_st` / `delisting` / `unlisted` / `delisted` |
| `source_name` | `varchar(50)` | 是 | 数据来源 |
| `source_type` | `varchar(20)` | 否 | 来源类型 |
| `batch_id` | `bigint` | 否 | 关联 `raw.import_batch.id` |
| `raw_payload` | `jsonb` | 否 | 来源原始字段 |
| `effective_from` | `date` | 否 | 状态生效日 |
| `effective_to` | `date` | 否 | 状态失效日，NULL 表示仍有效 |
| `note` | `text` | 否 | 备注 |
| `created_at` | `timestamptz` | 是 | 创建时间 |
| `updated_at` | `timestamptz` | 是 | 更新时间 |

### 约束与索引

```sql
unique(symbol, trade_date, status, source_name)
check(status in ('normal', 'suspended', 'st', 'star_st', 'delisting', 'unlisted', 'delisted'))
check(effective_from is null or effective_to is null or effective_from <= effective_to)
index(symbol, trade_date)
index(status, trade_date)
```

### 使用规则

- `market.daily_bar` 只保存可交易日行情，停牌日、未上市日、已退市日、非交易日均无 bar。
- 缺失检测发现交易日无 bar 时，先查本表：状态为 `suspended` / `delisting` 等属正常；`normal` 或缺失则生成 `MISSING_BAR`。
- 选股、回测、模拟推演应优先通过本表判断证券可交易性。

## 10. market.daily_bar_source_compare

### 作用

记录同一证券、同一日期、同一复权口径下，多来源之间的差异。

### 字段

| 字段 | 类型建议 | 必填 | 说明 |
|---|---|---:|---|
| `id` | `bigserial` | 是 | 主键 |
| `symbol` | `varchar(20)` | 是 | 证券代码 |
| `trade_date` | `date` | 是 | 交易日期 |
| `adjust_type` | `varchar(10)` | 是 | 复权类型 |
| `source_a` | `varchar(50)` | 是 | 来源 A |
| `source_b` | `varchar(50)` | 是 | 来源 B |
| `raw_id_a` | `bigint` | 是 | 来源 A raw ID |
| `raw_id_b` | `bigint` | 是 | 来源 B raw ID |
| `close_diff` | `numeric(18,6)` | 否 | 收盘价差异 |
| `close_diff_pct` | `numeric(12,6)` | 否 | 收盘价差异比例 |
| `volume_diff_pct` | `numeric(12,6)` | 否 | 成交量差异比例 |
| `amount_diff_pct` | `numeric(12,6)` | 否 | 成交额差异比例 |
| `is_conflict` | `boolean` | 是 | 是否冲突 |
| `conflict_reason` | `text` | 否 | 冲突原因 |
| `created_at` | `timestamptz` | 是 | 创建时间 |

### 索引

```sql
index(symbol, trade_date, adjust_type)
index(is_conflict)
```

## 10. market.manual_correction

### 作用

记录人工修复审计。人工修复不能静默覆盖 `market.daily_bar`。

### 字段

| 字段 | 类型建议 | 必填 | 说明 |
|---|---|---:|---|
| `id` | `bigserial` | 是 | 主键 |
| `dataset` | `varchar(50)` | 是 | 数据集，例如 `daily_bar` |
| `symbol` | `varchar(20)` | 是 | 证券代码 |
| `trade_date` | `date` | 是 | 交易日期 |
| `adjust_type` | `varchar(10)` | 是 | 复权类型 |
| `field_name` | `varchar(50)` | 是 | 修复字段 |
| `old_value` | `text` | 否 | 原值 |
| `new_value` | `text` | 是 | 新值 |
| `reason` | `text` | 是 | 修复原因 |
| `corrected_by` | `varchar(50)` | 是 | 修复人 |
| `created_at` | `timestamptz` | 是 | 创建时间 |
| `applied_at` | `timestamptz` | 否 | 应用时间 |

## 11. metadata.data_quality_issue

### 作用

记录数据质量问题。

### 字段

| 字段 | 类型建议 | 必填 | 说明 |
|---|---|---:|---|
| `id` | `bigserial` | 是 | 主键 |
| `dataset` | `varchar(50)` | 是 | 数据集 |
| `symbol` | `varchar(20)` | 否 | 证券代码 |
| `trade_date` | `date` | 否 | 交易日期 |
| `adjust_type` | `varchar(10)` | 否 | 复权类型 |
| `source_name` | `varchar(50)` | 否 | 来源名称 |
| `raw_id` | `bigint` | 否 | raw 记录 ID |
| `issue_type` | `varchar(50)` | 是 | 问题类型 |
| `severity` | `varchar(20)` | 是 | `info` / `warning` / `error` / `critical` |
| `description` | `text` | 是 | 问题描述 |
| `expected_value` | `jsonb` | 否 | 期望值 |
| `actual_value` | `jsonb` | 否 | 实际值 |
| `status` | `varchar(20)` | 是 | `open` / `ignored` / `fixed` / `false_positive` |
| `resolved_by` | `varchar(50)` | 否 | 处理人 |
| `resolved_at` | `timestamptz` | 否 | 处理时间 |
| `created_at` | `timestamptz` | 是 | 创建时间 |

### 索引

```sql
index(status)
index(symbol, trade_date)
index(issue_type)
index(severity)
```

## 12. metadata.job_log

### 作用

记录导入、清洗、校验、修复、调度任务。

### 字段

| 字段 | 类型建议 | 必填 | 说明 |
|---|---|---:|---|
| `id` | `bigserial` | 是 | 主键 |
| `job_name` | `varchar(100)` | 是 | 任务名称 |
| `job_type` | `varchar(50)` | 是 | `import` / `normalize` / `validate` / `repair` |
| `batch_id` | `bigint` | 否 | 关联导入批次 |
| `started_at` | `timestamptz` | 是 | 开始时间 |
| `finished_at` | `timestamptz` | 否 | 结束时间 |
| `status` | `varchar(20)` | 是 | `running` / `success` / `failed` / `partial` |
| `rows_read` | `integer` | 是 | 读取行数 |
| `rows_inserted` | `integer` | 是 | 插入行数 |
| `rows_updated` | `integer` | 是 | 更新行数 |
| `rows_failed` | `integer` | 是 | 失败行数 |
| `error_message` | `text` | 否 | 错误信息 |
| `metadata` | `jsonb` | 否 | 额外信息 |
| `created_at` | `timestamptz` | 是 | 创建时间 |

`metadata` 中的 `_job_lease` 是基础设施保留键，业务写入使用它会被 repository 拒绝：新建 `running` 记录必须带 `_job_lease.version=process_slot_v1`，`finish` 不允许改写已写入的租约。死亡判定、自动收敛范围和操作人显式出口见 [系统关系](../relations/system-map.md) 的工具边界小节。

## 13. metadata.data_source

### 作用

记录数据源配置和默认优先级。

### 字段

| 字段 | 类型建议 | 必填 | 说明 |
|---|---|---:|---|
| `id` | `bigserial` | 是 | 主键 |
| `source_name` | `varchar(50)` | 是 | 来源名称 |
| `source_type` | `varchar(20)` | 是 | 来源类型 |
| `priority` | `integer` | 是 | 默认优先级，越小越高 |
| `is_active` | `boolean` | 是 | 是否启用 |
| `description` | `text` | 否 | 说明 |
| `config` | `jsonb` | 否 | 非敏感配置 |
| `created_at` | `timestamptz` | 是 | 创建时间 |
| `updated_at` | `timestamptz` | 是 | 更新时间 |

### 约束

```sql
unique(source_name)
```
