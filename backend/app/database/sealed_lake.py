"""Read an immutable, path-pinned DuckLake generation without a session ATTACH."""

import hashlib
import json
from functools import lru_cache
from pathlib import Path

import duckdb

from app.database import lake_binding as lake


def fingerprint(payload):
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


@lru_cache(maxsize=12)
def _document(path: Path, expected: str):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("changed generation receipt")
    return json.loads(raw)


def read(root: Path, expected: str):
    path = root / "READY.json"
    lake.verify(path, expected)
    info = _document(path, expected)
    if info["duckdb"] != duckdb.__version__ or (root / "catalog.ducklake.wal").exists():
        raise ValueError(f"unverified DuckDB version or catalog WAL: {root}")
    lake.verify(root / "catalog.ducklake", info["catalog"])
    return info


def parquet(folder: Path, files: dict) -> str:
    paths = []
    folder = folder.absolute()
    for rel, (size, sha) in sorted(files.items()):
        path = folder / rel
        if not path.is_relative_to(folder) or path.suffix != ".parquet":
            raise ValueError("external lake member")
        lake.verify(path, sha, size)
        paths.append(path.as_posix())
    if not paths:
        raise ValueError("empty lake binding")
    return f"read_parquet({lake.sql_path(paths)}, hive_partitioning=false)"


def scans(root, info):
    return {name: parquet(root / "files", files) for name, files in info["tables"].items()}


def verify_layer(folder, item, *, archived):
    """The logical manifest is immutable. Never open an arbitrary path supplied by it."""
    if folder.resolve() != folder:
        raise ValueError("redirected warm layer")
    lake.verify(folder.parents[1] / "export_summary.json", item["summary"])
    manifest = folder / "manifest.json"
    if item["manifest"]:
        size, sha = item["manifest"]
        lake.verify(manifest, sha, size)
    elif manifest.exists():
        raise ValueError("unexpected manifest")
    actual = {p.relative_to(folder).as_posix() for p in folder.rglob("*.parquet")}
    expected = set() if archived else set(item["files"])
    if actual != expected:
        raise ValueError(f"unexpected warm layer membership: {folder}")
