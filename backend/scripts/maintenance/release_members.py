"""Retire four proven version copies. Run offline from backend/, after the v4c transition."""

import argparse
import json
from contextlib import ExitStack
from pathlib import Path

import duckdb

from app.database import market_history, release_members as rm, sealed_lake as seal, shared_lake
from app.repositories.warm_verification import checked_layer
from scripts.maintenance import lake_generation as gen
from scripts.maintenance.control_archive_checks import digest
from scripts.maintenance.publish_vault import _move
from scripts.maintenance.share_ducklake import DATA, migration
from scripts.maintenance.verify_vault import catalog_inventory, compare
from scripts.maintenance.version_members import original

PREVIOUS = migration.SHARED_V4C_INVENTORY
ROOT = DATA / rm.ROOT
WARM = DATA / "warm/exported"
HOLD = DATA / rm.HOLD
RECEIPT = DATA / rm.RECEIPT
ROWS = {rm.IC: 3_895_953, rm.RAW: 663_350, rm.FACTOR: 3_555_651, rm.ADJUSTMENT: 1_302_767}


def build(c):
    early, later = original(DATA, rm.IC), original(DATA, rm.DONORS[rm.IC])
    c.execute(f"""
        BEGIN;
        CREATE TABLE vault.main.ic_bounds AS
            SELECT symbol,factor_name,min(trade_date) first_day,max(trade_date) last_day
            FROM {early} GROUP BY ALL ORDER BY symbol,factor_name;
        CREATE TABLE vault.main.ic_attributes AS
            SELECT DISTINCT factor_version,run_id,updated_at,created_at FROM {early};
        CREATE TABLE vault.main.ic_exception AS
            SELECT a.symbol,a.factor_name,a.trade_date,a.value
            FROM {early} a JOIN {later} b USING(symbol,factor_name,trade_date)
            WHERE a.value IS DISTINCT FROM b.value;
        COMMIT
    """)


def files(folder: Path):
    if not folder.is_relative_to(DATA) or folder.resolve() != folder or not folder.is_dir():
        raise ValueError("missing or redirected source")
    result = {}
    for path in sorted(folder.rglob("*")):
        if path.resolve() != path or path.is_symlink() or path.is_junction():
            raise ValueError("redirected partition")
        if path.is_file():
            result[path.relative_to(folder).as_posix()] = [path.stat().st_size, digest(path)]
    return result


def describe(c, key):
    folder = WARM / key
    entries = files(folder)
    manifest = entries.pop("manifest.json", None)
    summary = folder.parents[1] / "export_summary.json"
    meta = json.loads(summary.read_bytes())
    if (not entries or any(not k.endswith(".parquet") for k in entries)
            or summary.resolve() != summary or meta.get("all_ok") is not True):
        raise ValueError(f"unexpected release: {key}")
    layer = checked_layer(c, folder, meta)
    return dict(layer=layer, files=entries, manifest=manifest, summary=digest(summary))


def check_links(key, folder, entries):
    """One October partition is already shared with the v4c donor. Count it only once."""
    shared = []
    for name in entries:
        path = folder / name
        links = path.stat().st_nlink
        if links != 1:
            if (key != rm.RAW or links != 2 or name == "manifest.json"
                    or not path.samefile(WARM / rm.DONORS[key] / name)):
                raise ValueError("unknown hard link")
            shared.append(name)
    return shared


def check(c, info):
    counts = {name: c.execute(f"SELECT count(*) FROM vault.main.{name}").fetchone()[0]
              for name in info["tables"]}
    if counts != {"ic_attributes": 1, "ic_bounds": 32_865, "ic_exception": 1}:
        raise ValueError(f"unexpected factor membership: {counts}")
    for key, item in info["layers"].items():
        left = original(DATA, key)
        right = rm.projection(DATA, info, key)
        item["projection"] = seal.fingerprint(right)
        item["linked"] = check_links(key, WARM / key, item["files"])
        if (c.execute(f"DESCRIBE SELECT * FROM {left}").fetchall()
                != c.execute(f"DESCRIBE SELECT * FROM {right}").fetchall()):
            raise ValueError("column order or type changed")
        hive = left.replace("hive_partitioning=false", "hive_partitioning=true")
        if c.execute(f"""SELECT 1 FROM {hive}
                 WHERE year(trade_date) IS DISTINCT FROM trade_year
                    OR month(trade_date) IS DISTINCT FROM trade_month LIMIT 1""").fetchone():
            raise ValueError("misplaced partition")
        if key == rm.RAW:
            fields = ("id,batch_id,encode(raw_payload::VARCHAR),"
                      "encode(row_hash),epoch_us(imported_at)")
            if c.execute(f"""SELECT {fields} FROM {left}
                       EXCEPT ALL SELECT {fields} FROM {right} LIMIT 1""").fetchone():
                raise ValueError("changed raw bytes")
        count = compare(c, key, left, right)
        if count != item["layer"]["physical_rows"] or count != ROWS[key]:
            raise ValueError(f"changed historical count: {key}")
        print(key, count, "equal", flush=True)


