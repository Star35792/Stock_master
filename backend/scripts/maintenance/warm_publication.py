"""Publish verified warm files, or finish a previously journaled publication.

From backend/ use --audit for a read-only reconciliation. --resume needs the exact
release tag from pending.json. The commit and the final summary are idempotent.
"""

import argparse
import json
import logging
import os
import shutil
from contextlib import contextmanager
from pathlib import Path

import duckdb

from app.database import (
    incremental_files as inc,
    lake_binding as lake,
    parquet_registry as reg,
    sealed_lake,
)
from app.repositories.warm_layer import _MAX_RELEASE_DEPTH, WARM_TABLES, WarmLayerStore
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.maintenance import incremental_catalog as catalog
from scripts.maintenance.control_archive_checks import digest

logger = logging.getLogger(__name__)


def _write(path, payload):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, sort_keys=True, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


def _parent(exported, parent, *, current=False, checkpoint=False):
    if not parent:
        return
    store = WarmLayerStore(exported.parent)
    chain = store.release_lineage(inc.tag_name(parent))
    if (not all(store._release_is_complete(t) for t in chain)
            or (not checkpoint and len(chain) >= _MAX_RELEASE_DEPTH)):
        raise ValueError("incomplete or too deep parent release")
    if current and store.latest_release_tag != parent:
        raise ValueError("warm head changed during publication")


@contextmanager
def draft(exported, tag, parent, *, current=False, checkpoint=False):
    """Serialize writers. Reclaim only our own unpublished, unreferenced output."""
    exported = exported.absolute()
    release = exported / inc.tag_name(tag)
    data = exported.parent.parent
    pending = data / inc.ROOT / inc.PENDING
    if exported.resolve() != exported:
        raise ValueError("redirected warm root")
    with duckdb_write_lock(data / "duckdb_write.lock"):
        if pending.exists() or pending.is_symlink():
            raise ValueError("resume pending warm publication first")
        if reg.receipt(data) and exported != data / "warm/exported":
            raise ValueError("unexpected warm export root")
        _parent(exported, parent, current=current, checkpoint=checkpoint)
        release.mkdir(exist_ok=False, parents=True)
        try:
            yield release
        finally:
            if not (release / inc.SUMMARY).exists() and not pending.exists():
                try:
                    shutil.rmtree(release)
                except OSError:
                    logger.exception("未发布目录清理失败，需人工检查 %s", release)


def _receipt(release, summary):
    manifests, aliases = {}, {}
    for item in summary["tables"]:
        schema, table = item["schema"], item["table"]
        name = schema + "." + table
        if (schema, table) not in WARM_TABLES or name in manifests:
            raise ValueError("unknown or repeated warm table")
        folder = release / schema / table
        path = folder / "manifest.json"
        manifests[name] = digest(path)
        members = inc.manifest_files(folder, manifests[name])
        doc = json.loads(path.read_bytes())
        if any(doc[k] != item[k] for k in ("row_count", "min_date", "max_date")):
            raise ValueError("inconsistent warm table summary")
        for entry in doc["files"]:
            file = release.parent / entry["path"]
            if file not in members:
                raise ValueError("untracked partition")
            if ref := entry.get("shared_with"):
                parts = ref.split("/")
                owner = release.parent / ref
                if (parts[1:3] != [schema, table] or owner.resolve() != owner
                        or not owner.is_relative_to(release.parent)
                        or owner.as_posix() not in (reg.registered(
                            release.parent.joinpath(*parts[:3])) or [])
                        or not owner.samefile(file)):
                    raise ValueError("unregistered partition donor")
                aliases[file.relative_to(release.parent).as_posix()] = ref
            elif file.stat().st_nlink != 1:
                raise ValueError("unrecognized partition hard link")
    return dict(parent=reg.READY, manifests=manifests, aliases=aliases)


def _validate_index(root, state):
    if state["snapshots"]:
        lake.verify(root / inc.CATALOG, state["catalog"])
    elif (root / inc.CATALOG).exists():
        raise ValueError("untracked increment catalog")
    if (root / (inc.CATALOG + ".wal")).exists():
        raise ValueError("unexpected increment WAL")


