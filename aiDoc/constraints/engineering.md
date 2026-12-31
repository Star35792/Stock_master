# 工程规则（硬约束）

> 本文件与根 [`AGENTS.md`](../../AGENTS.md) 共同构成项目级 AI 协作规则真源，承载完整条款；触碰分层、数据可信链、存储容量、代码风格或验证入口时必读。

## 分层架构

依赖方向固定为 `api / scripts / scheduler → services → repositories → models / database`。

- API 层只处理 HTTP 语义、参数校验与响应，不直接写 SQL；Service 层编排业务流程，不处理 HTTP 请求对象；Repository 层负责数据库读写与查询，不承载业务决策；Model 层只定义 ORM 表结构与关系。
- 外部数据源适配器只负责获取和初步解析数据，不直接写 `market`。
- 当前 schema 由各库 ORM 初始化、主库显式兼容桥与专项维护脚本维护，尚无完整版本化迁移与回退体系；schema 变更仍须经过既定评审、幂等升级与验证，不得把启动初始化当作任意改库授权。

## 数据中心

- 任何外部数据源默认不可靠。CSV、API、AKShare、QMT、手工补录都必须先进 `raw` 留痕。
- `market` 是唯一可信消费层，供查询、因子、策略和回测使用；策略和回测不得直接读取外部接口或 `raw`。
- `system` 域记录任务、质量问题、来源配置和修复审计；人工修复不能静默覆盖，必须写审计记录。

## 存储容量与单份数据

- 本机每项必要事实只保留一份权威数据：不得自动创建全库备份、长期 `.backup-*` 副本或无限增长的临时产物。主库、研究库、持仓账本、智能体状态库与有效温层 release 链各有职责，不互为备份。
- 调试、测试、采集、修复、导出前优先只读查询、内存处理与摘要输出。确需落盘时先明确唯一用途、受控目录、大小或数量上界、事实源/引用与清理时机；同来源、同业务键、同内容的重复采集须幂等，真实变化的原始版本仍须留痕。
- 每次任务收尾盘点本轮新增和变大的数据、测试与临时文件：成功和失败路径都要清理自身生成且无引用的可再生产物，并保留必要的审计摘要、哈希与错误记录。不能证明可删的来源证据、WAL、有效温层 release、研究引用不适用自动清理规则。
- 清理前核对 active 指针、温层父链 snapshot/delta 语义、研究/审计引用和必要 raw 血缘，并验证行数、manifest 或校验值；不得仅凭文件名、时间或体积删除。执行环境拒绝删除时报告阻断，不用改名、脚本包装或其他工具绕过。

## 代码风格

- 使用 Python 3.13、FastAPI、SQLAlchemy 2.x。字段命名 snake_case；证券代码统一 `symbol`、交易日期统一 `trade_date`、复权类型统一 `adjust_type`。
- 核心价格、金额和比率必须使用精确定点类型：DuckDB 用 `Numeric`/`DECIMAL`，Parquet 用 `DECIMAL`，不得用浮点保存核心金融数据。
- 同一类可机械识别的错误反复出现时，优先改进代码结构、类型约束、lint、测试或 CI；文字规则和 Skill 主要承载仍需判断的事项，不堆叠同义提醒。

## 验证入口

- 本地与 CI 共用同一入口。从仓库根运行 `uv run --project backend python scripts/ci_check.py --scope all`（也可选择 `backend` 或 `frontend`）；脚本自行进入对应模块目录，按步失败即停并保留退出码。Windows 上不要用裸 `python`（可能是商店别名，只会静默失败）。
- 单模块命令与门写在该模块自己的 `AGENTS.md`；改公共门本身必须同步更新契约测试 `../../backend/tests/test_ci_check_runner.py`。
- backend 门另挂 `scripts/research_qualification_gate.py --report`：报告研究资格门槛状态而不把研究未达标转成构建失败；晋级判定仍用默认 fail-closed 模式。
