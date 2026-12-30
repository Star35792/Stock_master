"""Recover two early release memberships without storing a second price or factor history."""

import argparse
import json
from contextlib import ExitStack

import duckdb

from app.database import legacy_layers as old, sealed_lake as seal, shared_lake
from app.repositories.warm_verification import checked_layer
from scripts.maintenance import lake_generation as gen
from scripts.maintenance.control_archive_checks import digest
from scripts.maintenance.publish_vault import _move
from scripts.maintenance.share_ducklake import DATA, _manifest, migration
from scripts.maintenance.verify_vault import catalog_inventory, compare
from scripts.maintenance.version_members import original

ROOT = DATA / old.ROOT
PREVIOUS = migration.SHARED_V3_INVENTORY
WARM = DATA / "warm/exported"
HOLD = DATA / ".retiring-v4b"
RECEIPT = DATA / "shared-v4b-transition.json"


def build(c):
    raw = original(DATA, old.RAW)
    market = original(DATA, old.MARKET)
    factors = original(DATA, old.FACTOR)
    c.execute(f"""
        CREATE TEMP TABLE headers AS
        SELECT batch_id, source_type, source_priority, imported_at, is_suspended,
               min(id) AS first_id, max(id) AS last_id
        FROM {raw} WHERE batch_id=25 OR batch_id IN {old.REPEATS} GROUP BY ALL;
        CREATE TEMP TABLE missing25 AS
        SELECT x.* FROM {raw} x ANTI JOIN {market} m ON x.id=m.selected_raw_id
        WHERE x.batch_id=25
    """)
    cols = c.execute("SELECT * FROM missing25 LIMIT 0").description
    fields = [col for col, *_ in cols if col not in ("id", "batch_id", "imported_at")]
    match = " AND ".join(f'x."{f}" IS NOT DISTINCT FROM y."{f}"' for f in fields)
    c.execute(f"""
        CREATE TEMP TABLE members17 AS
        SELECT x.*, y.id AS origin_25 FROM {raw} x LEFT JOIN missing25 y ON {match}
        WHERE x.batch_id=17;
        CREATE TEMP TABLE residual AS
        SELECT x.* FROM {raw} x ANTI JOIN {old.original_receipts(DATA)} r USING(id)
        WHERE x.batch_id<>25 AND x.batch_id NOT IN {old.REPEATS}
        UNION ALL
        SELECT y.* FROM missing25 y ANTI JOIN members17 m ON y.id=m.origin_25;
        CREATE TEMP TABLE selected AS
        SELECT x.id, x.batch_id, x.source_type, x.source_priority, x.imported_at, x.is_suspended,
               CASE WHEN x.batch_id=5619 THEN unhex(x.row_hash) END AS row_hash
        FROM residual x SEMI JOIN {market} m ON x.id=m.selected_raw_id
        WHERE x.batch_id IN (29,5619,5623);
        CREATE TEMP TABLE unmapped AS
        SELECT x.*, min(x.id) OVER (PARTITION BY {",".join(f'x."{f}"' for f in fields)}) AS origin
        FROM residual x ANTI JOIN selected USING(id);
        CREATE TEMP TABLE factors13 AS
        SELECT DISTINCT factor_name, factor_version, run_id, updated_at, created_at FROM {factors}
    """)
    for name in ("headers", "missing25", "members17", "residual", "selected",
                 "unmapped", "factors13"):
        n = c.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
        print(name, n, flush=True)
    if c.execute("SELECT 1 FROM residual WHERE lower(hex(unhex(row_hash)))<>row_hash").fetchone():
        raise ValueError("noncanonical source hash")
    c.execute("""
        BEGIN;
        CREATE TABLE vault.main.capture_headers AS SELECT * FROM headers ORDER BY batch_id;
        CREATE TABLE vault.main.capture_members AS
            SELECT x.id-h.first_id+t.first_id AS id, x.id-h.first_id AS ordinal, x.origin_25
            FROM members17 x, headers h, headers t
            WHERE h.batch_id=17 AND t.batch_id=27 ORDER BY id;
        CREATE TABLE vault.main.vendor_members AS SELECT * FROM selected ORDER BY id;
        CREATE TABLE vault.main.raw_residue AS
            SELECT * EXCLUDE(origin) REPLACE (unhex(row_hash) AS row_hash) FROM unmapped
            WHERE id=origin ORDER BY id;
        CREATE TABLE vault.main.residue_copies AS
            SELECT id, origin, batch_id, imported_at FROM unmapped WHERE id<>origin ORDER BY id;
        CREATE TABLE vault.main.factor_members AS SELECT * FROM factors13 ORDER BY factor_name;
        COMMIT
    """)


