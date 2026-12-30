"""Prove complete, multiplicity-preserving equality before retiring any layer."""

import json
import tempfile
from pathlib import Path

import duckdb

from app.database import lake_binding as sealed, version_members as vm
from scripts.maintenance.checkpoint_warm_layer import _layer
from scripts.maintenance.control_archive_checks import digest, literal
from scripts.maintenance.share_ducklake import _manifest
from scripts.maintenance.vault_build import DATA, DB, DUMP, PREVIOUS, ROOT, _configure
from scripts.maintenance.version_members import original


def catalog_inventory(c, root):
    catalog = root / "catalog.ducklake"
    if catalog.resolve() != catalog or catalog.with_suffix(".ducklake.wal").exists():
        raise ValueError("unexpected or unsealed catalog")
    c.execute(f"LOAD ducklake; ATTACH {sealed.sql_path('ducklake:' + catalog.as_posix())} "
              "AS vault (READ_ONLY)")
    snapshot = c.execute("SELECT max(snapshot_id) FROM vault.snapshots()").fetchone()[0]
    result = {}
    seen = {}
    for (name,) in c.execute("""
        SELECT table_name FROM information_schema.tables WHERE table_catalog='vault'
        ORDER BY table_name
    """).fetchall():
        paths = {}
        for file, size, _, key, deleted, *_ in c.execute(
            "SELECT * FROM ducklake_list_files('vault', ?)", [name]
        ).fetchall():
            path = Path(file)
            if (deleted or key or path.resolve() != path or path.stat().st_size != size
                    or path.parent != root / "files/main" / name):
                raise ValueError("not an immutable table")
            if c.execute(f"""
                SELECT DISTINCT compression FROM parquet_metadata({literal(path)})
            """).fetchall() != [("UNCOMPRESSED",)]:
                raise ValueError("unexpected codec")
            rel = path.relative_to(root / "files").as_posix()
            paths[rel] = [size, digest(path)]
        if not paths or paths.keys() & seen.keys():
            raise ValueError(name)
        seen.update(paths)
        result[name] = paths
    if seen != _manifest(root / "files"):
        raise ValueError("file list changed")
    return dict(catalog=digest(catalog), snapshot=snapshot, tables=result)


def tables(c):
    return dict(previous=PREVIOUS, parent=sealed.READY, dump=DUMP, **catalog_inventory(c, ROOT))


def compare(c, key, left, right):
    def shape(source):
        return [(d[0], d[1]) for d in c.execute(f"SELECT * FROM {source} LIMIT 0").description]

    columns = shape(left)
    if dict(columns) != dict(shape(right)):
        raise ValueError(f"changed schema: {key}: {columns} vs {shape(right)}")
    fields = ",".join('"' + col + '"' for col, _ in columns)
    count = c.execute(f"SELECT count(*) FROM {left}").fetchone()[0]
    other = c.execute(f"SELECT count(*) FROM {right}").fetchone()[0]
    if count != other:
        raise ValueError(f"changed count {key}: {count} vs {other}")
    windows = ["true"]
    if count > 2_000_000 and key not in (vm.EARLY,):
        lo, hi = c.execute(
            f"SELECT year(min(trade_date)),year(max(trade_date)) FROM {left}"
        ).fetchone()
        windows = [f"trade_date BETWEEN '{y}-01-01' AND '{y}-12-31'" for y in range(lo, hi+1)]
        if c.execute(f"SELECT 1 FROM {left} WHERE trade_date IS NULL LIMIT 1").fetchone():
            raise ValueError("null partition key")
    # Equal total counts plus empty EXCEPT ALL on every input row proves both directions.
    for scope in windows:
        if c.execute(f"""
            SELECT {fields} FROM {left} WHERE {scope}
            EXCEPT ALL SELECT {fields} FROM {right} WHERE {scope} LIMIT 1
        """).fetchone():
            raise ValueError(f"row mismatch {key} {scope}")
    return count


def check_layers(c, info):
    from app.database.shared_lake import scans

    bindings = scans(DATA, info)
    layers = {}
    for key in vm.LAYERS:
        path = DATA / "warm/exported" / key
        summary = path.parents[1] / "export_summary.json"
        layer = _layer(c, path, json.loads(summary.read_bytes()))
        files = _manifest(path)
        meta = files.pop("manifest.json", None)
        if not all(k.endswith(".parquet") for k in files):
            raise ValueError("unexpected files")
        old = original(DATA, key)
        new = vm.projection(DATA, key, bindings)
        rows = compare(c, key, old, new)
        print(key, rows, flush=True)
        if rows != layer["physical_rows"]:
            raise ValueError("different export count")
        layers[key] = dict(layer=layer, files=files, manifest=meta, summary=digest(summary))
    return layers


def inspect():
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".check-") as tmp, duckdb.connect() as c:
        _configure(c, DB, Path(tmp))
        c.execute("SET TimeZone='UTC'; SET threads=2; SET preserve_insertion_order=false")
        info = tables(c)
        info["layers"] = check_layers(c, info)
        return info
