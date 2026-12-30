"""Prove and publish memberships over existing sealed lake files. No new data export."""

import argparse
import json

import duckdb

from app.database import (
    lake_binding as lake,
    market_history as history,
    originals,
    sealed_lake as seal,
    shared_lake,
)
from scripts.maintenance import (
    control_generation as control,
    history_control,
    lake_generation as gen,
    raw_history_files,
)
from scripts.maintenance.control_archive_checks import digest, literal
from scripts.maintenance.share_ducklake import DATA, DB, migration

ROOT = DATA / history.ROOT
PREVIOUS = migration.SHARED_V4A_INVENTORY


def prepare(*, existing=False):
    with gen.build_lock(ROOT, PREVIOUS):
        if not existing:
            with gen.scratch(ROOT, writer=True) as c:
                raw_history_files.register(c, DATA)
        with gen.scratch(ROOT) as c:
            inventory = raw_history_files.inventory(c, DATA, ROOT)
        queries = history.queries(DATA, inventory)
        info = dict(previous=PREVIOUS, parent=originals.READY, master=digest(DB),
                    evidence=shared_lake.READY, research=lake.READY, duckdb=duckdb.__version__,
                    projection=seal.fingerprint(queries), **inventory)

        def install(conn):
            history_control.install(conn, queries)

        if not existing or not control.candidate(ROOT).exists():
            def populate(conn):
                install(conn)
                history_control.copy_residual(conn)

            control.build(ROOT, populate, set(history.KEYS))
        db = control.candidate(ROOT)
        original = [db.stat().st_size, digest(db)]
        with gen.scratch(ROOT) as c:
            c.execute("SET threads=1")
            c.execute(f"ATTACH {literal(db)} AS dst (READ_ONLY)")
            control.verify_schema(c, ROOT, install)
            info["views"] = seal.fingerprint(history.definitions(c, "dst"))
            info["proof"] = history_control.verify(c)
        info["candidate"] = [db.stat().st_size, digest(db)]
        if original != info["candidate"] or digest(DB) != info["master"]:
            raise ValueError("control changed during verification")
        return gen.seal(ROOT, info, "shared_v4c")


def publish(ready, wait_seconds):
    if ready != history.READY:
        raise ValueError("unapproved control history")
    with gen.publish_lock(ROOT, PREVIOUS, wait_seconds):
        info = history.receipt(DATA)
        return control.switch(ROOT, info, ready, migration.SHARED_V4C_INVENTORY,
                              info["proof"]["rows"])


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
