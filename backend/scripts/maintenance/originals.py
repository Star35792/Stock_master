"""Consolidate the immutable PDF and JSON inventory without changing any document ID."""

import argparse
import json

import duckdb

from app.database import (
    json_bodies as jb,
    legacy_layers,
    originals as doc,
    sealed_lake as seal,
    shared_lake,
)
from scripts.maintenance import (
    control_generation as control,
    lake_generation as gen,
    original_control,
    original_files,
    verify_originals,
)
from scripts.maintenance.control_archive_checks import digest, literal
from scripts.maintenance.share_ducklake import DATA, DB, migration

ROOT = DATA / doc.ROOT
PREVIOUS = migration.SHARED_V4B_INVENTORY


def files_info():
    with gen.scratch(ROOT) as c:
        return dict(previous=PREVIOUS, parent=legacy_layers.READY, master=digest(DB),
                    evidence=shared_lake.READY, duckdb=duckdb.__version__,
                    **gen.catalog_inventory(c, ROOT))


def build_control(info):
    scans = seal.scans(ROOT, info)
    control.build(ROOT, lambda c: original_control.install(c, scans), {jb.BODY, jb.HISTORY})


def verify(info):
    db = control.candidate(ROOT)
    initial = [db.stat().st_size, digest(db)]
    with gen.scratch(ROOT) as c:
        c.execute("SET threads=1")
        info["originals"] = verify_originals.verify_files(c, seal.scans(ROOT, info))
    with gen.scratch(ROOT) as c:
        c.execute("SET threads=1")
        c.execute(f"ATTACH {literal(db)} AS dst (READ_ONLY)")
        verify_originals.verify_definitions(c, ROOT, seal.scans(ROOT, info))
        info["views"] = shared_lake.view_digest(c, "dst")
        info["proof"] = verify_originals.verify_control(c)
    info["candidate"] = [db.stat().st_size, digest(db)]
    if info["candidate"] != initial or digest(DB) != info["master"]:
        raise ValueError("control changed during verification")


def prepare(*, existing=False):
    with gen.build_lock(ROOT, PREVIOUS):
        if not existing:
            with gen.scratch(ROOT, writer=True) as c:
                original_files.build(c)
        info = files_info()
        if not existing or not control.candidate(ROOT).exists():
            build_control(info)
        verify(info)
        return gen.seal(ROOT, info, "shared_v4a")


def publish(ready, wait_seconds):
    if ready != doc.READY:
        raise ValueError("unapproved original inventory")
    with gen.publish_lock(ROOT, PREVIOUS, wait_seconds):
        info = seal.read(ROOT, ready)
        gen.verify_catalog(ROOT, info)
        n = info["proof"]["unchanged"]
        counts = {name: n[name + "_refs"] for name in jb.FIELDS}
        counts[jb.BODY] = info["proof"]["ids"]
        return control.switch(ROOT, info, ready, migration.SHARED_V4A_INVENTORY, counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--prepare", action="store_true")
    action.add_argument("--verify-existing", action="store_true")
    action.add_argument("--publish")
    parser.add_argument("--wait-seconds", type=int, default=0)
    args = parser.parse_args()
    print(json.dumps(publish(args.publish, args.wait_seconds) if args.publish else
                     prepare(existing=args.verify_existing), indent=2))
