# 项目记忆 · 数据、时点与存储踩坑

返回[项目记忆](README.md)。数据可信性、行业/财务/估值时点、存储与日线约束。

- 文档容易低估代码进度，尤其是 V4 研究入口、V6 工作台、上层代理因子、schema 扩展和数据工具边界。
- 行业时点已于 2026-11-11 补齐真实变迁史：`market.security_industry_history` 由申万归属变动表写入 11,963 条生效区间 / 5,585 只标的（source `sw_industry_history`，采集服务 `app/services/industry_history_collection.py`，适配层 `app/data_sources/sw_industry.py`），行业族因子与估值行业内分位按目标交易日时点标签取值。旧口径「当前标签回填（`current_label_backfill_20261024`）」只在缺区间时回退；行业族与财务族把 `fallback_symbols` 写入运行元数据，估值行业内分位与截面中性化路径（`factor_cross_section.py`、`valuation_factors.py`）只回退、不写元数据。**ST 历史时点仍不可得**，与行业不再是同一缺口，不得再合并表述。
- 财务因子已有公告日次日生效及报表修订留痕；供应商历史首次可得时间与完整修订证据仍须单独认证，不能把消费日期守卫当作全历史 PIT 证明。
- 估值/财务消费时间边界不同：估值按交易日 `<=` 读取供次日信号使用，财报公告日严格 `<` 才生效；这是消费守卫，不是供应商历史首次可得性认证。补采的 `research.valuation_history` 仍为 `pit_verified=false`，不能仅凭日期过滤认定无前视。
- 估值数据：Eastmoney clist 接口可免 cookie 批量取当前总市值/流通市值/PE/PB（f20/f21/f9/f23），但不支持指定历史日期；东方财富估值分析日期接口可返回指定交易日的 PE_TTM/PB_MRQ 等供应商记录，按入口分别采集到 raw 留痕或温层 `research.valuation_history` 研究表；不能把 raw-only 补采脚本与温层发布混为一谈。历史接口不提供可认证的首次可得时间或修订版本，故回填尚不能用于历史全市场收益回测。Xueqiu kline 入口需要 cookie，是否配置以运行环境为准。
- **2026-10-21 拆分第二阶段完成**：`market.daily_bar`、`raw.daily_bar`、`market.adjustment_factor`、`factor.factor_value` 四张大表已完成控制面瘦身（`stock_master.duckdb` 从 4,397 MiB 降至 535 MiB，-87.8%），历史数据由 `data/warm/exported/` 中的 Parquet 温层承接。新增 `WarmLayerStore` 在内存 DuckDB 中合并 Parquet 历史与控制面热窗口，reader 无需改动 SQL 即可读到完整时间序列。`daily_loop`、因子计算、低价超跌反弹回测均已验证通过。
- `market.daily_bar` 的 `UniqueConstraint` 已修正为 `(symbol, trade_date, adjust_type)`，`AdjustmentBuildService.rebuild_qfq` 已改为 `INSERT ... ON CONFLICT DO UPDATE` 以规避 DuckDB 同事务 DELETE 不可见问题。
- **研究读路径默认走温层**（2026-10-22）：当时诊断的控制面 `market.daily_bar` 只有约 59 个交易日热窗口（不是实时容量声明），任何跨年回测/IC 都必须读 `data/warm/exported/` 的 Parquet。改回测或研究读路径时，ORM 仓库与 `repositories/research_read.py` 这对孪生实现要同步改。
- 温层连接不要 ATTACH 控制面 DuckDB：DuckDB 禁止同一文件被两个句柄打开（其一为读写）时报 `Unique file handle conflict`。用 `attach_control=False` 建纯 Parquet 连接，控制面读取继续走已打开的 ORM session。
- **DuckDB 跨进程写互斥**：当前采用 `app/utils/duckdb_write_lock.py` 的 OS 互斥锁，常驻 `.guard` 文件维持稳定锁对象，PID 文件仅作诊断；不得按年龄抢占活跃锁或删除 `.guard`。主库与研究库分域协调；API 研究库初始化及请求同样使用研究锁。早期 `O_EXCL`/stale 抢占描述已被取代，当前边界见 [系统关系](../relations/system-map.md)。
- **拆库迁移的两个坑**（2026-10-24，`migrate_strategy_to_research.py`）：①旧表经兼容桥 ALTER 追加的列在物理尾部，列序与 ORM 目标表不一致，`INSERT SELECT *` 会把 artifact_hash 塞进时间戳列报 Conversion Error——必须按目标列名显式 SELECT（`information_schema.columns`，注意 catalog 名是 `current_database()` 不是 'main'）；②ORM 的 sequence 建在库默认 schema（`nextval` 不带前缀），迁移后要在 research 库默认 schema `DROP+CREATE SEQUENCE START max(id)+1`（DuckDB 无 ALTER SEQUENCE RESTART），否则新插入从 1 开始撞主键。
- **P2 偏差源回填的两个近似假设**（2026-10-24，影响一切消费这些表的数字解读）：①涨跌停回填（控制面 97% 覆盖）对历史期 ST 用 name 前缀近似当前期——主板 ST 的 5% 带宽在历史上被高估为 10%（偏宽松方向）；②行业时点表在 2026-10-24 只是「当前标签回填」（source=`current_label_backfill_20261024`，5,579 只、effective_from=上市日，假设行业从未变更），该近似已于 2026-11-11 由申万真实生效区间替换，但 2026-10-24 至 2026-11-11 之间产出的行业相关数字仍带此近似，解读时要追溯运行日期。
- DuckDB `corr()` 对退化分组返回 **NaN 而不是 NULL**，写进 `DECIMAL` 列会抛 `Conversion Error: Could not cast value nan`。任何 SQL 聚合结果写入定点列之前都要先过滤 NaN/inf。
- 涨跌停价格不能用「涨跌幅≈10%」反推校验：当日收盘涨 10% 不等于收盘价等于涨停价。正确校验是不变式 `high <= limit_up` 且 `low >= limit_down`（剔除上市前 5 个交易日后真实违规率 0.092%）。推导锚点必须是当日自身的 `pre_close`，不能用前一行的 `close`（除权除息日两者不等）。
