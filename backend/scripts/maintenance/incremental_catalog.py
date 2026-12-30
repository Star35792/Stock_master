"""Append external file references in one DuckLake transaction per nonempty increment."""

import json
import os
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

import duckdb

from app.database import (
    incremental_files as inc,
    incremental_members as members,
    lake_binding as lake,
    parquet_registry,
    sealed_lake,
)
from app.repositories.warm_layer import WARM_TABLES, WarmLayerStore
from app.repositories.warm_verification import verified_layers
from scripts.maintenance.control_archive_checks import digest

_CHECK_ROWS = 300_000


def atomic_receipt(path, payload, *, staging=None):
    with NamedTemporaryFile(
        dir=staging or path.parent, prefix=path.stem + "-", suffix=".tmp", delete_on_close=False,
    ) as stream:
        stream.write(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode())
        stream.flush()
        os.fsync(stream.fileno())
        stream.close()
        os.replace(stream.name, path)


def _scan(paths):
    names = [p.as_posix() for p in paths]
    return f"read_parquet({lake.sql_path(names)}, hive_partitioning=false)"


def _shape(c, relation):
    return [(r[0], str(r[1])) for r in c.execute(f"SELECT * FROM {relation} LIMIT 0").description]


def _ranges(c, scan, shape, count):
    """Bound EXCEPT ALL on long histories. Cover every date in the checked input."""
    dates = ("trade_date", "report_date", "ex_date")
    key = next((k for k in dates if (k, "DATE") in shape), None)
    if count <= _CHECK_ROWS or not key:
        yield "true"
        return
    first = last = None
    size = 0
    for day, rows in c.execute(
        f"SELECT {key},count(*) FROM {scan} GROUP BY 1 ORDER BY 1"
    ).fetchall():
        if day is None:
            yield f"{key} IS NULL"
            continue
        if size and size + rows > _CHECK_ROWS:
            yield f"{key} BETWEEN DATE '{first}' AND DATE '{last}'"
            size = 0
        if not size:
            first = day
        last = day
        size += rows
    if size:
        yield f"{key} BETWEEN DATE '{first}' AND DATE '{last}'"


def same_rows(c, scan, expected, count):
    """Equal counts plus multiset containment prove both directions, including duplicates."""
    shape = _shape(c, scan)
    if (shape != _shape(c, expected)
            or c.execute(f"SELECT count(*) FROM {expected}").fetchone()[0] != count):
        return False
    for scope in _ranges(c, scan, shape, count):
        if c.execute(f"""
            SELECT * FROM {scan} WHERE {scope}
            EXCEPT ALL SELECT * FROM {expected} WHERE {scope} LIMIT 1
        """).fetchone():
            return False
    return True


def _references(c, data, name, paths, manifest):
    """Revalidate the fixed owner paths on audit and after a pending restart."""
    if not (ref := manifest.get("frozen_members")):
        return
    scan = _scan(paths)
    column = members.DONOR if name == members.VALUATION else members.COLUMN
    linked = c.execute(f"SELECT count({column}) FROM {scan}").fetchone()[0]
    logical = members.restore(data, name, scan, ref)
    total = c.execute(f"SELECT count(*) FROM {logical}").fetchone()[0]
    if linked != ref["rows"] or total != manifest["row_count"]:
        raise ValueError("inconsistent increment references")


def tables(c, folder, summary):
    """Group only new physical owners. Never cast a later schema to an older one."""
    receipt = summary["lake_increment"]
    groups = {}
    seen = set()
    aliases = set()
    for name in receipt["manifests"]:
        schema, table = name.split(".")
        if not schema.isidentifier() or not table.isidentifier():
            raise ValueError("invalid table name")
        layer = folder / schema / table
        paths = [Path(p) for p in inc.files(layer, summary)]
        manifest = json.loads((layer / "manifest.json").read_bytes())
        _references(c, folder.parents[2], name, paths, manifest)
        pending = []
        for path in paths:
            key = path.relative_to(folder.parent).as_posix()
            seen.add(path)
            if key in receipt["aliases"]:
                aliases.add(key)
            else:
                pending.append(path)
        if not pending:
            continue
        shape = _shape(c, _scan(pending))
        if any(_shape(c, _scan([p])) != shape for p in pending):
            raise ValueError("mixed physical schemas")
        suffix = sealed_lake.fingerprint(shape)[:16]
        groups[f"{schema}_{table}_{suffix}"] = pending
    if (seen != set(folder.rglob("*.parquet")) or aliases != receipt["aliases"].keys()):
        raise ValueError("unexpected unregistered release file or alias")
    return groups


def _history(c):
    return c.execute("""
        SELECT snapshot_id, author, commit_message FROM live.snapshots()
        WHERE snapshot_id > 0 ORDER BY snapshot_id
    """).fetchall()


def _expected(index):
    return [(i, tag, index["releases"][tag]) for i, tag in enumerate(index["snapshots"], 1)]


@contextmanager
def _open(root, *, write=False):
    path = root / inc.CATALOG
    if (path.resolve() != path or (root / "files").resolve() != root / "files"
            or (not write and Path(f"{path}.wal").exists())):
        raise ValueError("unexpected increment catalog or pending WAL")
    with TemporaryDirectory(dir=root, prefix=".verify-") as tmp, duckdb.connect(config={
        "threads": 2, "memory_limit": "1536MB", "preserve_insertion_order": False,
        "temp_directory": Path(tmp).as_posix(), "max_temp_directory_size": "4GB",
    }) as c:
        catalog = lake.sql_path("ducklake:" + path.as_posix())
        files = lake.sql_path((root / "files").as_posix())
        options = f"DATA_PATH {files}, DATA_INLINING_ROW_LIMIT 0" if write else "READ_ONLY"
        c.execute(f"LOAD ducklake; ATTACH {catalog} AS live ({options})")
        yield c
    if any(p.is_file() for p in (root / "files").rglob("*")):
        raise ValueError("unexpected managed copy of external partitions")


