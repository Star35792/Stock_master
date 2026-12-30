"""Reversible research-only DuckLake migration. Never writes to a source database."""

import argparse
import json
import shutil
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from time import monotonic

import duckdb

from app.utils.duckdb_write_lock import duckdb_write_lock
from scripts.research import lake_inputs as src

ROOT = src.ROOT
PIN = "081d6ef70ad392366ce07ef579e49ffdcf652986267d35dc26613d3ad09d1b6d"
# A reviewed physical rewrite is valid only for this already sealed generation.
# Never rewrite the inventory, the historic receipt, or the creation/continuation pin.
ORIGINAL_CONTROL = (
    7892119552, "6938b27fbd1952a6e18326c819336e10e9e4e10be18f6a5bd67ddabbdcd051c7",
)
SHARED_CONTROL = (
    4282658816, "334fb44fdcd6e1a945da7b6a5634112f3da3626ac903a87ed061c3808e59ee7f",
)
# Reviewed complete inventory after binary evidence and physical file sharing.
# Restrict the exception to the already sealed snapshot, never lake creation.
BOUND_INVENTORY = "a849a71b91e70a0d82cec810548db9e315b74208433a2ead0a82740942397da5"
SHARED_V5FILES_INVENTORY = "dd666f25cc795e6ecb8530073dd4a3e419c9b7b635b8fd6c2968b2d66e8a81ad"
SHARED_V5A_INVENTORY = "1aa7f5c6399cf8706c48e15dcf6310ade3594bda719cd32d3124ac6cac7023c8"
SHARED_V4C_INVENTORY = "561936e42a6b1f6eb056e2678e76ff06aa2a94155dc43fd64c2bd41401762fc3"
SHARED_V4A_INVENTORY = "72edb7346f2b67c90a6bef76986219afae912e89413545d828a223961df05eda"
SHARED_V4B_INVENTORY = "775b18028486ba044b3b25548d47e6c99696a0a594c4d0274eb60dfdaba7e04a"
SHARED_V3_INVENTORY = "db2ff8fb1406a99ac4e9191b7f6b3a57d9f1c06184062c1c9270a125b150312c"
LARGE = {
    "market.daily_bar",
    "market.adjustment_factor",
    "market.prices_qfq",
    "market.security_status_event",
    "factor.factor_value",
}


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def publish(file, value):
    """Exclusive target and atomic visibility. A killed run never creates a partial READY."""
    tmp = file.with_suffix(".partial")
    tmp.write_text(canonical(value), encoding="utf8")
    if file.exists():
        raise FileExistsError(file)
    tmp.rename(file)


def attach(c, root, *, snapshot=None):
    path = (root / "catalog.ducklake").resolve().as_posix().replace("'", "''")
    c.execute("LOAD ducklake")
    if snapshot is None:
        data = (root / "files").resolve().as_posix().replace("'", "''")
        opts = f"DATA_PATH '{data}', DATA_INLINING_ROW_LIMIT 0"
    else:
        if type(snapshot) is not int or snapshot < 1:
            raise ValueError("need exact snapshot")
        opts = f"READ_ONLY, SNAPSHOT_VERSION {snapshot}"
    c.execute(f"ATTACH 'ducklake:{path}' AS lake ({opts})")
    version = c.execute(
        "SELECT value FROM __ducklake_metadata_lake.ducklake_metadata WHERE key='version'"
    ).fetchone()
    if version != ("1.0",):
        raise ValueError(f"not the reviewed DuckLake version: {version}")


def fields(c, query):
    return {r[0]: r[1] for r in c.execute("DESCRIBE " + query).fetchall()}


def split(name):
    """Disjoint open-ended slices. Never partition a key on a non-key disclosure date."""
    if name not in LARGE:
        if name.startswith("fundamental.financial_statement"):
            yield "earlier", "fiscal_year < 2021 OR fiscal_year IS NULL"
            for year in range(2021, 2026):
                yield str(year), f"fiscal_year = {year}"
            yield "later", "fiscal_year >= 2026"
        else:
            yield "all", "true"
        return
    if name == "factor.factor_value":
        points = [date(2024, 1, 1), date(2025, 1, 1), date(2026, 1, 1)]
        points.extend(date(2026, 9, 29) + timedelta(days=4 * i) for i in range(22))
    else:
        points = [date(y, 1, 1) for y in range(2013, 2027)]
    yield "earlier", f"trade_date < DATE '{points[0]}' OR trade_date IS NULL"
    for left, right in zip(points[:-1], points[1:], strict=True):
        yield left.isoformat(), f"trade_date >= DATE '{left}' AND trade_date < DATE '{right}'"
    yield points[-1].isoformat(), f"trade_date >= DATE '{points[-1]}'"


