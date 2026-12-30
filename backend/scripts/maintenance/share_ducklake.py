"""One-time offline conversion of the reviewed v1 layout to DuckLake 131.

Use --prepare, review the candidate SHA, then --publish SHA. No lake writes.
The only retired objects are the exact files in the original sealed manifests.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

import duckdb

from app.database import lake_binding as lake
from app.database.control_archive import FACTOR, STATUS
from app.database.json_bodies import HISTORY, create_layout
from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.maintenance import deduplicate_json as bodies
from scripts.maintenance.control_archive_checks import SharedArchive, archive_files, digest, literal
from scripts.maintenance.parquet_control_plane import _configure
from scripts.research import lake_inputs as src, migrate_research_lake as migration

DATA = Path("data").absolute()
DB = DATA / "stock_master.duckdb"
CANDIDATE = DB.with_suffix(".ducklake-candidate")
QDIR = DATA / "warm/curated/prices_qfq"
FDIR = DATA / "warm/exported" / lake.TAG / "factor/factor_value"
INVENTORY = "2048483d1f099ea3afc68b1cfddd64ec977cfe065069fe83c6206efe17da2f6d"


def preflight():
    with src.source() as conn:
        inventory = src.inventory(conn)
    if src.checkpoint_hash(inventory) != INVENTORY:
        raise ValueError("requires original unmodified control and warm releases")
    if not migration.matches_ready_source(inventory, migration.verify_ready()):
        raise ValueError("unverified DuckLake source")
    for name in lake.ROWS:
        lake.files(DATA, name)
    lake.verify(FDIR / "manifest.json", lake.MANIFEST)
    return inventory


def build(c, candidate):
    shared, tables, _ = bodies._layout(c, "src")
    if not shared or not archive_files(c, "src", DB):
        raise ValueError("expected v1 and control archive")
    c.execute(f"ATTACH {literal(candidate)} AS dst")
    c.execute("COPY FROM DATABASE src TO dst (SCHEMA)")
    c.execute("USE dst")
    create_layout(c.execute, restore=True)
    create_layout(c.execute)
    for name in sorted(tables - {"control_archive.files"}):
        c.execute(f"INSERT INTO dst.{name} BY NAME SELECT * FROM src.{name}")
    for name, query in lake.control_views(DATA).items():
        c.execute(f"CREATE OR REPLACE VIEW {name} AS {query}")
    for name in (FACTOR, STATUS):
        c.execute("INSERT INTO control_archive.files VALUES (?, ?, ?, ?, ?)", [
            name, (DATA / lake.GENERATION / "READY.json").as_posix(),
            lake.READY, lake.ROWS[name], DB.as_posix(),
        ])
    # The old catalog contains sealed negative IDs only. Copy their original
    # bytes once. Add only parameters absent from the existing dictionary.
    if c.execute("SELECT count(*) FROM src.metadata.json_body WHERE id>0").fetchone()[0]:
        raise ValueError("unexpected hot bodies")
    c.execute("""
        CREATE TEMP TABLE params AS
        SELECT DISTINCT ON (digest) sha256(parameters::VARCHAR) AS digest, parameters AS body
        FROM src.factor.factor_run_refs WHERE parameters IS NOT NULL
    """)
    c.execute("""
        INSERT INTO metadata.json_body(id,digest)
        SELECT id,digest FROM src.metadata.json_body
        WHERE id IN (SELECT raw_payload FROM src.raw.vendor_snapshot_refs)
    """)
    c.execute("SET threads=1")
    bodies._history(c, f"SELECT id,body FROM src.{HISTORY} SEMI JOIN metadata.json_body USING(id)")
    # Factor diagnostics and parameters have small cardinality. Keep their
    # originals together so a run lookup need not build a join over raw PDFs.
    c.execute(f"""
        INSERT INTO metadata.json_body(digest, body)
        SELECT b.digest, h.body FROM src.{HISTORY} h JOIN src.metadata.json_body b USING(id)
        ANTI JOIN metadata.json_body stored USING(digest)
        UNION ALL SELECT p.digest,p.body FROM params p
        ANTI JOIN src.metadata.json_body b USING(digest)
    """)
    c.execute("INSERT INTO raw.vendor_snapshot_refs SELECT * FROM src.raw.vendor_snapshot_refs")
    c.execute("""
        INSERT INTO factor.factor_run_refs
        SELECT r.* REPLACE (b.id AS parameters, m.id AS metadata)
        FROM src.factor.factor_run_refs r LEFT JOIN src.metadata.json_body old ON r.metadata=old.id
        LEFT JOIN metadata.json_body m ON m.digest=old.digest
        LEFT JOIN metadata.json_body b
        ON b.digest=sha256(r.parameters::VARCHAR)
    """)
    c.execute("CHECKPOINT dst")


def compare(c, name, left, right):
    def shape(source):
        return [(d[0], d[1]) for d in c.execute(f"SELECT * FROM {source} LIMIT 0").description]

    columns = shape(left)
    if dict(columns) != dict(shape(right)):
        raise ValueError(f"changed schema: {name}")
    fields = ",".join('"' + col + '"' for col, _ in columns)
    order = "trade_date,symbol" if name == lake.QFQ else "id"
    expected = lake.ROWS[name]
    for table in (left, right):
        if c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] != expected:
            raise ValueError(f"unexpected count: {table}")
    total = 0
    for _, where in migration.split(name):
        count, diff = c.execute(f"""
            SELECT count(*), count(*) FILTER (WHERE a IS DISTINCT FROM b)
            FROM (SELECT {fields} FROM {left} WHERE {where} ORDER BY {order}) a
            POSITIONAL JOIN
                 (SELECT {fields} FROM {right} WHERE {where} ORDER BY {order}) b
        """).fetchone()
        if diff:
            raise ValueError(f"mismatched rows: {name}, {where}, {diff}")
        total += count
    if total != expected:
        raise ValueError(f"incomplete comparison: {name}")
    return total


def verify(c, candidate):
    c.execute("SET threads=1")
    c.execute(f"ATTACH {literal(candidate)} AS dst (READ_ONLY)")
    bound = archive_files(c, "dst", DB)
    if not isinstance(bound, SharedArchive) or len(bound):
        raise ValueError("candidate must have only a sealed base")
    print("checking digests", flush=True)
    rows = bodies._verify(c, False, upgrade=True)
    print("checked physical tables, JSON and parameters", flush=True)
    if c.execute(f"SELECT count(*) FROM dst.{HISTORY} WHERE pdf IS NOT NULL").fetchone() != (2563,):
        raise ValueError("unexpected PDF conversion count")
    # Exercise real public views, including all metadata/parameter pairs and
    # one original raw payload per dataset (full reference digests above).
    for table, fields, where in (
        ("factor.factor_run", ["metadata", "parameters"], ""),
        ("raw.vendor_snapshot", ["raw_payload"],
         " WHERE id IN (SELECT max(id) FROM src.raw.vendor_snapshot_refs GROUP BY dataset)"),
    ):
        columns = ",".join(f"sha256({field}::VARCHAR)" for field in fields)
        def read(db, table=table, columns=columns, where=where):
            return c.execute(f"SELECT id,{columns} FROM {db}.{table}{where} ORDER BY id").fetchall()
        if read("src") != read("dst"):
            raise ValueError(f"public view mismatch: {table}")
    c.execute("SET threads=3")
    migration.attach(c, migration.ROOT, snapshot=131)
    for name in (STATUS, FACTOR, lake.QFQ):
        old = f"src.{name}"
        new = f"dst.{name}"
        frozen = f"lake.{name}"
        if name == lake.QFQ:
            old = lake.layer_scan(QDIR)
            new = lake.projection(DATA, name)
        if name == FACTOR:
            frozen = f"(SELECT * FROM lake.{FACTOR} WHERE {lake.MEMBERS})"
            warm = f"read_parquet({literal(FDIR)} || '/**/*.parquet', hive_partitioning=false)"
            compare(c, name, warm, new)
        rows[name] = compare(c, name, old, new)
        compare(c, name, new, frozen)
        print("verified", name, rows[name], flush=True)
    return rows


def _readers_active() -> bool:
    # Probe Windows sharing without changing data, opening a writer, or
    # disturbing a running replay. The actual renames remain fail-closed.
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.restype = wintypes.HANDLE
    open_file.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    for path in (DB, src.HISTORY, DATA / lake.GENERATION / "catalog.ducklake"):
        handle = open_file(str(path), 0x80000000, 0, None, 3, 0, None)  # read, open existing
        if handle == wintypes.HANDLE(-1).value:
            error = ctypes.get_last_error()
            if error == 32:  # ERROR_SHARING_VIOLATION
                return True
            raise ctypes.WinError(error)
        kernel.CloseHandle(handle)
    return False


def run(*, prepare=False, publish=None, wait_seconds=0):
    inventory = preflight()
    stamp = bodies._stamp(DB)
    if not (prepare or publish):
        return {"source": inventory["source"], "rows": lake.ROWS}
    if prepare and (CANDIDATE.exists() or CANDIDATE.is_symlink()):
        raise FileExistsError(CANDIDATE)
    if shutil.disk_usage(DATA).free < 32 << 30:
        raise OSError("insufficient workspace")
    with ExitStack() as stack:
        work = Path(stack.enter_context(
            tempfile.TemporaryDirectory(dir=DATA, prefix=".share-build-")
        ))
        if digest(DB) != migration.SHARED_CONTROL[1] or bodies._stamp(DB) != stamp:
            raise ValueError("control database changed")
        if prepare:
            candidate = work / "candidate.duckdb"
            with duckdb.connect() as c:
                _configure(c, DB, work)
                build(c, candidate)
            print("candidate built", candidate.stat().st_size, flush=True)
        else:
            candidate = CANDIDATE
            if (candidate.is_symlink() or candidate.stat().st_nlink != 1
                    or digest(candidate) != publish):
                raise ValueError("candidate identity mismatch")
        before = bodies._stamp(candidate)
        with duckdb.connect() as c:
            _configure(c, DB, work)
            rows = verify(c, candidate)
        result = dict(source=inventory["source"], candidate=digest(candidate),
                      new_bytes=before[1], verified=rows, snapshot=131)
        if bodies._stamp(DB) != stamp or bodies._stamp(candidate) != before:
            raise ValueError("database changed while verifying")
        if prepare:
            candidate.rename(CANDIDATE)
        else:
            print("candidate checked, waiting for idle readers", flush=True)
            deadline = time.monotonic() + wait_seconds
            while _readers_active():
                if time.monotonic() >= deadline:
                    raise TimeoutError("active readers, originals retained")
                time.sleep(2)
            print("no active readers, checking for drift before cutover", flush=True)
            # Never reserve the research writer for the long read-only scan.
            # Pin both writers for readback, switching and retirement.
            for lock in ("duckdb_write.lock", "research_write.lock"):
                stack.enter_context(duckdb_write_lock(DATA / lock, timeout_seconds=0))
            if bodies._stamp(DB) != stamp or bodies._stamp(candidate) != before:
                raise ValueError("database changed before cutover")
            publish_verified(result, inventory, publish)
        return result


def _locked_inventory():
    # The caller already owns both OS locks. Normal replay always uses guards().
    for db in (DB, src.HISTORY):
        bodies._stamp(db)
    with src._open_source() as c:
        return src._inventory(c)


def _manifest(folder):
    """No glob-based retirement. Require the closed, validated partition set."""
    if folder.resolve() != folder or not folder.is_relative_to(DATA):
        raise ValueError(f"redirected folder: {folder}")
    found = {}
    for path in folder.rglob("*"):
        if path.resolve() != path or path.is_symlink() or path.is_junction():
            raise ValueError(f"redirected partition: {path}")
        if path.is_dir():
            continue
        if path.stat().st_nlink != 1:
            raise ValueError(f"linked partition: {path}")
        found[path.relative_to(folder).as_posix()] = [path.stat().st_size, digest(path)]
    return found


def _original_files(inventory):
    prices = _manifest(QDIR)
    if (len(prices) != 2150 or src.checkpoint_hash(prices) != inventory["qfq"]["sha256"]
            or not all(name.endswith(".parquet") for name in prices)):
        raise ValueError("different active QFQ manifest")
    entries = json.loads((FDIR / "manifest.json").read_bytes())["files"]
    factors = {"/".join(Path(e["path"].replace(chr(92), "/")).parts[3:]):
               [e["size"], e["sha256"]] for e in entries}
    manifest = FDIR / "manifest.json"
    if len(factors) != 4 or _manifest(FDIR) != {
        **factors, "manifest.json": [manifest.stat().st_size, lake.MANIFEST],
    }:
        raise ValueError("different warm factor manifest")
    control = DATA / "control_parquet"
    if _manifest(control) != inventory["control_parquet"]:
        raise ValueError("unexpected control archives")
    return {QDIR: prices, FDIR: factors, control: inventory["control_parquet"]}


def publish_verified(result, inventory, publish):
    if result["candidate"] != publish or digest(CANDIDATE) != publish:
        raise ValueError("candidate changed")
    if _locked_inventory() != inventory:
        raise ValueError("source changed since preflight")
    assets = _original_files(inventory)
    ready = migration.verify_ready()
    receipt = DATA / "ducklake-131-transition.json"
    hold = DATA / ".retiring-131"
    if receipt.exists() or hold.exists() or hold.is_symlink():
        raise FileExistsError("incomplete transition or already published")
    if any(p.resolve() != p or p.stat().st_nlink != 1 for p in [DB, CANDIDATE]):
        raise ValueError("invalid DB link")
    with ExitStack() as undo:
        hold.mkdir()
        undo.callback(hold.rmdir)

        def move(old, new):
            if (not old.is_relative_to(DATA) or old.resolve() != old
                    or not new.is_relative_to(DATA) or new.exists() or new.is_symlink()):
                raise ValueError("unexpected source or occupied destination")
            old.rename(new)
            undo.callback(new.rename, old)

        # Same-volume renames retain the only originals until readback succeeds.
        # A live Windows DB handle prevents the first rename, before warm changes.
        move(DB, hold / DB.name)
        for folder in assets:
            retired = hold / folder.name
            move(folder, retired)
            folder.mkdir()
            undo.callback(folder.rmdir)
            if folder == FDIR:
                move(retired / "manifest.json", folder / "manifest.json")
            if folder in (QDIR, FDIR):
                marker = folder / lake.MARKER
                with marker.open("xb") as stream:
                    undo.callback(marker.unlink)
                    stream.write(lake.marker(lake.QFQ if folder == QDIR else FACTOR))
        move(CANDIDATE, DB)
        actual = _locked_inventory()
        if (src.checkpoint_hash(actual) != migration.BOUND_INVENTORY
                or not migration.matches_ready_source(actual, ready)
                or migration.verify_ready() != ready):
            raise ValueError("published reader inventory mismatch")
        with duckdb.connect() as c:
            c.execute(f"ATTACH {literal(DB)} AS ctrl (READ_ONLY)")
            lake.validate_control(c, "ctrl")
            if not isinstance(archive_files(c, "ctrl", DB), SharedArchive):
                raise ValueError("wrong archive owner")
        if digest(hold / DB.name) != migration.SHARED_CONTROL[1]:
            raise ValueError("original DB changed")
        for folder, expected in assets.items():
            if _manifest(hold / folder.name) != expected:
                raise ValueError("retiring files changed")
        result.update(previous_inventory=INVENTORY, inventory=src.checkpoint_hash(actual),
                      ready=lake.READY, logical_release=src.QFQ, factor_layer=lake.TAG,
                      retired_partitions=sum(map(len, assets.values())),
                      retired_bytes=sum(v[0] for group in assets.values() for v in group.values()))
        with receipt.open("x", encoding="utf8") as stream:
            undo.callback(receipt.unlink)
            json.dump(result, stream, sort_keys=True, indent=2)
        undo.pop_all()
    # Only exact files checked above. Never recurse-delete or touch a lake file.
    for folder, expected in assets.items():
        root = hold / folder.name
        for item in expected:
            path = root / item
            if path.resolve() != path or not path.is_relative_to(root):
                raise ValueError("external file")
            path.unlink()
        for sub in sorted(root.rglob("*"), reverse=True):
            if sub.is_dir():
                sub.rmdir()
        root.rmdir()
    (hold / DB.name).unlink()
    hold.rmdir()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--prepare", action="store_true")
    actions.add_argument("--publish", metavar="VERIFIED_SHA256")
    parser.add_argument("--wait-seconds", type=int, default=0,
                        help="Windows only, wait before locking to allow readers to finish")
    print(json.dumps(run(**vars(parser.parse_args())), indent=2))
