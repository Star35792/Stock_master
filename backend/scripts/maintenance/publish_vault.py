"""Switch to the independently checked DuckLake generation during an idle window."""

import argparse
import json
import time
from contextlib import ExitStack

import duckdb

from app.database import shared_lake as shared, version_members as vm
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.maintenance.control_archive_checks import SharedArchive, archive_files, digest, literal
from scripts.maintenance.partition_reuse import identical
from scripts.maintenance.share_ducklake import _locked_inventory, _manifest, _readers_active, bodies
from scripts.maintenance.vault_build import (
    DATA,
    DB,
    MASTER,
    PREVIOUS,
    ROOT,
    baseline,
    migration,
    sealed,
    src,
)
from scripts.maintenance.vault_control import CANDIDATE
from scripts.maintenance.verify_vault import tables

WARM = DATA / "warm/exported"
HOLD = DATA / ".retiring-v3"
RECEIPT = DATA / "shared-v3-transition.json"


def verify_inputs(info):
    for path in (DB, CANDIDATE, ROOT / "READY.json"):
        if path.resolve() != path or path.stat().st_nlink != 1:
            raise ValueError("unexpected redirected file")
    bodies._stamp(CANDIDATE)
    if (CANDIDATE.stat().st_size != info["candidate"][0]
            or digest(CANDIDATE) != info["candidate"][1]
            or src.checkpoint_hash(_locked_inventory()) != PREVIOUS):
        raise ValueError("control or source changed")
    sealed.verify(DATA / "hithink_dumps/daily-k.parquet", info["dump"])
    with duckdb.connect() as c:
        current = tables(c)
        if current != {k: info[k] for k in current}:
            raise ValueError("catalog changed")
        c.execute(f"ATTACH {literal(CANDIDATE)} AS dst (READ_ONLY)")
        if not isinstance(archive_files(c, "dst", DB), SharedArchive):
            raise ValueError("incomplete candidate")
    for key, item in info["layers"].items():
        folder = WARM / key
        files = item["files"].copy()
        if item["manifest"]:
            files["manifest.json"] = item["manifest"]
        if (_manifest(folder) != files
                or digest(folder.parents[1] / "export_summary.json") != item["summary"]):
            raise ValueError(f"changed warm layer {key}")


def _move(undo, old, new):
    if (not old.is_relative_to(DATA) or old.resolve() != old
            or not new.is_relative_to(DATA) or new.resolve() != new
            or new.exists() or new.is_symlink()):
        raise ValueError("unexpected source or occupied destination")
    old.rename(new)
    undo.callback(new.rename, old)


def _readback(info, pairs):
    actual = _locked_inventory()
    if (src.checkpoint_hash(actual) != migration.SHARED_V3_INVENTORY
            or not migration.matches_ready_source(actual, migration.verify_ready())
            or shared.verify_active(DATA) != info or digest(HOLD / DB.name) != MASTER):
        raise ValueError("unexpected published inventory")
    with duckdb.connect() as c:
        c.execute(f"ATTACH {literal(DB)} AS ctrl (READ_ONLY)")
        sealed.validate_control(c, "ctrl")
        if not isinstance(archive_files(c, "ctrl", DB), SharedArchive):
            raise ValueError("wrong archive ownership")
        for name in ("raw.vendor_snapshot", "factor.factor_run"):
            n = c.execute(f"SELECT count(*) FROM ctrl.{name}").fetchone()[0]
            if n != info["proof"]["unchanged"][name + "_refs"]:
                raise ValueError("changed visible count")
    for i, (source, target, _, sha) in enumerate(pairs):
        if (not target.samefile(source) or digest(target) != sha
                or digest(HOLD / f"partition-{i}") != sha):
            raise ValueError("changed shared partition")


def _switch(info, pairs):
    if any(p.exists() or p.is_symlink() for p in (HOLD, RECEIPT)):
        raise FileExistsError("unresolved or completed transition")
    retired = {}
    with ExitStack() as undo:
        HOLD.mkdir()
        undo.callback(HOLD.rmdir)
        _move(undo, DB, HOLD / DB.name)
        for i, (key, item) in enumerate(sorted(info["layers"].items())):
            folder = WARM / key
            old = HOLD / f"layer-{i}"
            _move(undo, folder, old)
            folder.mkdir()
            undo.callback(folder.rmdir)
            if item["manifest"]:
                _move(undo, old / "manifest.json", folder / "manifest.json")
            marker = folder / shared.MARKER
            with marker.open("xb") as out:
                undo.callback(marker.unlink)
                out.write(shared.marker(key))
            retired[old] = item["files"]
        for i, (source, target, _, _) in enumerate(pairs):
            _move(undo, target, HOLD / f"partition-{i}")
            target.hardlink_to(source)
            undo.callback(target.unlink)
        _move(undo, CANDIDATE, DB)
        _readback(info, pairs)
        for old, expected in retired.items():
            if _manifest(old) != expected:
                raise ValueError("retiring partition drift")
        result = dict(
            previous_inventory=PREVIOUS, inventory=migration.SHARED_V3_INVENTORY,
            ready=shared.READY, contract=shared.CONTRACT, source=MASTER,
            candidate=info["candidate"], snapshot=info["snapshot"],
            partitions=sum(map(len, retired.values())),
            bytes=sum(n for files in retired.values() for n, _ in files.values()),
            linked_bytes=sum(p[2] for p in pairs),
            links=[[p.relative_to(WARM).as_posix(), q.relative_to(WARM).as_posix(), n, sha]
                   for p, q, n, sha in pairs],
        )
        with RECEIPT.open("x", encoding="utf8") as stream:
            undo.callback(RECEIPT.unlink)
            json.dump(result, stream, sort_keys=True, indent=2)
        undo.pop_all()
    # Every path in the same-volume holding area was matched above. Never glob-delete.
    for old, expected in retired.items():
        for name in expected:
            path = old / name
            if path.resolve() != path or not path.is_relative_to(old):
                raise ValueError("external partition")
            path.unlink()
        for sub in sorted(old.rglob("*"), reverse=True):
            if sub.is_dir():
                sub.rmdir()
        old.rmdir()
    for i in range(len(pairs)):
        (HOLD / f"partition-{i}").unlink()
    (HOLD / DB.name).unlink()
    HOLD.rmdir()
    return {k: v for k, v in result.items() if k != "links"}


def run(ready, wait_seconds=0):
    if ready != shared.READY:
        raise ValueError("unapproved lake digest")
    with ExitStack() as stack:
        stack.enter_context(duckdb_write_lock(ROOT / "build.lock", timeout_seconds=0))
        baseline()
        info = shared.receipt(DATA)
        deadline = time.monotonic() + wait_seconds
        print("waiting for idle readers", flush=True)
        while _readers_active():
            if time.monotonic() >= deadline:
                raise TimeoutError("active readers")
            time.sleep(2)
        for name in ("duckdb_write.lock", "research_write.lock"):
            stack.enter_context(duckdb_write_lock(DATA / name, timeout_seconds=0))
        verify_inputs(info)
        pairs = list(identical(WARM, vm.LAYERS))
        if _readers_active():
            raise RuntimeError("new active reader")
        return _switch(info, pairs)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", dest="ready", required=True)
    parser.add_argument("--wait-seconds", type=int, default=0)
    print(json.dumps(run(**vars(parser.parse_args())), indent=2))