def prepare(*, verify_existing=False):
    with gen.build_lock(ROOT, PREVIOUS):
        if not verify_existing:
            with gen.scratch(ROOT, writer=True) as c:
                c.execute("SET memory_limit='2400MB'")
                build(c)
        with gen.scratch(ROOT) as c:
            c.execute("SET memory_limit='2400MB'")
            info = dict(
                previous=PREVIOUS, parent=market_history.READY, duckdb=duckdb.__version__,
                **catalog_inventory(c, ROOT),
                sources={k: describe(c, k) for k in rm.DONORS.values()},
                layers={k: describe(c, k) for k in rm.DONORS},
            )
            check(c, info)
        return gen.seal(ROOT, info, "shared_v5a")


def _verify(info):
    gen.verify_catalog(ROOT, info)
    if info["previous"] != PREVIOUS or info["layers"].keys() != rm.DONORS.keys():
        raise ValueError("unexpected release set")
    for key, item in info["layers"].items():
        folder = WARM / key
        expected = item["files"].copy()
        if item["manifest"]:
            expected["manifest.json"] = item["manifest"]
        if (files(folder) != expected or check_links(key, folder, expected) != item["linked"]
                or digest(folder.parents[1] / "export_summary.json") != item["summary"]
                or seal.fingerprint(rm.projection(DATA, info, key)) != item["projection"]):
            raise ValueError(f"changed release or projection: {key}")


def _readback(info):
    gen.source(migration.SHARED_V5A_INVENTORY)
    with duckdb.connect(config={"threads": 2, "memory_limit": "1800MB"}) as c:
        for key, item in info["layers"].items():
            if checked_layer(c, WARM / key, {}) != item["layer"]:
                raise ValueError(f"changed historical layer: {key}")
    archived = WARM / rm.RAW
    if (shared_lake.anonymous_sources([archived]) != [0]
            or shared_lake.anonymous_sources([
                archived, WARM / rm.DONORS[rm.RAW], WARM / shared_lake.vm.RAW,
            ]) != [2]):
        raise ValueError("changed anonymous raw membership")


def _held(held, key, item):
    if (not held.is_relative_to(HOLD) or held == HOLD or files(held) != item["files"]
            or check_links(key, held, item["files"]) != item["linked"]):
        raise ValueError("unexpected retiring membership")


def _switch(info):
    if any(path.exists() or path.is_symlink() for path in (HOLD, RECEIPT)):
        raise FileExistsError("unresolved or completed release transition")
    retired = {}
    with ExitStack() as undo:
        HOLD.mkdir()
        undo.callback(HOLD.rmdir)
        for i, (key, item) in enumerate(sorted(info["layers"].items())):
            folder, held = WARM / key, HOLD / f"layer-{i}"
            _move(undo, folder, held)
            folder.mkdir()
            undo.callback(folder.rmdir)
            if item["manifest"]:
                _move(undo, held / "manifest.json", folder / "manifest.json")
            flag = folder / rm.MARKER
            with flag.open("xb") as out:
                undo.callback(flag.unlink)
                out.write(rm.marker(key))
            retired[held] = (key, item)
        _readback(info)
        for held, (key, item) in retired.items():
            _held(held, key, item)
        result = dict(
            previous_inventory=PREVIOUS, inventory=migration.SHARED_V5A_INVENTORY,
            ready=rm.READY, snapshot=info["snapshot"],
            partitions=sum(len(item["files"]) for _, item in retired.values()),
            bytes=sum(n for _, item in retired.values()
                      for name, (n, _) in item["files"].items() if name not in item["linked"]),
        )
        with RECEIPT.open("x", encoding="utf8") as stream:
            undo.callback(RECEIPT.unlink)
            json.dump(result, stream, sort_keys=True, indent=2)
        undo.pop_all()
    # After publication an interruption leaves HOLD in place to block new writers.
    for held, (key, item) in retired.items():
        _held(held, key, item)
        for name, (size, sha) in item["files"].items():
            path = held / name
            if (not path.is_relative_to(held) or path.resolve() != path
                    or path.stat().st_size != size or digest(path) != sha):
                raise ValueError("changed retiring partition")
            path.unlink()
        for path in sorted(held.rglob("*"), reverse=True):
            if path.is_dir() and path.resolve() == path:
                path.rmdir()
        held.rmdir()
    HOLD.rmdir()
    return result


def publish(ready, wait_seconds):
    if ready != rm.READY:
        raise ValueError("unapproved release generation")
    with gen.publish_lock(ROOT, PREVIOUS, wait_seconds):
        info = seal.read(ROOT, ready)
        _verify(info)
        gen.idle()
        return _switch(info)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--prepare", action="store_true")
    action.add_argument("--verify-existing", action="store_true")
    action.add_argument("--publish")
    parser.add_argument("--wait-seconds", type=int, default=0)
    args = parser.parse_args()
    print(json.dumps(publish(args.publish, args.wait_seconds) if args.publish else
                     prepare(verify_existing=args.verify_existing), indent=2))
