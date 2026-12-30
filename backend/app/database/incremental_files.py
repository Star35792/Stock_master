"""Receipts for published warm increments. The mutable file index is never a data source."""

import json
import re
from functools import lru_cache
from pathlib import Path

from app.database import lake_binding as lake

ROOT = Path("shared_lake/increments")
PENDING = "pending.json"
DRAFT = ".export_summary.json.tmp"
SUMMARY = "export_summary.json"
INDEX = "index.json"
CATALOG = "catalog.ducklake"


def tag_name(tag):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", tag) or tag.endswith("."):
        raise ValueError(f"invalid increment tag: {tag}")
    return tag


def index(data: Path):
    from app.database import parquet_registry

    root = data / ROOT
    path = root / INDEX
    pending = root / PENDING
    if root.resolve() != root.absolute() or path.is_symlink() or pending.is_symlink():
        raise ValueError("redirected increment index")
    wal = root / (CATALOG + ".wal")
    # A concurrent writer may have finished between observing its WAL and journal.
    if wal.exists() and not pending.exists() and wal.exists():
        raise ValueError("unresolved increment catalog WAL")
    if not path.is_file():
        if (root / CATALOG).exists() and not (root / PENDING).exists():
            raise ValueError("missing increment index")
        return {"parent": parquet_registry.READY, "releases": {}, "snapshots": []}
    doc = json.loads(path.read_bytes())
    if (doc["parent"] != parquet_registry.READY
            or len(set(doc["snapshots"])) != len(doc["snapshots"])
            or not set(doc["snapshots"]) <= doc["releases"].keys()):
        raise ValueError("invalid increment index")
    _validate_tags(tuple(doc["releases"]))
    return doc


@lru_cache(maxsize=4)
def _validate_tags(tags):
    for tag in tags:
        tag_name(tag)


def manifest_files(folder: Path, digest: str):
    """Use relative member names only after validating the entire physical set."""
    tag, schema, table = folder.parts[-3:]
    path = folder / "manifest.json"
    lake.verify(path, digest)
    doc = json.loads(path.read_bytes())
    if (doc["release_tag"], doc["schema"], doc["table"]) != (tag, schema, table):
        raise ValueError("wrong increment manifest identity")
    paths = {}
    for item in doc["files"]:
        parts = item["path"].replace("\\", "/").split("/")
        if (parts[:3] != [tag, schema, table] or len(parts) < 4
                or any(not p or p in {".", ".."} or ":" in p for p in parts)):
            raise ValueError("invalid increment path")
        file = folder.joinpath(*parts[3:])
        if file.suffix != ".parquet" or file in paths or not file.is_relative_to(folder):
            raise ValueError("unexpected increment partition")
        lake.verify(file, item["sha256"], item["size"])
        paths[file] = item["sha256"]
    if not paths or paths.keys() != set(folder.rglob("*.parquet")):
        raise ValueError("incomplete increment file list")
    return paths


def checked_summary(data: Path, tag: str):
    """A pending release has no summary. Readers can still use all prior releases."""
    from app.database import parquet_registry

    release = data / "warm/exported" / tag_name(tag)
    path = release / SUMMARY
    state = index(data)
    if tag not in state["releases"]:
        if not release.exists():
            return None
        raise ValueError(f"unpublished or unregistered release: {tag}")
    lake.verify(path, state["releases"][tag])
    doc = json.loads(path.read_bytes())
    if (doc["release_tag"] != tag or doc.get("all_ok") is not True
            or doc["lake_increment"]["parent"] != parquet_registry.READY):
        raise ValueError("invalid increment receipt")
    if state["snapshots"] and not (data / ROOT / PENDING).exists():
        # The publisher only mutates the catalog while pending. Projections use
        # immutable manifest paths and never depend on a moving latest snapshot.
        try:
            lake.verify(data / ROOT / CATALOG, state["catalog"])
        except (OSError, ValueError):
            # A concurrent append may have completed between reading the
            # index and inspecting the catalog. Never accept a changed release.
            current = index(data)
            if current["releases"].get(tag) != state["releases"][tag]:
                raise ValueError("changed increment receipt") from None
            if not (data / ROOT / PENDING).exists():
                lake.verify(data / ROOT / CATALOG, current["catalog"])
    return doc


def files(folder: Path, doc: dict):
    name = folder.parent.name + "." + folder.name
    info = doc["lake_increment"]
    digest = info["manifests"].get(name)
    if digest is None:
        if folder.exists() or folder.is_symlink():
            raise ValueError(f"unexpected increment table: {name}")
        return None
    members = sorted(manifest_files(folder, digest))
    root = folder.parents[2]
    for path in members:
        ref = info["aliases"].get(path.relative_to(root).as_posix())
        if ref:
            owner = root / ref
            if (not owner.is_relative_to(root) or owner.resolve() != owner
                    or not path.samefile(owner)):
                raise ValueError("detached increment alias")
    return [p.as_posix() for p in members]


def check_releases(data, state, *, publishing=None):
    from app.database import parquet_registry

    info = parquet_registry.receipt(data)
    if not info:
        if state["releases"]:
            raise ValueError("missing parent registry")
        return
    published = {f.parent.name for f in (data / "warm/exported").glob("*/export_summary.json")}
    expected = set(state["releases"])
    if publishing:
        expected.discard(publishing)
        published.discard(publishing)
    if published - info["releases"].keys() != expected:
        raise ValueError("untracked or missing incremental release")


def retained(data: Path):
    if (data / ROOT / PENDING).exists():
        raise ValueError("resolve pending warm registration before cleanup")
    state = index(data)
    check_releases(data, state)
    tags = state["releases"]
    for tag in tags:
        checked_summary(data, tag)
    return sorted(tags)
