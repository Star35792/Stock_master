"""Register historical Parquet in place. Keep disqualified evidence out of release inputs."""

import argparse
import json
from collections import defaultdict
from contextlib import ExitStack
from pathlib import Path

import duckdb

from app.database import (
    lake_binding as lake,
    market_history,
    parquet_registry as reg,
    raw_history,
    release_members,
)
from app.repositories.warm_verification import checked_layer
from scripts.maintenance import lake_generation as gen
from scripts.maintenance.control_archive_checks import digest
from scripts.maintenance.publish_vault import _move
from scripts.maintenance.share_ducklake import DATA, migration, src
from scripts.maintenance.vault_build import write_json

PREVIOUS = migration.SHARED_V5A_INVENTORY
ROOT = DATA / reg.ROOT
CANDIDATE = ROOT / "candidate.json"
HOLD = DATA / reg.HOLD
RECEIPT = DATA / reg.RECEIPT
RAW_FILES = 46
EXTERNAL_FILES = 1801
CONTAMINATED = "backups/industry_factor_contamination_20261111.parquet"
DUMPS = {
    "daily-k.parquet": "daily",
    "daily-k-10d.parquet": "daily",
    "a_share_daily_k_1d_none_10d_20261210.parquet": "daily",
    "adjustment-factors.parquet": "adjustments",
    "bounded-20261222/daily-k-10d.parquet": "daily",
    "bounded-20261222/adjustment-factors.parquet": "adjustments",
    "bounded-20261222/events-20261106-20261221.parquet": "events",
    "bounded-20261226/daily-k-10d.parquet": "daily",
    "bounded-20261226/adjustment-factors.parquet": "adjustments",
    "bounded-20261226/events-20261222-20261225.parquet": "events",
}


def _check(path, data):
    if (path.resolve() != path or not path.is_relative_to(data)
            or path.is_symlink() or path.is_junction()):
        raise ValueError(f"invalid relative dependency: {path}")


