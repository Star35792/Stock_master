# libs · 模块规则

作用域：`libs/**`（上游 SDK 副本）。跨模块规则见根 [`AGENTS.md`](../AGENTS.md)。

供应商协议实现位于 `backend/app/data_sources/`（`tencent.py`、`tdx_package.py`、`sina_adjust.py`、`vendor_symbols.py`），不属于 `libs/`。

## hithink_sdk/（vendored 上游副本）

- 上游同花顺 MarketDB SDK 的整目录副本，发行包名 `marketdb`，`requires-python >=3.11`。**后端不 import 它**：HiThink 取数走 `backend/app/data_sources/hithink.py` 自己的 urllib 实现。
- 不在任何检查门的命令范围内（`ci_check.py` 只 lint `app tests scripts ../scripts/ci_check.py`，pytest `testpaths = ["tests"]`）。注意 `backend/pyproject.toml:54` 的 `extend-exclude = ["libs/hithink_sdk"]` 是相对 `backend/` 解析的，实际指向不存在的路径，不构成保护——不要因此把该目录加进 Ruff 目标。
- 它的 `README.md` 描述的是上游 monorepo 布局（例如 `python/tests/`），本仓库没有那些路径，不要照其指令执行；README 内容受 `libs/hithink_sdk/tests/test_public_docs_governance.py` 断言约束。
- 只做整体上游同步并注明来源版本，不做本地分叉、不做风格重构。
