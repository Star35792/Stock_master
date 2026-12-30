"""Share only identical immutable warm partitions, with all original paths intact."""

import hashlib
import json
import os
from collections import defaultdict
from pathlib import Path


def _sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _safe(path: Path, root: Path):
    if not path.is_relative_to(root) or path.resolve() != path or not path.is_file():
        raise ValueError(f"redirected partition: {path}")


def candidates(root, *, only=None, exclude=()):
    root = root.absolute()
    groups = defaultdict(list)
    for manifest in sorted(root.glob("*/" + (only or "*/*") + "/manifest.json")):
        folder = manifest.parent
        if folder.relative_to(root).as_posix() in exclude:
            continue
        summary = folder.parents[1] / "export_summary.json"
        if not summary.exists() or not json.loads(summary.read_bytes()).get("all_ok"):
            continue
        _safe(manifest, root)
        _safe(summary, root)
        entries = {}
        for item in json.loads(manifest.read_bytes())["files"]:
            name = "/".join(item["path"].replace(chr(92), "/").split("/")[3:])
            entries[name] = item["size"], item["sha256"]
        for path in sorted(folder.rglob("*.parquet")):
            name = path.relative_to(folder).as_posix()
            if name not in entries:
                continue
            size, sha = entries[name]
            if path.stat().st_size == size:
                groups[(path.relative_to(root).parts[1:], size, sha)].append(path)
    return groups


def identical(root, exclude):
    for (_, size, sha), paths in candidates(root, exclude=exclude).items():
        if len(paths) < 2:
            continue
        for path in paths:
            _safe(path, root)
            if path.stat().st_nlink != 1 or _sha(path) != sha:
                raise ValueError(f"changed or linked partition: {path}")
        for path in paths[1:]:
            yield paths[0], path, size, sha


def reuse_export(root, folder, entries):
    """Called on fresh output before manifest publication. Never replace a published file."""
    folder, root = folder.absolute(), root.absolute()
    if (folder / "manifest.json").exists() or (folder.parents[1] / "export_summary.json").exists():
        raise FileExistsError("release already published")
    only = "/".join(folder.parts[-2:])
    groups = candidates(root, only=only)
    for entry in entries:
        path = root / entry["path"]
        _safe(path, folder)
        match = groups.get((path.relative_to(root).parts[1:], entry["size"], entry["sha256"]))
        if not match:
            continue
        source = match[0]
        _safe(source, root)
        if (_sha(source) != entry["sha256"] or _sha(path) != entry["sha256"]
                or path.stat().st_nlink != 1):
            raise ValueError("immutable partition changed during export")
        tmp = path.with_suffix(".reuse")
        tmp.hardlink_to(source)
        try:
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def delta_source(con, store, parent, schema, table):
    """Compare each source key only with its newest visible parent observation.

    Never suppress a correction that happens to match a superseded ancestor.
    Missing or duplicate identities are not proof of equivalence.
    """
    from app.database.lake_binding import layer_scan
    from app.repositories.warm_layer import WARM_TABLE_KEYS
    from app.repositories.warm_verification import verified_layers

    source = f"{schema}.{table}"
    keys = WARM_TABLE_KEYS[schema, table]
    folders = verified_layers(con, store, parent, schema, table)

    def columns(relation):
        return {col[0]: col[1] for col in con.execute(
            f"SELECT * FROM {relation} LIMIT 0"
        ).description if col[0] not in ("trade_year", "trade_month")}

    shape = columns(source)
    if not folders or not set(keys) <= shape.keys():
        return source, 0
    if not all(col.isidentifier() for col in shape):
        raise ValueError("unexpected source column")
    key_list = ",".join(keys)
    lhs = ",".join(f't."{k}"' for k in keys)
    equal = " AND ".join(f't."{k}" IS NOT DISTINCT FROM p."{k}"' for k in shape)
    seen = "temp.main.warm_seen"
    con.execute(f"DROP TABLE IF EXISTS {seen}")
    con.execute(f"""
        CREATE TEMP TABLE warm_seen AS
        SELECT {key_list}, false AS identical FROM {source} WHERE false
    """)
    for folder in folders:
        scan = layer_scan(folder)
        # A different schema shadows older candidates but cannot prove equality.
        match = equal if columns(scan) == shape else "false"
        con.execute(f"""
            INSERT INTO {seen}
            SELECT {lhs}, count(*)=1 AND bool_and({match})
            FROM {scan} p
            JOIN (SELECT * FROM {source} ANTI JOIN {seen} USING ({key_list})) t
                USING ({key_list})
            GROUP BY {lhs}
        """)
    inherited = con.execute(f"SELECT count(*) FROM {seen} WHERE identical").fetchone()[0]
    remaining = f"""(SELECT * FROM {source} ANTI JOIN
        (SELECT {key_list} FROM {seen} WHERE identical) old USING ({key_list}))"""
    return remaining, inherited
