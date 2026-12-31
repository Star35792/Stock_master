# 项目记忆 · 长期事实

返回[项目记忆](README.md)。本分篇只记录跨任务稳定有效的项目事实，不记录一次性过程。

## 稳定事实

- 用户要求量化研究负责人牵头，以个人实际费率下的纯股策略为基准，优先优化选股和持仓，持续跟踪扣费收益、最大回撤与夏普的共同改善。买卖须说明投资依据与退出信号，数据不足先补采。费表事实见下项，职责与验收以[根协作规则](../../AGENTS.md#量化策略优化验收)为准。

- 五万元主板与境内行业 ETF 研究账户的[最新佣金口径](../research/20261228-1532-personal-mixed-costs.md)分别为万 1.3 起收 1 元、万 0.5 起收 0.50 元。按用户给定假设双向计算。条件单可用，未指定必须采用的跌幅或最低仓位。

- 价值筛选测试的隔离范围包括数据库、报告目录和启动时补跑。默认报告目录的清理逻辑会淘汰旧报告与跟踪文件。测试启动应用前由 `backend/tests/conftest.py` 将 `PRICE_VALUE_SCREEN_DIR` 指向测试库同一临时根，并关闭筛选与输入准备两个后台任务。排查“缺日历”时先按主库 `metadata.job_log` 的任务编号、产物名和快照哈希确认来源，空测试库也能生成同类报告。

- 2026-11-19 用户要求停止跟踪 Gitee，项目唯一 Git 远程改为 `origin=https://github.com/Star35792/Stock_master.git`，主线为 `main`；要求选择约束较强的开源许可证，原创代码采用 `AGPL-3.0-only`，见根目录 `LICENSE` 与 `README.md` 的许可证说明。`libs/hithink_sdk/` 保持上游 `Proprietary` 声明，不纳入原创代码的 AGPL 授权。

- 2026-11-19 用户要求按整体需求分阶段建设 DeepSeek 业务智能体，明确选择独立 SQLite `data/agent.db` 保存产品会话、计划检查点与用户显式记忆。开发协作的项目记忆仍放本目录；两者不互作事实源。整体需求清单与后续阶段见 `aiDoc/plans/20261119-1049-agent-overall-plan-and-sqlite.md`；第一阶段不代表已交付规划、权限或全流程执行。

- 用户希望 vibe coding 时由 AI 主动维护产品、架构、代码规则、计划和记忆文档，不要让用户手动追文档。
- 用户希望调试前端时同时启动后端，通过真实 FastAPI 接口联调；隔离样本与接口测试可补充反例，不能只启前端 mock 后就声称前后端验收完成。
- 用户要求测试临时目录由其手动清理：AI 提供受限脚本及命令，只做预览，不代执行 `--apply`。入口 `scripts/cleanup_test_artifacts.py` 只接受 `backend/.pytest_tmp/` 下精确运行目录名，默认输出大小、数量和清单摘要，拒绝链接/越界，不涉及业务库、WAL 或温层。
- 项目文档采用分层嵌套的 `AGENTS.md` 与 [`aiDoc/constraints/`](../constraints/) 共同作为 AI 协作规则唯一真源（根 `AGENTS.md` 承载跨模块红线与路由，约束分篇承载完整条款，`backend/`、`frontend/`、`scripts/`、`libs/` 各自的 `AGENTS.md` 承载模块规则，就近优先），`AGENT.MD` 仅为兼容入口、不承载规则；`aiDoc/` 仍是唯一项目文档目录，同时承载正式设计和轻量 reference。
- 当前项目已经进入较大体量阶段，常驻上下文受预算约束（见[文档维护与上下文预算](../constraints/document-maintenance.md)），默认按入口和约束路由精确读取相关文档，避免全量读取、整表读入状态索引或重复加载细则。
- 日级数据→因子闭环由 `app/scheduler/daily_loop.py` 编排：行情同步完成后，按开关暂存构建 `curated/prices_qfq`，因子绑定暂存输入计算，经认证后发布并激活 market/curated release；失败不发布，任务留痕于物理 `metadata.job_log`（业务域称 system）。存储细节见 [系统关系](../relations/system-map.md)。
- **存储偏好：本机只保留必要事实的单份权威数据，不做自动备份。** `backend/data/stock_master.duckdb` 是主事实库；研究库、手工 SQLite 账本、有效温层 release 链各自保存不同事实，不是主库备份。旧全库副本、过期 staging 和可重建缓存应有清理路径；清理前核对 active/父链/审计引用。2026-10-13 曾清理 6 个历史全量副本（31.6 GiB），背景见 `aiDoc/relations/20261013-2207-storage-diagnosis-and-plan.md`。
- 用户明确选择估值筛选仅保留最新全量报告及跟踪 cohort；历史 `price_value_screen` 任务只需留日期、状态、数量和快照哈希摘要，不需保留旧报告 JSON，并接受旧全量报告无法精确回看的影响。
- 2026-11-12 主库压缩实跑暴露过普通索引丢失；现行 `compact_control_plane.py` 已改为复制源库全部显式索引，索引复制或 ORM 唯一约束恢复失败时拒绝发布，并在 `free_blocks=0` 时跳过无收益重建。压缩后仍用 `restore_indexes --dry-run` 核对覆盖；旧文档中“每次必须手工恢复 63 个普通索引”是修复前的历史操作记录。
- 2026-10-13 存储诊断中的 `market.daily_bar.qfq` 行是 `none × adjustment_factor` 的确定性产物（1036 万行中 99.99% 可精确复现），属于可派生的存储冗余；但 `app/lake/curated.py` 与 `app/services/adjustment_build.py` 直接读这些行，移除前必须同步改造读取路径。
- CodeGraph 已为本仓库建好代码图谱索引（本地 `.codegraph/`，全部 gitignore，不进 git）：687/692 个代码文件入图，仅 `backend/outputs/*.py` 未索引；`aiDoc/` 文档层不入图，仍按 reference 读取。Qoder 已注册 user 作用域 MCP 连接器 `codegraph`（stdio，单工具 `codegraph_explore`，一次调用返回相关符号源码 + 调用路径，等价于 Read）。踩坑：`PATH` 上的 npm `codegraph` 是旧版 0.9.8，`status` 会漏报待同步文件；应使用本机 1.6.2（`C:/Users/liuzu/AppData/Local/codegraph/current/bin/codegraph.cmd`），且它需要显式把 node 加进 `PATH`。后台 daemon 可能已退出（watchdog 自杀），CLI 使用前先跑一次 `codegraph sync`（秒级）。
- 2026-11-15 后端门实跑基线：`scripts/ci_check.py --scope backend`（Ruff + pytest）通过 1,608 项、按预期跳过 2 项，约 116s。`aiDoc/plans/roadmap.md` 里的「226 项通过」是 2026-07-22 PostgreSQL/Alembic 旧阶段快照，不得再作为当前验收基线引用。
- 前端运行时自 2026-11-15 起全量迁移到 **Bun**（含 CI）：版本 pin 在 `frontend/.bun-version`（1.4.2），锁文件 `frontend/bun.lock` 已入库并由 `.gitattributes` 固定 LF，`package-lock.json` 与 `.nvmrc` 已删除。门为 `bun test` + `bun run build`（17 项前端测试），`scripts/ci_check.py` 只认 PATH 上的 `bun`，缺失即退出 127 且**不回退** npm/pnpm（有契约测试锁定）。踩坑：`vue-tsc` 3.3.7 在 Bun 运行时下对 `./App.vue` 报 3 次 TS2307，而真实 node 与单独 `vite build` 均正常——是 vue-tsc/Bun 兼容缺陷，3.3.14 已修复，`package.json` 须保持 `^3.3.14`；另一坑：`test` 脚本若仍写 `node --test`，Bun 会报 "Cannot use test outside of the test runner"。
- **库路径与 `.env` 都按当前工作目录解析**（`app/config/settings.py` 默认值是 `data/...` 相对路径，`env_file=".env"` 同样相对）：从仓库根运行不会报错，而是静默另建一份空 `data/stock_master.duckdb`、另一把 `data/research_write.lock` 并跳过 `backend/.env`。任何后端命令一律从 `backend/` 起（`scripts/ci_check.py` 自己 `cwd=` 各步目录，是唯一与工作目录无关的入口）。
- Windows 上裸 `python` 可能是商店别名（`WindowsApps`），只会静默失败或开商店页；本仓库统一用 `uv run --project backend python ...`，CI 与本地同一口径。
- 文档状态索引是**生成物**：`scripts/doc_status_index.py` 从各时间戳文档 frontmatter 生成 `aiDoc/20261115-1649-doc-status-index.md`，`--check` 只比不写；`backend/tests/test_doc_status_index.py` 锁住缺 frontmatter、悬空 `superseded_by` 与索引漂移三类违约，它跑在 backend 全量 pytest 内因此已随 CI 生效。`superseded_by` 路径相对 `aiDoc/`。
