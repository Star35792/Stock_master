"""Generate, verify, and query the aiDoc timestamped-document status index.

Status truth lives in each document's own YAML frontmatter; this script only
aggregates it into a compact summary index, linked detail pages, and an
on-demand query view. Run with ``--check`` to fail on any index drift or
invalid timestamped document; use ``--query`` / ``--status`` / ``--doc`` to
look up records without reading the generated detail tables.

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
SUPERSEDED_PATH = AIDOC / "20261228-1417-doc-status-superseded.md"
INDEX_PATHS = (INDEX_PATH, CURRENT_PATH, RESEARCH_PATH, SNAPSHOT_PATH, SUPERSEDED_PATH)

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
    pages: dict[Path, str] = {}
    current = [e for e in entries if e.status == "current"]
    snapshot = [e for e in entries if e.status == "snapshot"]
    superseded = [e for e in entries if e.status == "partially_superseded"]
    withdrawn = [e for e in entries if e.status == "withdrawn"]
    groups = (
        (CURRENT_PATH, "现行文档 · 数据、规划及其他主题",
         [e for e in current if not e.rel.startswith("research/")]),
        (RESEARCH_PATH, "现行文档 · 研究",
         [e for e in current if e.rel.startswith("research/")]),
        (SNAPSHOT_PATH, "一次性快照 · 回测、实验和清单", snapshot),
        (SUPERSEDED_PATH, "部分被取代与已撤销", [*superseded, *withdrawn]),
    )
    for path, title, group in groups:
        page = index_header(title, as_of)
        page += [f"返回[文档状态索引]({INDEX_NAME})。本页共 {len(group)} 份。", ""]
        if path == SUPERSEDED_PATH:
            head = f"## {STATUS_LABEL['partially_superseded']} `status: partially_superseded`"
            page += [f"{head}（{len(superseded)} 份）", ""]
            page += render_table(superseded)
            tail = f"## {STATUS_LABEL['withdrawn']} `status: withdrawn`"
            page += [f"{tail}（{len(withdrawn)} 份）", ""]
            page += render_table(withdrawn)
        else:
            page += render_table(group)
        pages[path] = "\n".join(page)

    out = index_header("文档状态索引", as_of)
    out += [
        f"合计 {len(entries)} 份带时间戳文档，不含自动生成的索引页。按状态查明细：",
        "",
    ]
    for path, title, group in groups:
        out.append(f"- [{title}]({path.name})（{len(group)} 份）")
    out += [
        "",
        "## 按需查询（不整表读入）",
        "",
        "```bash",
        "python scripts/doc_status_index.py --query <关键词>",
        "python scripts/doc_status_index.py --status <状态> [--query <关键词>]",
        "python scripts/doc_status_index.py --doc <文件名或路径后缀>",
        "```",
        "",
        "## 如何引用",
        "",
        "- `current` 的决策或口径仍然有效；`snapshot` 须注明日期及当时的偏差声明。",
        "- `partially_superseded` 只可引用仍有效的部分，取代去向见 `superseded_by`。",
        "- `withdrawn` 已撤销，仅保留作审计。原文 YAML 为状态真源，索引只做聚合。",
        "",
        "重建：`uv run --project backend python scripts/doc_status_index.py`；"
        "只读核对加 `--check`。完整规则见[文档维护](constraints/document-maintenance.md)。",
        "",
    ]
    pages[INDEX_PATH] = "\n".join(out)
    return pages


def query(entries: list[DocEntry], text: str | None, status: str | None,
          doc: str | None) -> int:
    if status is not None and status not in STATUSES:
        print(f"Unknown status: {status!r}; expected one of {STATUSES}", file=sys.stderr)
        return 2
    needle = text.lower() if text else None
    matches = []
    for entry in entries:
        if status and entry.status != status:
            continue
        if doc and not (entry.rel == doc or entry.rel.endswith(doc)
                        or entry.path.name == doc):
            continue
        haystack = " ".join((entry.rel, str(entry.meta.get("note", "")),
                             *(entry.meta.get("superseded_by") or []))).lower()
        if needle and needle not in haystack:
            continue
        matches.append(entry)
    if not matches:
        print("No matching timestamped documents.")
        return 0
    for entry in matches:
        sup = entry.meta.get("superseded_by") or []
        sup_text = "、".join(str(item) for item in sup) if sup else "—"
        note = str(entry.meta.get("note") or "—").strip()
        print(f"{entry.rel} | {entry.status} | {entry.meta['as_of']} | {sup_text} | {note}")
    print(f"matched {len(matches)} documents")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify without writing")
    parser.add_argument("--query", metavar="TEXT", help="filter by path, note, or superseded_by")
    parser.add_argument("--status", choices=STATUSES, help="filter by status")
    parser.add_argument("--doc", metavar="PATH", help="match a document path or filename suffix")
    args = parser.parse_args(argv)
    entries, problems = collect()
    if not entries:
        problems.append(f"No timestamped documents found in {AIDOC}")
    if problems:
        print("Invalid document frontmatter:", file=sys.stderr)
        for item in problems:
            print("  -", item, file=sys.stderr)
        return 1
    if args.query or args.status or args.doc:
        return query(entries, args.query, args.status, args.doc)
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