def describe(c, key):
    folder = WARM / key
    summary = folder.parents[1] / "export_summary.json"
    files = _manifest(folder)
    manifest = files.pop("manifest.json", None)
    if not files or not all(k.endswith(".parquet") for k in files):
        raise ValueError("unexpected files")
    layer = checked_layer(c, folder, json.loads(summary.read_bytes()))
    return dict(layer=layer, files=files, manifest=manifest, summary=digest(summary))


def check(c, info):
    for key, item in info["layers"].items():
        left = original(DATA, key)
        right = old.projection(DATA, info, key)
        item["projection"] = seal.fingerprint(right)
        shapes = [[(x[0], str(x[1])) for x in c.execute(
            f"SELECT * FROM {table} LIMIT 0"
        ).description] for table in (left, right)]
        if shapes[0] != shapes[1]:
            raise ValueError(shapes)
        if c.execute(f"""
            SELECT 1 FROM {left.replace("hive_partitioning=false", "hive_partitioning=true")}
            WHERE year(trade_date) IS DISTINCT FROM trade_year
               OR month(trade_date) IS DISTINCT FROM trade_month LIMIT 1
        """).fetchone():
            raise ValueError("misplaced partition")
        if key == old.RAW:
            # SQL NULL and JSON null must remain distinguishable, including whitespace.
            fields = "id, batch_id, encode(raw_payload::VARCHAR), encode(row_hash), " \
                     "epoch_us(imported_at)"
            scope = "raw_payload IS NOT NULL OR row_hash IS NOT NULL"
            if c.execute(f"""
                SELECT {fields} FROM {left} WHERE {scope}
                EXCEPT ALL SELECT {fields} FROM {right} WHERE {scope} LIMIT 1
            """).fetchone():
                raise ValueError("changed raw bytes")
        n = compare(c, key, left, right)
        if n != item["layer"]["physical_rows"]:
            raise ValueError("historical export count changed")
        print(key, n, item["projection"], flush=True)


def prepare(*, verify_existing=False):
    with gen.build_lock(ROOT, PREVIOUS):
        if not verify_existing:
            with gen.scratch(ROOT, writer=True) as c:
                build(c)
        with gen.scratch(ROOT) as c:
            info = dict(
                previous=PREVIOUS, parent=shared_lake.READY, duckdb=duckdb.__version__,
                **catalog_inventory(c, ROOT),
                sources={k: describe(c, k) for k in old.DEPENDENCIES.values()},
                layers={k: describe(c, k) for k in old.DEPENDENCIES},
            )
            check(c, info)
        return gen.seal(ROOT, info, "shared_v4b")


def _verify(info):
    gen.verify_catalog(ROOT, info)
    if info["previous"] != PREVIOUS or info["parent"] != shared_lake.READY:
        raise ValueError("unexpected legacy parent")
    for key, item in info["layers"].items():
        folder = WARM / key
        files = item["files"].copy()
        if item["manifest"]:
            files["manifest.json"] = item["manifest"]
        if (_manifest(folder) != files
                or digest(folder.parents[1] / "export_summary.json") != item["summary"]
                or seal.fingerprint(old.projection(DATA, info, key)) != item["projection"]):
            raise ValueError(f"changed warm layer {key}")


def _readback(info):
    gen.source(migration.SHARED_V4B_INVENTORY)
    with duckdb.connect() as c:
        for key, item in info["layers"].items():
            if checked_layer(c, WARM / key, {}) != item["layer"]:
                raise ValueError("changed legacy content")


def _switch(info):
    if any(p.exists() or p.is_symlink() for p in (HOLD, RECEIPT)):
        raise FileExistsError("unresolved or completed transition")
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
            flag = folder / old.MARKER
            with flag.open("xb") as out:
                undo.callback(flag.unlink)
                out.write(old.marker(key))
            retired[held] = item["files"]
        _readback(info)
        for held, expected in retired.items():
            if _manifest(held) != expected:
                raise ValueError("retiring partition drift")
        result = dict(
            previous_inventory=PREVIOUS, inventory=migration.SHARED_V4B_INVENTORY,
            ready=old.READY, snapshot=info["snapshot"],
            partitions=sum(map(len, retired.values())),
            bytes=sum(n for files in retired.values() for n, _ in files.values()),
        )
        with RECEIPT.open("x", encoding="utf8") as stream:
            undo.callback(RECEIPT.unlink)
            json.dump(result, stream, sort_keys=True, indent=2)
        undo.pop_all()
    for held, expected in retired.items():
        for name in expected:
            path = held / name
            if path.resolve() != path or not path.is_relative_to(held):
                raise ValueError("external partition")
            path.unlink()
        for sub in sorted(held.rglob("*"), reverse=True):
            if sub.is_dir():
                sub.rmdir()
        held.rmdir()
    HOLD.rmdir()
    return result


def publish(ready, wait_seconds):
    if ready != old.READY:
        raise ValueError("unapproved historical projection")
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