def _finish(data, tag, *, recovering=False):
    root = data / inc.ROOT
    pending = root / inc.PENDING
    if pending.resolve() != pending:
        raise ValueError("redirected increment journal")
    record = json.loads(pending.read_bytes())
    if record["tag"] != inc.tag_name(tag) or record["parent"] != reg.READY:
        raise ValueError("unexpected pending increment")
    release = data / "warm/exported" / tag
    final, staged = release / inc.SUMMARY, release / inc.DRAFT
    path = final if final.exists() else staged
    sha = record["sha256"]
    lake.verify(path, sha)
    summary = json.loads(path.read_bytes())
    if (summary["release_tag"] != tag or summary["all_ok"] is not True
            or _receipt(release, summary) != summary["lake_increment"]):
        raise ValueError("inconsistent pending publication")
    _parent(release.parent, summary.get("base_release_tag"), checkpoint="checkpoint" in summary)
    state = inc.index(data)
    inc.check_releases(data, state, publishing=tag)
    with duckdb.connect() as c:
        if recovering and (parent := summary.get("base_release_tag")):
            catalog.verify_inputs(c, data, parent)
            if "checkpoint" in summary:
                WarmLayerStore(data / "warm")._validate_checkpoint(tag, summary)
        groups = catalog.tables(c, release, summary)
    if tag not in state["releases"]:
        if final.exists() or record["before"] != sealed_lake.fingerprint(state):
            raise ValueError("unexpected state before registration")
        catalog.append(root, state, tag, sha, groups)
        state["releases"][tag] = sha
        catalog.atomic_receipt(root / inc.INDEX, state)
    elif state["releases"][tag] != sha:
        raise ValueError("unexpected registration receipt")
    _validate_index(root, state)
    if not final.exists():
        os.replace(staged, final)
    inc.checked_summary(data, tag)
    pending.unlink()
    return summary


def publish(release, summary):
    """Called under draft(). Never expose a new warm head before catalog readback."""
    tag = release.name
    if summary["release_tag"] != tag or summary["all_ok"] is not True:
        raise ValueError("unverified warm publication")
    data = release.parents[2]
    staged = release / inc.DRAFT
    if not reg.receipt(data):
        _write(staged, summary)
        os.replace(staged, release / inc.SUMMARY)
        return
    root = data / inc.ROOT
    state = inc.index(data)
    inc.check_releases(data, state)
    if tag in state["releases"] or tag in reg.receipt(data)["releases"]:
        raise ValueError("repeated release tag")
    _validate_index(root, state)
    summary["lake_increment"] = _receipt(release, summary)
    with duckdb.connect() as c:
        catalog.tables(c, release, summary)
    _write(staged, summary)
    root.mkdir(parents=True, exist_ok=True)
    record = dict(tag=tag, parent=reg.READY, sha256=digest(staged),
                  before=sealed_lake.fingerprint(state))
    with catalog.lease(root):
        catalog.atomic_receipt(root / inc.PENDING, record)
        _finish(data, tag)


def resume(data, tag):
    with duckdb_write_lock(data / "duckdb_write.lock"):
        if not reg.receipt(data):
            raise ValueError("missing parent registry")
        root = data / inc.ROOT
        with catalog.lease(root):
            if (root / inc.PENDING).exists():
                summary = _finish(data, tag, recovering=True)
            else:
                # The journal is cleared before staging cleanup. An explicit
                # retry must never append a second snapshot or accept a stray tag.
                state = inc.index(data)
                inc.check_releases(data, state)
                _validate_index(root, state)
                summary = inc.checked_summary(data, tag)
                if not summary:
                    raise ValueError("no pending or published increment")
                with duckdb.connect() as c:
                    catalog.tables(c, data / "warm/exported" / tag, summary)
                    catalog.verify_inputs(c, data, tag)
    if receipt := summary.get("valuation_pages"):
        from scripts.maintenance import valuation_staging

        with valuation_staging.lease(data / "warm"):
            valuation_staging.cleanup(data / "warm", tag, receipt)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--audit", action="store_true")
    action.add_argument("--resume", metavar="TAG")
    args = parser.parse_args()
    data = Path("data").resolve(strict=True)
    report = resume(data, args.resume) if args.resume else catalog.audit(data)
    print(json.dumps(report, ensure_ascii=False, indent=2))
