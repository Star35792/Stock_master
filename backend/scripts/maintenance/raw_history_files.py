"""Adopt existing release files. The new catalog owns no independent raw file copy."""

import json
from pathlib import Path

from app.database import lake_binding as lake, raw_history
from app.repositories.warm_verification import checked_layer
from scripts.maintenance.control_archive_checks import digest
from scripts.maintenance.verify_vault import compare


def layers(c, data):
    result = {}
    for name, key in raw_history.SOURCES.items():
        folder = data / "warm/exported" / key
        summary = folder.parents[1] / "export_summary.json"
        payload = json.loads(summary.read_bytes())
        if (folder.resolve() != folder or summary.resolve() != summary
                or payload.get("all_ok") is not True):
            raise ValueError(f"unverified raw layer: {key}")
        files = {}
        for path in folder.rglob("*"):
            if path.resolve() != path or path.is_symlink() or path.is_junction():
                raise ValueError("redirected dependency")
            if path.is_file():
                files[path.relative_to(folder).as_posix()] = [path.stat().st_size, digest(path)]
        manifest = files.pop("manifest.json")
        if not files or not all(k.endswith(".parquet") for k in files):
            raise ValueError("unexpected raw file inventory")
        result[name] = dict(layer=checked_layer(c, folder, payload), summary=digest(summary),
                            manifest=manifest, files=files)
    return result


def register(c, data):
    items = layers(c, data)
    scans = raw_history.sources(data, {"layers": items})
    c.execute("BEGIN")
    for name, key in raw_history.SOURCES.items():
        paths = [(data / "warm/exported" / key / f).as_posix()
                 for f in sorted(items[name]["files"])]
        c.execute(f"CREATE TABLE vault.main.{name} AS SELECT * FROM {scans[name]} LIMIT 0")
        c.execute("CALL ducklake_add_data_files('vault', ?, ?, hive_partitioning=>false)",
                  [name, paths])
    c.execute("COMMIT")


def inventory(c, data, root):
    catalog = root / "catalog.ducklake"
    if (catalog.resolve() != catalog or (root / "catalog.ducklake.wal").exists()
            or any(p.is_file() for p in (root / "files").rglob("*"))):
        raise ValueError("expected sealed external registrations only")
    items = layers(c, data)
    scans = raw_history.sources(data, {"layers": items})
    c.execute(f"LOAD ducklake; ATTACH {lake.sql_path('ducklake:' + catalog.as_posix())} "
              "AS vault (READ_ONLY)")
    snapshot = c.execute("SELECT max(snapshot_id) FROM vault.snapshots()").fetchone()[0]
    names = {row[0] for row in c.execute("""
        SELECT table_name FROM information_schema.tables WHERE table_catalog='vault'
    """).fetchall()}
    if names != raw_history.SOURCES.keys():
        raise ValueError("unexpected external tables")
    for name, key in raw_history.SOURCES.items():
        folder = data / "warm/exported" / key
        members = {(folder / rel, size) for rel, (size, _) in items[name]["files"].items()}
        for file, size, _, key_id, deleted, *_ in c.execute(
            "SELECT * FROM ducklake_list_files('vault', ?)", [name]
        ).fetchall():
            path = Path(file)
            if key_id or deleted or path.resolve() != path or (path, size) not in members:
                raise ValueError("unexpected raw dependency")
            members.remove((path, size))
        if members:
            raise ValueError("missing raw dependency")
        n = compare(c, name, scans[name], "vault.main." + name)
        if n != items[name]["layer"]["physical_rows"]:
            raise ValueError(f"changed raw membership {name}")
    return dict(catalog=digest(catalog), snapshot=snapshot, layers=items)