@contextmanager
def transaction(c):
    c.execute("BEGIN")
    try:
        yield
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


def initialize(c, name):
    query = src.select_sql(name)
    schema, table = name.split(".")
    targets = [name]
    if name in src.WARM:
        targets.append("tail." + table)
    with transaction(c):
        c.execute(f"CREATE SCHEMA IF NOT EXISTS lake.{schema}")
        for item in targets:
            c.execute(
                f"CREATE TABLE IF NOT EXISTS lake.{item} AS "
                f"SELECT * FROM ({query}) AS origin LIMIT 0"
            )
            if item == "factor.factor_run" and "metadata" in fields(c, f"FROM lake.{item}"):
                # The first attempt created this empty staging table before discovering
                # multi-GB diagnostic payloads. Never touch populated or committed data.
                if (
                    c.execute("FROM lake.factor.factor_run LIMIT 1").fetchone()
                    or c.execute(
                        "FROM lake.audit.batches WHERE family='factor.factor_run'"
                    ).fetchone()
                ):
                    raise ValueError("cannot change committed run schema")
                c.execute("ALTER TABLE lake.factor.factor_run DROP COLUMN metadata")
                c.execute("ALTER TABLE lake.factor.factor_run DROP COLUMN error_message")
            if (
                name in LARGE
                and not c.execute(
                    "SELECT 1 FROM lake.audit.batches WHERE family=? LIMIT 1",
                    [name],
                ).fetchone()
            ):
                c.execute(f"ALTER TABLE lake.{item} SET PARTITIONED BY (year(trade_date))")
            if fields(c, query) != fields(c, f"FROM lake.{item}"):
                raise ValueError("column type drift " + item)


def stats(c, query, name):
    dt = src.DATES.get(name, "trade_date")
    names = list(fields(c, query))
    ids = [f'"{k}"' for k in names]
    nulls = ",".join(f"count(*)-count({k})" for k in ids)
    lohi = f"min({dt}),max({dt})" if dt else "NULL,NULL"
    key_null = " OR ".join(k + " IS NULL" for k in src.KEYS[name].split(","))
    values = c.execute(f"""
        SELECT count(*), {lohi},countif({key_null}),
            bit_xor(hash({",".join(ids)})),{nulls} FROM ({query}) AS t
    """).fetchone()
    if values[3]:
        raise ValueError(f"null logical key in {name}")
    return dict(
        rows=values[0],
        start=str(values[1]) if values[1] is not None else None,
        end=str(values[2]) if values[2] is not None else None,
        xor=values[4],
        nulls=dict(zip(names, values[5:], strict=True)),
    )


def identical(c, a, b):
    if list(fields(c, a).items()) != list(fields(c, b).items()):
        raise ValueError("column/precision/order mismatch")
    for left, right in ((a, b), (b, a)):
        if c.execute(f"SELECT 1 FROM (({left}) EXCEPT ALL ({right})) AS d LIMIT 1").fetchone():
            raise ValueError("full row multiset differs")


def project(c, name, where):
    query = src.select_sql(name)
    trust = src.TRUST.get(name, "true")
    key = src.KEYS[name]
    # Resolve the original release view before checking quality. A rejected key still
    # masks older and controller rows; never silently resurrect an untrusted price.
    c.execute(
        f"CREATE OR REPLACE TEMP TABLE resolved AS SELECT * FROM ({query}) "
        f"AS input_rows WHERE ({where})"
    )
    if c.execute(f"SELECT 1 FROM resolved GROUP BY {key} HAVING count(*)>1 LIMIT 1").fetchone():
        raise ValueError("duplicate pinned key " + name)
    blocks = {name: f"FROM resolved WHERE {trust}"}
    if name in src.WARM:
        cols = ",".join(f'"{k}"' for k in fields(c, "FROM resolved"))
        c.execute(
            f"CREATE OR REPLACE TEMP TABLE supplement AS "
            f"SELECT {cols} FROM (FROM ctrl.{name} WHERE ({where})) AS control_rows "
            f"ANTI JOIN resolved USING ({key})"
        )
        if c.execute(
            f"SELECT 1 FROM supplement GROUP BY {key} HAVING count(*)>1 LIMIT 1"
        ).fetchone():
            raise ValueError("duplicate tail key " + name)
        blocks["tail." + name.split(".")[1]] = f"FROM supplement WHERE {trust}"
    return blocks


