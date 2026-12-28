"""Keep all project Markdown within the limits in the root AGENTS.md."""

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MAX_LINES = 500
MAX_BYTES = 50_000


def markdown_files(root: Path) -> list[Path]:
    paths = subprocess.check_output(
        [
            "git",
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
            "--",
            ":(icase)*.md",
        ],
        cwd=root,
    )
    # The index may still contain files deleted locally during a split.
    files = (root / os.fsdecode(name) for name in paths.split(b"\0") if name)
    return [path for path in files if path.is_file()]


def violation(data: bytes) -> str | None:
    lines = len(data.splitlines())
    if lines > MAX_LINES or len(data) > MAX_BYTES:
        return f"lines={lines}, bytes={len(data)}"
    return None


def test_repository_markdown_limits() -> None:
    files = markdown_files(REPO_ROOT)
    assert REPO_ROOT / "AGENTS.md" in files
    errors = [
        f"{path.relative_to(REPO_ROOT)}: {problem}"
        for path in files
        if (problem := violation(path.read_bytes()))
    ]
    assert not errors, (
        f"Split Markdown exceeding {MAX_LINES} lines or {MAX_BYTES} bytes:\n" + "\n".join(errors)
    )


def test_markdown_limit_boundaries() -> None:
    assert violation(b"x" * 50_000) is None
    assert violation(b"\r\n" * 500) is None
    assert violation(b"\n" * 500 + b"x") == "lines=501, bytes=501"
    assert violation("股".encode() * 16_667) == "lines=1, bytes=50001"


def test_markdown_file_scope(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "--template="], cwd=tmp_path, check=True)
    tracked = tmp_path / "AGENT.MD"
    tracked.touch()
    subprocess.run(["git", "add", "-f", tracked.name], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("AGENT.MD\nignored/\n", encoding="utf-8")
    (tmp_path / "ignored").mkdir()
    (tmp_path / "ignored" / "notes.md").touch()
    (tmp_path / "readme.txt").touch()
    new = tmp_path / "docs" / "分篇 1.Md"
    new.parent.mkdir()
    new.touch()
    assert set(markdown_files(tmp_path)) == {tracked, new}
