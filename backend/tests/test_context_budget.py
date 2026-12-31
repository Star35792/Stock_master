"""Contract test: keep the always-loaded AI context within its byte budget.

The context budget is declared in ``AGENTS.md`` and detailed in
``aiDoc/constraints/document-maintenance.md``. This test makes the budget
mechanically enforceable so documentation growth cannot silently inflate every
session's prompt again.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
AIDOC = REPO_ROOT / "aiDoc"
ROOT_AGENTS = REPO_ROOT / "AGENTS.md"
AIDOC_INDEX = AIDOC / "README.md"
STATUS_INDEX = AIDOC / "20261115-1649-doc-status-index.md"
CONSTRAINTS = AIDOC / "constraints"
MODULE_AGENTS = (
    REPO_ROOT / "backend" / "AGENTS.md",
    REPO_ROOT / "frontend" / "AGENTS.md",
    REPO_ROOT / "scripts" / "AGENTS.md",
    REPO_ROOT / "libs" / "AGENTS.md",
)

# Must stay in sync with AGENTS.md and document-maintenance.md.
MAX_ROOT_AGENTS = 8_000
MAX_AIDOC_INDEX = 2_000
MAX_MODULE_AGENTS = 4_000
MAX_CONSTRAINT = 8_000
MAX_SUBDIR_README = 700
MAX_STATUS_INDEX = 4_000


def slug(text: str) -> str:
    text = re.sub(r"[`*_]", "", text).strip().lower()
    text = re.sub(r"[^\w\u4e00-\u9fff\- ]", "", text)
    return text.replace(" ", "-")


def test_always_loaded_context_budget() -> None:
    root_size = len(ROOT_AGENTS.read_bytes())
    index_size = len(AIDOC_INDEX.read_bytes())
    assert root_size <= MAX_ROOT_AGENTS, f"AGENTS.md={root_size} B > {MAX_ROOT_AGENTS}"
    assert index_size <= MAX_AIDOC_INDEX, f"aiDoc/README.md={index_size} B > {MAX_AIDOC_INDEX}"
    assert root_size + index_size <= MAX_ROOT_AGENTS + MAX_AIDOC_INDEX


def test_module_agents_and_subdir_readme_budgets() -> None:
    for path in MODULE_AGENTS:
        size = len(path.read_bytes())
        assert size <= MAX_MODULE_AGENTS, f"{path.name}={size} B > {MAX_MODULE_AGENTS}"
    for path in sorted(AIDOC.glob("*/README.md")):
        size = len(path.read_bytes())
        label = path.relative_to(REPO_ROOT)
        assert size <= MAX_SUBDIR_README, f"{label}={size} B > {MAX_SUBDIR_README}"


def test_constraints_layer_is_routed_and_bounded() -> None:
    parts = sorted(CONSTRAINTS.glob("*.md"))
    assert len(parts) >= 5, "expected split constraint documents"
    root_text = ROOT_AGENTS.read_text(encoding="utf-8")
    for path in parts:
        size = len(path.read_bytes())
        assert size <= MAX_CONSTRAINT, f"{path.name}={size} B > {MAX_CONSTRAINT}"
        assert path.name in root_text, f"{path.name} is not routed from AGENTS.md"
        head = path.read_text(encoding="utf-8")[:400]
        assert "../" in head, f"{path.name} missing root back-link"


def test_status_index_summary_stays_small() -> None:
    size = len(STATUS_INDEX.read_bytes())
    assert size <= MAX_STATUS_INDEX, f"status index={size} B > {MAX_STATUS_INDEX}"
    text = STATUS_INDEX.read_text(encoding="utf-8")
    assert "--query" in text and "--status" in text and "--doc" in text


def test_external_anchors_and_links_in_entry_layer() -> None:
    root_text = ROOT_AGENTS.read_text(encoding="utf-8")
    for anchor in ("量化策略优化验收", "文档维护"):
        assert f"## {anchor}" in root_text or f"### {anchor}" in root_text, anchor
    files = [ROOT_AGENTS, AIDOC_INDEX, *sorted(CONSTRAINTS.glob("*.md"))]
    for path in files:
        text = path.read_text(encoding="utf-8")
        for target in re.findall(r"\[[^\]]*\]\(([^)]+)\)", text):
            if target.startswith("http"):
                continue
            ref, _, frag = target.partition("#")
            resolved = (path.parent / ref).resolve()
            assert resolved.exists(), f"{path.name}: broken link {target}"
            if frag:
                anchors = {
                    slug(a)
                    for a in re.findall(
                        r"^#{1,6}\s+(.+?)\s*$",
                        resolved.read_text(encoding="utf-8", errors="ignore"),
                        re.M,
                    )
                }
                assert slug(frag) in anchors, f"{path.name}: broken anchor {target}"
