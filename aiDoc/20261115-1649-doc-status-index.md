---
doc_type: index
status: current
as_of: 2026-12-30
note: >-
  由 scripts/doc_status_index.py 生成。索引日期取全部原文中最近的核实日。
---
# 文档状态索引

合计 459 份带时间戳文档，不含自动生成的索引页。按状态查明细：

- [现行文档 · 数据、规划及其他主题](20261228-0000-doc-status-current.md)（43 份）
- [现行文档 · 研究](20261228-0000-doc-status-research.md)（188 份）
- [一次性快照 · 回测、实验和清单](20261228-1417-doc-status-snapshots.md)（179 份）
- [部分被取代与已撤销](20261228-1417-doc-status-superseded.md)（49 份）

## 按需查询（不整表读入）

```bash
python scripts/doc_status_index.py --query <关键词>
python scripts/doc_status_index.py --status <状态> [--query <关键词>]
python scripts/doc_status_index.py --doc <文件名或路径后缀>
```

## 如何引用

- `current` 的决策或口径仍然有效；`snapshot` 须注明日期及当时的偏差声明。
- `partially_superseded` 只可引用仍有效的部分，取代去向见 `superseded_by`。
- `withdrawn` 已撤销，仅保留作审计。原文 YAML 为状态真源，索引只做聚合。

重建：`uv run --project backend python scripts/doc_status_index.py`；只读核对加 `--check`。完整规则见[文档维护](constraints/document-maintenance.md)。
