# 数据库 Schema 规划

[研究 DuckLake](../data/20261229-0715-research-ducklake.md)独立保存 market、factor、fundamental、参数引用、tail 与 audit.batches。该投影不变更 ORM、应用库表或索引。

本文记录 V1 数据中心的初始表契约及后续已落地表域。当前模型与各库初始化代码是实现证据：主库 `app/database/session.py`、研究库 `research_session.py`、账本 `positions_session.py`。仓库没有 Alembic 迁移目录；主库以显式兼容桥维护既有 schema，尚无完整版本化迁移与回退体系。

## 分篇导航

| 分篇 | 内容 |
| --- | --- |
| [V1 初始表契约与优化设计](schema-plan-v1-contracts.md) | §1–3、第 4–13 节、§14–15 设计原则、表清单与索引 |
| [当前已扩展表域清单](schema-plan-extended-domains.md) | §16 逐表清单（字段、约束、索引与域归属） |
| [温层 Parquet 研究层表](schema-plan-warm-layer.md) | §17 判定标准、现有温层研究表与可信层关系 |

## 16. 当前已扩展表域

逐表清单见[当前已扩展表域清单](schema-plan-extended-domains.md)；本节保留共享正文、历史版本成员与控制面大表物理布局的引用锚点。

### 原始快照与因子运行的共享正文

