"""Closed membership of the version-3 lake. Source releases remain immutable."""

import hashlib
import json
from functools import lru_cache
from pathlib import Path

import duckdb

from app.database import lake_binding as sealed, version_members as vm

ROOT = Path("shared_lake/v3")
MARKER = ".shared-v3"
READY = "8a577601799219427b66b6337ca939c2f491f024751c2013a4ccf43bfdca14c3"
CONTRACT = "f6aba1692c28f9b4844cb271f97066459584a200abecedddb27a166546e44bcf"


def contract(data, info):
    paths = scans(data, info)
    queries = {key: vm.projection(data, key, paths) for key in vm.LAYERS}
    text = json.dumps([duckdb.__version__, queries], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


@lru_cache(maxsize=4)
def _check_contract(data, ready):
    if contract(data, json.loads((data / ROOT / "READY.json").read_bytes())) != CONTRACT:
        raise ValueError("shared projection or runtime changed, reconcile before use")


def scans(data, info, *, evidence_only=False):
    result = {}
    for name, paths in info["tables"].items():
        if evidence_only and not name.startswith("evidence_"):
            continue
        files = []
        for rel, (size, sha) in sorted(paths.items()):
            path = data / ROOT / "files" / rel
            sealed.verify(path, sha, size)
            files.append(path.absolute().as_posix())
        result[name] = f"read_parquet({sealed.sql_path(files)}, hive_partitioning=false)"
    return result


def receipt(data):
    root = data / ROOT
    if (root / "catalog.ducklake.wal").exists():
        raise ValueError("unsealed shared lake")
    sealed.verify(root / "READY.json", READY)
    info = json.loads((root / "READY.json").read_bytes())
    sealed.verify(root / "catalog.ducklake", info["catalog"])
    if info["parent"] != sealed.READY or set(info["layers"]) != set(vm.LAYERS):
        raise ValueError("unknown shared release set")
    _check_contract(data.absolute(), READY)
    return info


def marker(key):
    return f"{READY} {key}\n".encode()


def binding(folder: Path):
    from app.database import legacy_layers, release_members

    folder = folder.absolute()
    key = "/".join(folder.parts[-3:])
    flag = folder / release_members.MARKER
    if ((key in release_members.DONORS and len(folder.parents) > 4
         and folder.parents[2].name == "exported") or flag.exists() or flag.is_symlink()):
        for name in (MARKER, legacy_layers.MARKER, sealed.MARKER):
            if (folder / name).exists() or (folder / name).is_symlink():
                raise ValueError("ambiguous release generation")
        return release_members.binding(folder, key)
    if (key in legacy_layers.DEPENDENCIES and len(folder.parents) > 4
            and folder.parents[2].name == "exported") or (folder / legacy_layers.MARKER).exists():
        if (folder / MARKER).exists():
            raise ValueError("ambiguous layer generation")
        return legacy_layers.binding(folder, key)
    flag = folder / MARKER
    if not flag.exists():
        if len(folder.parents) > 4 and folder.parents[2].name == "exported":
            if key in vm.LAYERS and (folder.parents[4] / "shared-v3-transition.json").exists():
                raise ValueError(f"missing shared binding: {folder}")
        return None
    data = folder.parents[4]
    if (key not in vm.LAYERS or folder != data / "warm/exported" / key
            or folder.resolve() != folder or flag.is_symlink() or flag.read_bytes() != marker(key)
            or next(folder.rglob("*.parquet"), None) is not None):
        raise ValueError(f"unexpected shared location: {folder}")
    info = receipt(data)
    layer = info["layers"][key]
    sealed.verify(folder.parents[1] / "export_summary.json", layer["summary"])
    if layer["manifest"]:
        size, sha = layer["manifest"]
        sealed.verify(folder / "manifest.json", sha, size)
    elif (folder / "manifest.json").exists():
        raise ValueError("unrecognized manifest")
    if key == vm.RAW:
        sealed.verify(data / "hithink_dumps/daily-k.parquet", info["dump"])
    return layer, vm.projection(data, key, scans(data, info))


def logical_files(folder: Path):
    if entry := binding(folder):
        return entry[0]["files"]
    # A compact increment has real partitions, but their raw columns are not
    # the complete logical observation. Audit readers must also use layer_scan.
    manifest = folder / "manifest.json"
    if manifest.is_file() and (folder.parents[1] / "export_summary.json").is_file():
        from app.database import parquet_registry

        doc = json.loads(manifest.read_bytes())
        if doc.get("frozen_members") and parquet_registry.registered(folder):
            return {
                "/".join(item["path"].replace(chr(92), "/").split("/")[3:]):
                (item["size"], item["sha256"]) for item in doc["files"]
            }
    return None


def view_digest(c, catalog):
    c.execute("""
        SELECT schema_name,view_name,sql FROM duckdb_views() WHERE database_name=?
        AND NOT internal AND (schema_name='metadata' OR (schema_name='raw'
        AND view_name='vendor_snapshot') OR (schema_name='factor' AND view_name='factor_run'))
        ORDER BY schema_name,view_name
    """, [catalog])
    return hashlib.sha256(json.dumps(c.fetchall()).encode()).hexdigest()


def validate_evidence(c, catalog, data):
    c.execute("""
        SELECT view_name,sql FROM duckdb_views()
        WHERE database_name=? AND schema_name='metadata' AND starts_with(view_name,'evidence_')
    """, [catalog])
    views = dict(c.fetchall())
    if not views:
        c.execute("""
            SELECT 1 FROM duckdb_columns() WHERE database_name=? AND schema_name='metadata'
            AND table_name='json_body' AND column_name='is_part'
        """, [catalog])
        if c.fetchone():
            raise ValueError("missing evidence views")
        return
    info = receipt(data)
    expected = scans(data, info, evidence_only=True)
    from app.database import originals

    if originals.installed(c, catalog):
        originals.validate(c, catalog, data)
    elif "snapshot" in info and view_digest(c, catalog) != info["views"]:
        raise ValueError("unexpected shared evidence definition")
    if views.keys() != expected.keys():
        raise ValueError("incomplete evidence binding")
    for name, query in views.items():
        paths = info["tables"][name]
        if (f"metadata.{name}_hot" not in query or query.count(".parquet") != len(paths)
                or not all((data / ROOT / "files" / p).absolute().as_posix() in query
                           for p in paths)):
            raise ValueError(f"invalid view {name}")


def verify_active(data):
    info = receipt(data)
    for key in vm.LAYERS:
        if not binding(data / "warm/exported" / key):
            raise ValueError(f"missing release {key}")
    return info


# After migration both November exports were reconciled with EXCEPT ALL:
# each of their 27,841 NULL-id rows already exists in batch 5818 of vm.RAW.
# This exception is invalid if the base is absent or any input bytes change.
_ANONYMOUS_COPIES = {
    "20261111-0250-data-close": "b26aeecba45ddcc67b8c4a9c43b805f21fc13f56d8dac16576b32e4c52345ed1",
    "20261111-0215-data-close": "8beb9a9e046230d00df1bfffb02c750787ab1ce2bd2d6ca1c619e8d0e9b31ed8",
}


def anonymous_sources(folders: list[Path]) -> list[int]:
    """Keep all anonymous receipts except the two proven re-exports of the same batch."""
    if not any((folder / MARKER).is_file() and "/".join(folder.parts[-3:]) == vm.RAW
               for folder in folders):
        return list(range(len(folders)))
    keep = []
    for i, folder in enumerate(folders):
        tag = folder.parents[1].name
        if tag not in _ANONYMOUS_COPIES:
            keep.append(i)
            continue
        manifest = folder / "manifest.json"
        sealed.verify(manifest, _ANONYMOUS_COPIES[tag])
        entries = json.loads(manifest.read_bytes())["files"]
        expected = {"/".join(e["path"].replace(chr(92), "/").split("/")[3:]): e for e in entries}
        if archived := logical_files(folder):
            if archived != {k: [e["size"], e["sha256"]] for k, e in expected.items()}:
                raise ValueError(f"changed repeated raw membership: {tag}")
            continue
        files = {p.relative_to(folder).as_posix(): p for p in folder.rglob("*.parquet")}
        if files.keys() != expected.keys():
            raise ValueError(f"incomplete repeated raw batch: {tag}")
        for key, path in files.items():
            sealed.verify(path, expected[key]["sha256"], expected[key]["size"])
    return keep