def batch(c, name, label, where):
    start = monotonic()
    blocks = project(c, name, where)
    record = {}
    with transaction(c):
        for dest, origin in blocks.items():
            raw = origin.split(" WHERE ")[0]
            total = c.execute("SELECT count(*) " + raw).fetchone()[0]
            detail = stats(c, origin, name)
            detail["excluded"] = total - detail["rows"]
            if detail["rows"]:
                c.execute(f"INSERT INTO lake.{dest} {origin}")
            target = f"FROM lake.{dest} WHERE ({where})"
            identical(c, origin, target)
            record[dest] = detail
        c.execute(
            "INSERT INTO lake.audit.batches VALUES (?,?,?,?)",
            [name, label, canonical(record), src.checkpoint_hash(record)],
        )
    n = c.execute("FROM lake.current_snapshot()").fetchone()[0]
    print(
        name,
        label,
        n,
        {k: v["rows"] for k, v in record.items()},
        round(monotonic() - start, 2),
        flush=True,
    )
    return record


def journal(c):
    rows = c.execute("SELECT * FROM lake.audit.batches ORDER BY 1,2").fetchall()
    journal = {(name, part): json.loads(body) for name, part, body, _ in rows}
    if len(rows) != len(journal) or any(
        src.checkpoint_hash(journal[name, part]) != digest for name, part, _, digest in rows
    ):
        raise ValueError("duplicate or corrupted batch")
    return journal


def migrate(c, root, limit=None):
    attach(c, root)
    c.execute(
        "CREATE SCHEMA IF NOT EXISTS lake.audit; CREATE SCHEMA IF NOT EXISTS lake.tail;"
        " CREATE TABLE IF NOT EXISTS lake.audit.batches "
        "(family VARCHAR, part VARCHAR, evidence VARCHAR, digest VARCHAR)"
    )
    done = journal(c)
    count = 0
    for name in src.KEYS:
        parts = [(k, cond) for k, cond in split(name) if (name, k) not in done]
        if not parts:
            continue
        initialize(c, name)
        for label, where in parts:
            src.guards()
            batch(c, name, label, where)
            count += 1
            if limit is not None and count >= limit:
                return None
    return c.execute("FROM lake.current_snapshot()").fetchone()[0]


def inspect_batches(c, *, scan_rows):
    """Derive schema, partitions and totals from the transactional ledger on every open."""
    done = journal(c)
    if set(done) != {(name, k) for name in src.KEYS for k, _ in split(name)}:
        raise ValueError("incomplete/extra batch set")
    tables = {}
    for name in src.KEYS:
        for label, where in split(name):
            records = done[name, label]
            expected = {name}
            if name in src.WARM:
                expected.add("tail." + name.split(".")[1])
            if set(records) != expected:
                raise ValueError(f"unrecognized destination in {name} {label}")
            for dest, receipt in records.items():
                query = f"FROM lake.{dest} WHERE ({where})"
                if scan_rows:
                    check = stats(c, query, name)
                    if dict(check, excluded=receipt["excluded"]) != receipt:
                        raise ValueError(f"reopened content differs {dest} {label}")
                if dest not in tables:
                    tables[dest] = dict(types=fields(c, query), key=src.KEYS[name], parts={})
                tables[dest]["parts"][label] = receipt
        if scan_rows:
            print("reopened", name, flush=True)
    for data in tables.values():
        rows = list(data["parts"].values())
        data.update(
            rows=sum(r["rows"] for r in rows),
            excluded=sum(r["excluded"] for r in rows),
            start=min((r["start"] for r in rows if r["start"]), default=None),
            end=max((r["end"] for r in rows if r["end"]), default=None),
        )
    if tables["strategy.backtest_run"]["rows"] != 6:
        raise ValueError("control parameter count")
    return tables