新控制库初始化时启用，旧库通过[离线迁移](../relations/trusted-daily-data-center.md#共享-json-正文迁移)显式切换。两种布局保留同名、同列、同类型的逻辑读取。迁移后物理关系如下。

| 对象 | 约束与用途 |
| --- | --- |
| `metadata.json_body` | `id BIGINT` 主键、`digest VARCHAR UNIQUE NOT NULL`。每份 JSON 原文的 UTF-8 SHA-256 只有一个登记。正 ID 由 `json_body_id_seq` 分配。普通正文只占 `body JSON` 或 `pdf BLOB` 之一。第三期结构化正文标记 `is_part=true`，这两列均空。负 ID 为历史索引，不另存正文 |
| `metadata.json_body_history` | 负 ID 主键。普通正文只占 `body JSON` 或 `pdf BLOB` 之一，结构化正文只保留 `is_part` 标记。日常增量不重写历史行组 |
| `raw.vendor_snapshot_refs`、`factor.factor_run_refs` | 沿用原表列序、索引、业务 ID 和默认序列。`raw_payload`、`metadata`、`parameters` 改存 BIGINT 正文 ID。旧版双列引用仍保留原生 JSON 参数。SQL NULL 不登记，JSON null 有独立正文 |
| `raw.vendor_snapshot`、`factor.factor_run` | 只读视图解析引用，缺失正文时读取该值报错。原 ORM 模型保留，显式 SQL 写视图不受支持 |

第三期五个 `metadata.evidence_*` 视图读取固定 DuckLake 文件及同名 `_hot` 增量表。`vendor_items` 与 `revisions` 以摘要复用内容，负部件 ID 来自封存表，正 ID 在热表内连续分配。`parts` 以正文 ID 保存原文头尾、类型与修订引用，`observations` 以正文 ID 和序号保存有序观测，`status` 保存日期、状态和可选证券代码。对外仍返回完整 JSON。仅能逐字节还原的格式拆分，其他格式保留原文。

正文登记和引用行通过同一 SQLAlchemy 事务写入。命中摘要后再比对原文，更新只切换本行的引用。业务行删除或改写不会立即删除历史正文。反向迁移可还原全部仍有引用的业务记录，不保留已无业务引用的正文。

### 早期版本成员

`shared_lake/v4b` 的六张只读表只服务固定的早期发布。`capture_headers` 保存批次边界和采集属性，`capture_members` 保存同版选中行 ID、批内序号及可空的批次 25 原 ID，`vendor_members` 保存供应商 ID、来源属性、时间与无法重算的哈希。`raw_residue` 保存例外行，`residue_copies` 为重复内容保存独立 ID、批次和时间。`factor_members` 按因子名称与版本记录原运行 ID、更新时间及创建时间。对外列序、定点精度、空值与重复数保持不变。

### 第四期原件登记

[4A 离线切换](../relations/trusted-daily-data-center.md#第四期原件与参数)后，`metadata.json_body` 和 `json_body_history` 改为同名兼容视图。快照与因子运行的引用表、序列和接口不变。

- `metadata.original_index` 保留原正负 ID 主键和唯一 SHA-256。已封存的正文标记为 `sealed`，第三期结构化引用及本地独有短正文为 `local`，新组装的正文为 `recipe`。SQL NULL 不登记，JSON null 有正文。
- `original_recipes` 记录正文 ID、类型、原始间隔与有序引用，`original_blocks` 按摘要唯一存储新片段。正序号引用相应类型的封存字典，负序号引用本地字典。每份组装记录的间隔数必须比引用数多一。
- 只读 `original_payload` 和 `original_dictionaries` 连接 `filing`、`response`、`parameters` 三组数据和字典。业务视图照常返回 JSON，写入经原 ORM 事务。显式还原会把现有引用与后续增量重新展开为业务列。

### 第四期控制窗口与增量

[4C 历史复用](../relations/trusted-daily-data-center.md#第四期控制面历史与原始记录)把 `market.daily_bar`、`adjustment_factor`、`valuation_snapshot`、`fundamental.financial_statement`、`financial_indicator`、`financial_statement_revision`、`raw.daily_bar` 和 `raw.financial_payload` 变为同名只读视图。ORM 映射不变，物理写表为各自的 `_hot`，保留原序列、列、业务唯一键和 ID 唯一性。

- `control_history` 中的固定视图绑定已核对的文件，原始层视图带 `raw_` 前缀。表 `masked` 以关系名和原行 ID 标识被更新或删除的历史行。表 `adjustment_labels` 按 ID 记录单独变化的发布 ID 与更新时间。
- `raw_receipts` 以关系名和采集 ID 为主键，保存原文所在行 ID、批次和日线采集时间。仅直接引用同表更早的可见实体，不允许多跳、实体重号或孤立引用。`raw_writers` 按原始表名保留一个事务计数器，写入与更正竞争同一行，阻止旧快照串改引用。
- ORM 和已适配批处理按原逻辑名查询。增量写入由 `history_writes` 路由，冲突更新原始记录须显式给定每行 ID。原生批量导入在分配序号时同时校验引用 ID。变更主键或业务键在提交前核对逻辑表，复权标签、更新遮挡、批量预处理和引用均随事务回滚。

### 第五期历史版本成员

`shared_lake/v5a` 在 `main.ic_bounds` 按证券与因子保存起止交易日，在 `ic_attributes` 保存原版名称、运行 ID 与两个时间戳，在 `ic_exception` 按证券、交易日和因子保存差异原值（DECIMAL(24,10)）。共 32,865 个范围、一组属性、一行例外。11 月两版发布的相同记录直接按封存清单复用，不新增事实表。主库和研究库的表结构、业务主键不变。

`shared_lake/v5files` 外部登记目录有 15 张物理表。八张 `blocks` 对应温层七类结构和无行号的因子变体。三张 `vendor` 分别是同花顺日线、复权和事件。四张 `quarantine` 分别是修复失败的原始日线、标准日线、复权及隔离行业因子。硬链接别名和版本映射见[历史文件目录](../relations/system-map.md#历史文件目录)。

`shared_lake/increments` 按逻辑表和物理列型指纹分组，DuckLake 表只指向已核对的新增文件。`index.json` 记录父代、发布汇总摘要、非空快照顺序及目录摘要。发布汇总中的 `lake_increment` 固定逐表 manifest 摘要与硬链接。完整继承时汇总保留 `inherited_rows`，不声明空表。

分区可带内部引用列。控制窗口的 `__frozen_body_id` 指向 4C 固定行，保留原始记录编号、批次、观察时间或复权发布标记等独立字段。研究估值的 `__valuation_owner` 直接指向含完整数值的祖先版本，当前行保留证券、交易日和观察时间。无引用行保存完整内容。引用仅在逐字段相同且回读一致时成立。逻辑视图隐藏内部列，沿用原列类型和顺序。见[温层增量发布](../relations/system-map.md#温层增量发布)。

### 控制面大表的两种物理布局

新库仍由 ORM 建表。显式运行[离线归档](../relations/trusted-daily-data-center.md#控制面大表归档)后，原名保留为同列、同类型的 DuckDB 持久视图。历史来自独占 Parquet 或经全列验证的 DuckLake 131 固定文件集合。增量仍归本表所有。读者继续按原名查询，写者由 `app.database.control_archive.write_table` 在当前 catalog 内选择物理表。

| 逻辑表 | 迁移后的写入表 | 历史记录的处理 |
| --- | --- | --- |
| `factor.factor_value` | `factor.factor_value_hot` | 同键重算先将历史行按原 ID 和时间戳转入热表，事务内屏蔽旧行，再按原四列唯一键 upsert。保留 `DECIMAL(24,10)`、版本和 `run_id`。失效操作同时处理历史与热表 |
| `market.security_status_event` | `market.security_status_event_hot` | 按 `symbol, trade_date, status, source_name` 在全集防重，保留来源、批次、JSON 原文、有效区间和时间戳。BaoStock 按原对账规则只补缺失观察 |

`control_archive.files` 以逻辑表名为主键，记录所有者主库绝对路径、文件绝对路径、SHA-256 和行数。`control_archive.masked_factor` 以已被替换或删除的归档行 ID 为主键。`control_archive.visible_factor` 用反连接排除这些 ID。独占归档重写当前有效行并清空热表与屏蔽表。共享布局的清单指向固定 READY，`control_archive.deltas` 只登记本库拥有的增量文件。折叠保留屏蔽 ID 及同 ID 的修订热行，不复制固定历史。回迁时还原原表名及索引，移除以上内部对象。序列沿用原高水位，检查缺失序列时按逻辑表最大 ID 修复。