def _identity(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino


def anchor(data):
    """Atomic cache replacement must never replace a registered historical file."""
    root = data / reg.ROOT / "seeds"
    _check(root, data)
    root.mkdir(exist_ok=True)
    for name in reg.ROTATING:
        source, dest = data / "hithink_dumps" / name, root / name
        for path in (source, dest):
            _check(path, data)
        if not dest.exists():
            dest.hardlink_to(source)
        if not dest.samefile(source):
            raise ValueError("vendor cache changed before registration")


def _paths(c, data):
    warm = data / "warm/exported"
    files = defaultdict(list)
    for path in sorted(warm.rglob("*.parquet")):
        _check(path, data)
        files["/".join(path.relative_to(warm).parts[:3])].append(path)
    if files.keys() & release_members.DONORS.keys():
        raise ValueError("expected completed version transition")
    previous = market_history.receipt(data)
    owned, aliases, layers = {}, {}, {}
    for name, key in raw_history.SOURCES.items():
        for rel in previous["layers"][name]["files"]:
            path = warm / key / rel
            owned[_identity(path)] = path.relative_to(data).as_posix()
    if len(owned) != RAW_FILES:
        raise ValueError("unexpected raw history coverage")
    for key, paths in sorted(files.items()):
        folder = warm / key
        tag, schema, table = key.split("/")
        summary, manifest = folder.parents[1] / "export_summary.json", folder / "manifest.json"
        _check(summary, data)
        _check(manifest, data)
        meta = json.loads(summary.read_bytes())
        excluded = tag == reg.FAILED
        if (meta.get("all_ok") is not (not excluded)
                or not schema.isidentifier() or not table.isidentifier()):
            raise ValueError(f"unexpected release status: {key}")
        entries = {}
        for path in paths:
            rel = path.relative_to(data).as_posix()
            ident = _identity(path)
            owner = owned.setdefault(ident, rel)
            if owner != rel:
                if not path.samefile(data / owner) or Path(owner).parts[3:] != Path(rel).parts[3:]:
                    raise ValueError("unrelated hard-linked data")
                aliases[rel] = owner
            entries[path.relative_to(folder).as_posix()] = [path.stat().st_size, digest(path)]
        group = ("quarantine." if excluded else "blocks.") + schema + "_" + table
        if group == "blocks.factor_factor_value" and not any(
            col[0] == "id" for col in c.execute(f"SELECT * FROM {_scan(paths)} LIMIT 0").description
        ):
            group += "_without_id"
        layers[key] = dict(
            table=group, summary=digest(summary), files=entries,
            manifest=[manifest.stat().st_size, digest(manifest)] if manifest.exists() else None,
            layer=checked_layer(c, folder, meta),
        )
    return layers, aliases, owned


def describe(c, data):
    layers, aliases, owned = _paths(c, data)
    releases = {}
    for path in sorted((data / "warm/exported").glob("*/export_summary.json")):
        _check(path, data)
        tag = path.parent.name
        if json.loads(path.read_bytes()).get("all_ok") is not (tag != reg.FAILED):
            raise ValueError(f"unreviewed release status: {tag}")
        releases[tag] = digest(path)
    archives, names = {}, {}
    cache = data / "hithink_dumps"
    if {p.relative_to(cache).as_posix() for p in cache.rglob("*.parquet")} != DUMPS.keys():
        raise ValueError("unreviewed vendor downloads")
    for name, table in DUMPS.items():
        folder = data / reg.ROOT / "seeds" if name in reg.ROTATING else cache
        path = folder / name
        if not path.samefile(cache / name):
            raise ValueError("cache changed during registration")
        names[path.relative_to(data).as_posix()] = "vendor." + table
    names[CONTAMINATED] = "quarantine.industry_factor"
    for rel in names:
        path = data / rel
        _check(path, data)
        if _identity(path) in owned:
            raise ValueError("repeated evidence file")
        owned[_identity(path)] = rel
        archives[rel] = [path.stat().st_size, digest(path)]
    if len(owned) != RAW_FILES + EXTERNAL_FILES:
        raise ValueError("incomplete or unreviewed external inventory")
    return dict(layers=layers, aliases=aliases, archives=archives, names=names, releases=releases)


def groups(data, info):
    result = defaultdict(list)
    for key, item in info["layers"].items():
        if key in raw_history.SOURCES.values():
            continue
        for rel in item["files"]:
            path = data / "warm/exported" / key / rel
            if path.relative_to(data).as_posix() not in info["aliases"]:
                result[item["table"]].append(path)
    for rel, table in info["names"].items():
        result[table].append(data / rel)
    return {key: sorted(paths) for key, paths in sorted(result.items())}


def _scan(paths):
    return f"read_parquet({lake.sql_path([p.as_posix() for p in paths])},hive_partitioning=false)"


def register(c, by_table):
    c.execute("BEGIN")
    for schema in sorted({name.split(".")[0] for name in by_table}):
        c.execute(f"CREATE SCHEMA vault.{schema}")
    for name, paths in by_table.items():
        schema, table = name.split(".")
        c.execute(f"CREATE TABLE vault.{name} AS SELECT * FROM {_scan(paths)} LIMIT 0")
        c.execute("CALL ducklake_add_data_files('vault',?,?,schema=>?,hive_partitioning=>false)",
                  [table, [p.as_posix() for p in paths], schema])
    c.execute("COMMIT")


def _equivalent(c, name, paths):
    original, adopted = _scan(paths), "vault." + name

    def shape(t):
        return [(r[0], str(r[1])) for r in c.execute(f"SELECT * FROM {t} LIMIT 0").description]

    fields = shape(original)
    if fields != shape(adopted) or any(shape(_scan([p])) != fields for p in paths):
        raise ValueError(f"schema or column order drift: {name}")
    # Check physical membership and hashes separately. Here compare every projected
    # field and its multiplicity. Split large inputs into disjoint key ranges.
    count = c.execute(f"SELECT count(*) FROM {original}").fetchone()[0]
    if count != c.execute(f"SELECT count(*) FROM {adopted}").fetchone()[0]:
        raise ValueError(f"catalog count drift: {name}")
    scopes = ["true"]
    if count > 2_000_000:
        key = "trade_date" if "trade_date" in dict(fields) else "epoch_ms(date_ms)::DATE"
        lo, hi, valid = c.execute(f"""
            SELECT min({key}),max({key}),count({key}) FROM {original}
        """).fetchone()
        if valid != count:
            raise ValueError("missing partition key")
        scopes = [f"{key} BETWEEN DATE '{year}-01-01' AND DATE '{year}-12-31'"
                  for year in range(lo.year, hi.year + 1)]
    for scope in scopes:
        if c.execute(f"""SELECT * FROM {original} WHERE {scope} EXCEPT ALL
                         SELECT * FROM {adopted} WHERE {scope} LIMIT 1""").fetchone():
            raise ValueError(f"catalog values differ: {name} {scope}")
    return count


def inventory(c, root, by_table, *, reconcile):
    file = root / "catalog.ducklake"
    if (file.resolve() != file or (root / "catalog.ducklake.wal").exists()
            or any(p.is_file() for p in (root / "files").rglob("*"))):
        raise ValueError("catalog contains pending writes or copied data")
    c.execute(f"LOAD ducklake; ATTACH {lake.sql_path('ducklake:' + file.as_posix())} "
              "AS vault (READ_ONLY)")
    snapshot = c.execute("SELECT max(snapshot_id) FROM vault.snapshots()").fetchone()[0]
    names = {row[0] for row in c.execute("""
        SELECT table_schema||'.'||table_name FROM information_schema.tables
        WHERE table_catalog='vault'
    """).fetchall()}
    if names != by_table.keys() or snapshot != 1:
        raise ValueError("unexpected registration snapshot")
    totals = {}
    identities = set()
    for name, paths in by_table.items():
        schema, table = name.split(".")
        expected = {(p, p.stat().st_size) for p in paths}
        for path, size, _, key, deleted, *_ in c.execute(
            "SELECT * FROM ducklake_list_files('vault',?,schema=>?)", [table, schema]
        ).fetchall():
            path = Path(path)
            if (key or deleted or path.resolve() != path or (path, size) not in expected
                    or _identity(path) in identities):
                raise ValueError(f"unexpected registered file: {path}")
            expected.remove((path, size))
            identities.add(_identity(path))
        if expected:
            raise ValueError(f"missing registered files: {name}")
        if reconcile:
            totals[name] = _equivalent(c, name, paths)
            print(name, len(paths), totals[name], flush=True)
    return dict(catalog=digest(file), snapshot=snapshot), totals


def _input(c):
    c.execute("SET memory_limit='2350MB'")
    return describe(c, DATA)


def prepare(*, verify_existing=False):
    with gen.build_lock(ROOT, PREVIOUS):
        if CANDIDATE.exists() or CANDIDATE.is_symlink():
            raise FileExistsError("candidate already sealed")
        anchor(DATA)
        if not verify_existing:
            with gen.scratch(ROOT, writer=True) as c:
                register(c, groups(DATA, _input(c)))
        with gen.scratch(ROOT) as c:
            info = _input(c)
            stamp, totals = inventory(c, ROOT, groups(DATA, info), reconcile=True)
            if _input(c) != info:
                raise ValueError("changed sources during catalog adoption")
        current = gen.source(PREVIOUS)
        write_json(CANDIDATE, dict(
            previous=PREVIOUS, parent=release_members.READY, raw=market_history.READY,
            duckdb=duckdb.__version__, rows=totals, **stamp, **info,
        ))
        current["shared_v5files"] = digest(CANDIDATE)
        return dict(ready=current["shared_v5files"], inventory=src.checkpoint_hash(current))


def _verify(path, *, published=False):
    lake.verify(path, reg.READY)
    info = json.loads(path.read_bytes())
    if (info["previous"] != PREVIOUS or info["duckdb"] != duckdb.__version__
            or info["parent"] != release_members.READY or info["raw"] != market_history.READY):
        raise ValueError("wrong file index generation")
    with gen.scratch(ROOT) as c:
        if not published:
            state = _input(c)
            if state != {k: info[k] for k in state}:
                raise ValueError("input paths changed before registration")
        elif reg.active(DATA) != reg.READY:
            raise ValueError("file registry not active")
        tables = groups(DATA, info)
        stamp, _ = inventory(c, ROOT, tables, reconcile=False)
        if stamp != {k: info[k] for k in stamp}:
            raise ValueError("changed catalog")
    return dict(ready=reg.READY, files=sum(map(len, tables.values())), tables=len(tables),
                rows=sum(info["rows"].values()), snapshot=info["snapshot"])


def publish(ready, wait_seconds):
    if ready != reg.READY:
        raise ValueError("unapproved file registry")
    with gen.publish_lock(ROOT, PREVIOUS, wait_seconds):
        if any(p.exists() or p.is_symlink() for p in (HOLD, RECEIPT)):
            raise FileExistsError("unresolved or completed file registration")
        report = _verify(CANDIDATE)
        gen.idle()
        with ExitStack() as undo:
            HOLD.mkdir()
            undo.callback(HOLD.rmdir)
            _move(undo, CANDIDATE, ROOT / "READY.json")
            gen.source(migration.SHARED_V5FILES_INVENTORY)
            with RECEIPT.open("x", encoding="utf8") as stream:
                undo.callback(RECEIPT.unlink)
                json.dump(dict(previous=PREVIOUS, inventory=migration.SHARED_V5FILES_INVENTORY,
                               **report), stream, sort_keys=True)
            undo.pop_all()
        HOLD.rmdir()
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--prepare", action="store_true")
    action.add_argument("--verify-existing", action="store_true")
    action.add_argument("--publish")
    action.add_argument("--audit", action="store_true")
    parser.add_argument("--wait-seconds", type=int, default=0)
    args = parser.parse_args()
    if args.audit:
        result = _verify(ROOT / "READY.json", published=True)
    elif args.publish:
        result = publish(args.publish, args.wait_seconds)
    else:
        result = prepare(verify_existing=args.verify_existing)
    print(json.dumps(result, indent=2))