def verify(c, root, snapshot):
    attach(c, root, snapshot=snapshot)
    return inspect_batches(c, scan_rows=True)


def check_generation(c, root, ready):
    """A valid old snapshot is still wrong for this explicitly sealed generation."""
    head = c.execute(
        "SELECT max(snapshot_id) FROM __ducklake_metadata_lake.ducklake_snapshot"
    ).fetchone()[0]
    data_path = c.execute(
        "SELECT value FROM __ducklake_metadata_lake.ducklake_metadata WHERE key='data_path'"
    ).fetchone()[0]
    if head != ready["snapshot"] or Path(data_path).resolve() != (root / "files").resolve():
        raise ValueError("wrong catalog snapshot or storage location")
    if inspect_batches(c, scan_rows=False) != ready["tables"]:
        raise ValueError("table receipts do not match the committed batches")


def matches_ready_source(data, receipt):
    if src.checkpoint_hash(data) == receipt["source"]:
        return True
    if receipt["source"] != PIN or receipt["snapshot"] != 131:
        return False
    if src.checkpoint_hash(data) in (
        BOUND_INVENTORY, SHARED_V3_INVENTORY, SHARED_V4B_INVENTORY,
        SHARED_V4A_INVENTORY, SHARED_V4C_INVENTORY, SHARED_V5A_INVENTORY, SHARED_V5FILES_INVENTORY,
    ):
        return True
    sources = data.get("source", {})
    if sources.get("stock_master.duckdb") != list(SHARED_CONTROL):
        return False
    original = {**sources, "stock_master.duckdb": list(ORIGINAL_CONTROL)}
    return src.checkpoint_hash({**data, "source": original}) == PIN


def run(limit=None):
    start = monotonic()
    src.guards()
    root = ROOT.resolve()
    root.mkdir(parents=True, exist_ok=True)
    with duckdb_write_lock(root / "migration.lock", timeout_seconds=1):
        with src.source() as c:
            data = src.inventory(c)
            if (root / "READY.json").exists():
                if not matches_ready_source(data, verify_ready(root)):
                    raise ValueError("unreviewed source fingerprint")
                print("already verified, no writes", flush=True)
                return
            if src.checkpoint_hash(data) != PIN:
                raise ValueError("unreviewed source fingerprint")
            descriptor = root / "source.json"
            if not descriptor.exists():
                if (root / "catalog.ducklake").exists():
                    raise ValueError("unidentified catalog")
                publish(descriptor, data)
            if json.loads(descriptor.read_bytes()) != data:
                raise ValueError("source differs, start a separate generation")
            ready = root / "READY.json"
            print("frozen", PIN, shutil.disk_usage(root).free, flush=True)
            snapshot = migrate(c, root, limit)
        if snapshot is None:
            print("paused after requested batches", flush=True)
            return
        with src.source() as c:
            tables = verify(c, root, snapshot)
            q = tables["market.prices_qfq"]
            if any(q[key] != data["qfq"][key] for key in ("rows", "start", "end")):
                raise ValueError("qfq count or range")
            if src.inventory(c) != data:
                raise ValueError("changed dependencies")
        receipt = dict(
            snapshot=snapshot,
            source=PIN,
            tables=tables,
            files=src.tree(root / "files"),
            catalog=src.sha(root / "catalog.ducklake"),
            research_only=True,
            seconds=round(monotonic() - start, 3),
        )
        publish(ready, receipt)
        verify_ready(root)
        print("ready", snapshot, src.sha(ready), shutil.disk_usage(root).free, flush=True)


def verify_ready(root=ROOT):
    ready = json.loads((root / "READY.json").read_bytes())
    if (
        ready["source"] != PIN
        or ready["research_only"] is not True
        or src.checkpoint_hash(json.loads((root / "source.json").read_bytes())) != PIN
        or src.sha(root / "catalog.ducklake") != ready["catalog"]
        or (root / "catalog.ducklake.wal").exists()
        or src.tree(root / "files") != ready["files"]
    ):
        raise ValueError("incomplete or mutated research snapshot")
    with duckdb.connect() as c:
        attach(c, root, snapshot=ready["snapshot"])
        check_generation(c, root, ready)
    return ready


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, help="pause after this many new committed batches")
    args = parser.parse_args()
    if args.limit is not None and args.limit <= 0:
        parser.error("positive number required")
    run(args.limit)
