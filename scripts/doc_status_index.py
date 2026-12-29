"""Generate and verify the aiDoc timestamped-document status index.

Status truth lives in each document's own YAML frontmatter; this script only
aggregates it into the status index and its linked pages. Run with
``--check`` to fail on any index drift or invalid timestamped document.

Standard library only, and must work from any current working directory.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
AIDOC = REPO_ROOT / "aiDoc"
INDEX_NAME = "20261115-1649-doc-status-index.md"
INDEX_PATH = AIDOC / INDEX_NAME
CURRENT_PATH = AIDOC / "20261228-0000-doc-status-current.md"
RESEARCH_PATH = AIDOC / "20261228-0000-doc-status-research.md"
SNAPSHOT_PATH = AIDOC / "20261228-1417-doc-status-snapshots.md"
INDEX_PATHS = (INDEX_PATH, CURRENT_PATH, RESEARCH_PATH, SNAPSHOT_PATH)

DOC_TYPES = ("decision", "plan", "evidence", "analysis", "config", "index")
STATUSES = ("current", "snapshot", "partially_superseded", "withdrawn")
STATUS_LABEL = {
    "current": "现行有效",
    "snapshot": "一次性快照",
    "partially_superseded": "部分被取代",
    "withdrawn": "已撤销",
}

STAMPED = re.compile(r"^20\d{6}(-\d{4})?-.*\.md$")
KEY = re.compile(r"^([a-z_]+):(?:\s*(.*))?$")
LIST_ITEM = re.compile(r"^\s+-\s+(.*)$")


class DocEntry:
    def __init__(self, path: Path, meta: dict[str, object]) -> None:
        self.path = path
        self.meta = meta

    @property
    def rel(self) -> str:
        return self.path.relative_to(AIDOC).as_posix()

    @property
    def status(self) -> str:
        return str(self.meta["status"])

    def link(self, entry: str) -> str:
        """Render a ``superseded_by`` entry as a link valid from the index file.

        Entries are relative to ``aiDoc/``; ``../`` reaches the repository root.
        """
        target = (AIDOC / entry).resolve()
        if not target.exists():
            return f"`{entry}`"
        try:
            rel = target.relative_to(AIDOC).as_posix()
        except ValueError:
            rel = "../" + target.relative_to(REPO_ROOT).as_posix()
        return f"[`{rel}`]({rel})"


def parse_frontmatter(path: Path) -> dict[str, object] | str:
    """Return the frontmatter mapping, or an error string describing the defect."""
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        return "missing YAML frontmatter"
    lines = text.splitlines()
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return "unterminated YAML frontmatter"

    meta: dict[str, object] = {}
    superseded: list[str] = []
    note: list[str] = []
    mode = ""
    for line in lines[1:end]:
        item = LIST_ITEM.match(line)
        if mode == "superseded_by" and item:
            superseded.append(item.group(1).strip())
            continue
        if mode == "note" and (line.startswith("  ") or not line.strip()):
            if line.strip():
                note.append(line.strip())
            continue
        matched = KEY.match(line)
        if not matched:
            return f"unparsable frontmatter line: {line!r}"
        key, value = matched.group(1), (matched.group(2) or "").strip()
        mode = key
        if key == "superseded_by":
            superseded = []
            meta[key] = superseded
        elif key == "note":
            note = []
            meta[key] = ""
        else:
            meta[key] = value
    if superseded:
        meta["superseded_by"] = superseded
    meta["note"] = " ".join(note)
    return meta


def validate(path: Path, meta: object) -> list[str]:
    if isinstance(meta, str):
        return [f"{path}: {meta}"]
    problems: list[str] = []
    for key in ("doc_type", "status", "as_of"):
        if not meta.get(key):
            problems.append(f"{path}: missing {key}")
    if meta.get("doc_type") not in DOC_TYPES:
        problems.append(f"{path}: doc_type={meta.get('doc_type')!r} not in {DOC_TYPES}")
    if meta.get("status") not in STATUSES:
        problems.append(f"{path}: status={meta.get('status')!r} not in {STATUSES}")
    as_of = str(meta.get("as_of", ""))
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", as_of):
        problems.append(f"{path}: as_of={as_of!r} is not YYYY-MM-DD")
    return problems


def collect() -> tuple[list[DocEntry], list[str]]:
    entries: list[DocEntry] = []
    problems: list[str] = []
    for path in sorted(AIDOC.rglob("*.md")):
        if path in INDEX_PATHS or not STAMPED.match(path.name):
            continue
        meta = parse_frontmatter(path)
        problems += validate(path, meta)
        if isinstance(meta, dict):
            entries.append(DocEntry(path, meta))
    return entries, problems


def render_table(entries: list[DocEntry]) -> list[str]:
    if not entries:
        return ["_（无）_", ""]
    rows = ["| 文档 | 类型 | 截至 | 取代/去向 | 备注 |", "| --- | --- | --- | --- | --- |"]
    for entry in entries:
        sup = entry.meta.get("superseded_by") or []
        sup_text = "、".join(entry.link(item) for item in sup) if sup else "—"
        note = (entry.meta.get("note") or "—").strip()
        rows.append(
            f"| [`{entry.rel}`]({entry.rel}) | {entry.meta['doc_type']} "
            f"| {entry.meta['as_of']} | {sup_text} | {note} |"
        )
    return [*rows, ""]


def index_header(title: str, as_of: str) -> list[str]:
    return [
        "---",
        "doc_type: index",
        "status: current",
        f"as_of: {as_of}",
        "note: >-",
        "  由 scripts/doc_status_index.py 生成。索引日期取全部原文中最近的核实日。",
        "---",
        f"# {title}",
        "",
    ]


def render(entries: list[DocEntry]) -> dict[Path, str]:
    as_of = max(str(entry.meta["as_of"]) for entry in entries)
    pages = {}
    out = index_header("文档状态索引", as_of)
    out += [
        "按状态查找记录，引用前核对原文的日期、适用范围和[引用规则](#如何引用)。",
        "",
    ]
    for status in STATUSES:
        bucket = [e for e in entries if e.status == status]
        out.append(f"## {STATUS_LABEL[status]} `status: {status}`（{len(bucket)} 份）")
        out.append("")
        if status == "current":
            sections = (
                (CURRENT_PATH, "现行文档 · 数据、规划及其他主题", False),
                (RESEARCH_PATH, "现行文档 · 研究", True),
            )
        elif status == "snapshot":
            sections = ((SNAPSHOT_PATH, "一次性快照 · 回测、实验和清单", None),)
        else:
            out += render_table(bucket)
            continue
        for path, title, research in sections:
            group = [
                entry for entry in bucket
                if research is None or entry.rel.startswith("research/") == research
            ]
            out.append(f"- [{title}]({path.name})（{len(group)} 份）")
            page = index_header(title, as_of)
            page += [f"返回[文档状态索引]({INDEX_NAME})。本页共 {len(group)} 份。", ""]
            pages[path] = "\n".join(page + render_table(group))
        out.append("")
    out.append(f"合计 {len(entries)} 份带时间戳文档，不含自动生成的索引页。")
    out.append("")
    out += [
        "## 如何引用",
        "",
        "- `current` 的决策或口径仍然有效。正文中的运行数字仅反映当时情况。",
        "- `snapshot` 记录单次实验、回测或清单。引用时须注明日期及当时的偏差声明。",
        "- `partially_superseded` 只可引用仍然有效的部分。取代去向见 `superseded_by`。",
        "- `withdrawn` 已撤销，仅保留作审计。",
        "",
        "原文 YAML 中的 `doc_type` 取 " + " / ".join(f"`{item}`" for item in DOC_TYPES) + "。",
        "`as_of` 表示口径的最后核实日期，文件名前缀表示创建时间。",
        "`superseded_by` 的路径相对 `aiDoc/`，`../` 开头表示仓库根方向。",
        "`note` 说明有效范围。即使决策仍在执行，部分事实也可能已经更新。",
        "例如[研究库拆分决策](relations/20261024-1427-research-database-split.md)"
        "仍然有效，其备注说明研究库表数已由 6 增为 7。",
        "",
        "无时间戳的路线图、系统地图、模块索引和 Schema 规划等文档维护当前状态。",
        "历史记录与现状冲突时，以当前文档和代码为准，按[项目规则](../AGENTS.md)"
        "更新原文备注或补充新决策。",
        "",
        "索引根据原文的 YAML 生成。运行 `uv run --project backend python "
        "scripts/doc_status_index.py` 重建全部页面，加 `--check` 可只读核对。",
        "",
    ]
    pages[INDEX_PATH] = "\n".join(out)
    return pages


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify without writing")
    args = parser.parse_args(argv)
    entries, problems = collect()
    if not entries:
        problems.append(f"No timestamped documents found in {AIDOC}")
    if problems:
        print("Invalid document frontmatter:", file=sys.stderr)
        for item in problems:
            print("  -", item, file=sys.stderr)
        return 1
    for path, expected in render(entries).items():
        if args.check:
            if not path.is_file() or path.read_text(encoding="utf-8") != expected:
                print(f"Missing or outdated index page: {path}", file=sys.stderr)
                print("Run: python scripts/doc_status_index.py", file=sys.stderr)
                return 1
        else:
            path.write_text(expected, encoding="utf-8", newline="\n")
    counts = ", ".join(f"{s}={sum(1 for e in entries if e.status == s)}" for s in STATUSES)
    action = "checked" if args.check else "wrote"
    print(f"{action} doc status index: {len(entries)} documents, {counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
