# 证据记录样例

本例示范时间戳证据文档的头部、状态迁移与引用边界；字段与阈值以根 `AGENTS.md` 和[文档状态索引](../20261115-1649-doc-status-index.md)为准。

## 头部

```markdown
---
doc_type: evidence
status: snapshot
as_of: 2026-12-30
note: 一句话说明适用范围与不可外推的边界
---
```

- 文件名前缀 `yyyyMMdd-HHmm-`，时间取当前系统精确到分钟。
- `doc_type` 取 `decision / plan / evidence / analysis / config / index`；`status` 取 `current / snapshot / partially_superseded / withdrawn`。
- 状态真源在文档自己的 frontmatter；改状态后运行 `scripts/doc_status_index.py` 重建索引并用 `--check` 确认无漂移。

## 正文约定

- 记录当时口径、输入版本、校验值、通过/失败与未决项；**保留负结果**，不改写历史事实。
- 新决策推翻既有时间戳文档时，新写一份文档，并把被取代文档的 `status` / `superseded_by` / `note` 改掉，而不是整篇重写旧正文。
- 证据层不承载当前状态，也不复制真源正文；引用前先看 `status`，`snapshot` 只作当时快照。