def _check_rows(c, name, paths, snap):
    changes = (f"(SELECT * EXCLUDE (snapshot_id,rowid,change_type) "
               f"FROM live.table_changes('{name}',{snap},{snap}) WHERE change_type='insert')")
    scan = _scan(paths)
    count = c.execute(f"SELECT count(*) FROM {scan}").fetchone()[0]
    if not same_rows(c, scan, changes, count):
        raise ValueError(f"increment values or schema differ: {name}")
    return count


def _members(c, groups, *, exact):
    actual = {table for table, in c.execute("""
        SELECT table_name FROM information_schema.tables
        WHERE table_catalog='live' AND table_schema='main'
    """).fetchall()}
    if (exact and actual != groups.keys()) or not groups.keys() <= actual:
        raise ValueError("unexpected increment tables")
    identities = set()
    for name, paths in groups.items():
        expected = {(p, p.stat().st_size) for p in paths}
        for path, size, _, key, deleted, *_ in c.execute(
            "SELECT * FROM ducklake_list_files('live', ?)", [name]
        ).fetchall():
            file = Path(path)
            stamp = file.stat()
            ident = stamp.st_dev, stamp.st_ino
            if (key or deleted or not stamp.st_ino or ident in identities
                    or file.resolve() != file or stamp.st_size != size
                    or (exact and (file, size) not in expected)):
                raise ValueError(f"unexpected increment file: {file}")
            identities.add(ident)
            expected.discard((file, size))
        if expected:
            raise ValueError(f"missing increment files: {name}")


def append(root, index, tag, sha, groups):
    """May be retried after a process death on either side of COMMIT."""
    if not groups:
        return
    expected = _expected(index)
    snap = len(expected) + 1
    committed = [*expected, (snap, tag, sha)]
    if expected and not (root / inc.CATALOG).is_file():
        raise ValueError("missing previous increment catalog")
    with _open(root, write=True) as c:
        history = _history(c)
        if history == expected:
            c.execute("BEGIN")
            for name, paths in groups.items():
                c.execute(f"CREATE TABLE IF NOT EXISTS live.main.{name} AS "
                          f"SELECT * FROM {_scan(paths)} LIMIT 0")
                if _shape(c, "live.main." + name) != _shape(c, _scan(paths)):
                    raise ValueError("incompatible DuckLake table")
                c.execute("CALL ducklake_add_data_files('live',?,?,hive_partitioning=>false)",
                          [name, [p.as_posix() for p in paths]])
            c.execute("CALL ducklake_set_commit_message('live',?,?)", [tag, sha])
            c.execute("COMMIT")
        elif history != committed:
            raise ValueError("unrecognized increment transaction")
    with _open(root) as c:
        if _history(c) != committed:
            raise ValueError("missing increment transaction")
        _members(c, groups, exact=False)
        for name, paths in groups.items():
            _check_rows(c, name, paths, snap)
    index["snapshots"].append(tag)
    index["catalog"] = digest(root / inc.CATALOG)


def verify_inputs(c, data, tag, *, checked=None):
    """Check inherited rows and checkpoint donors even for metadata-only releases."""
    store = WarmLayerStore(data / "warm")
    for schema, table in sorted(WARM_TABLES):
        verified_layers(c, store, tag, schema, table, checked=checked)


def audit(data):
    """Serialize maintenance with an append, without holding the control DB lock."""
    root = data / inc.ROOT
    if not root.exists() and not root.is_symlink():
        inc.check_releases(data, {"releases": {}})
        return dict(releases=0, snapshots=0, files=0, rows=0)
    with lease(root), parquet_registry.opening():
        return _audit(data)


def lease(root):
    from app.utils.duckdb_write_lock import duckdb_write_lock

    if root.resolve() != root or not root.is_dir():
        raise ValueError("missing or redirected increment directory")
    return duckdb_write_lock(root / "catalog.lock", timeout_seconds=0)


def _audit(data):
    root = data / inc.ROOT
    state = inc.index(data)
    tags = inc.retained(data)
    if not state["snapshots"] and (root / inc.CATALOG).exists():
        raise ValueError("unexpected increment catalog")
    groups = defaultdict(list)
    checked = {}
    total = 0
    with (_open(root) if state["snapshots"] else duckdb.connect()) as c:
        if state["snapshots"] and _history(c) != _expected(state):
            raise ValueError("unexpected increment history")
        for tag in tags:
            summary = inc.checked_summary(data, tag)
            additions = tables(c, data / "warm/exported" / tag, summary)
            verify_inputs(c, data, tag, checked=checked)
            if bool(additions) != (tag in state["snapshots"]):
                raise ValueError("inconsistent increment membership")
            for name, paths in additions.items():
                snap = state["snapshots"].index(tag) + 1
                total += _check_rows(c, name, paths, snap)
                groups[name].extend(paths)
        if state["snapshots"]:
            _members(c, groups, exact=True)
    return dict(releases=len(tags), snapshots=len(state["snapshots"]),
                files=sum(map(len, groups.values())), rows=total)
