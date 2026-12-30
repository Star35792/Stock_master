"""Verify actual warm dependencies before treating an incoming row as already stored."""

import hashlib
import json
from pathlib import Path

from app.database import lake_binding as lake_files, parquet_registry, shared_lake
from app.repositories.warm_layer import checkpoint_hash, partition_inventory


def checked_layer(conn, path: Path, summary: dict) -> dict:
    tag = path.parents[1].name
    entry = shared_lake.binding(path)
    if sealed := (entry[0]["layer"] if entry else lake_files.factor_layer(path)):
        count = conn.execute(f"SELECT count(*) FROM {lake_files.layer_scan(path)}").fetchone()[0]
        if count != sealed["physical_rows"]:
            raise ValueError("changed shared projection")
        return sealed
    inventory = partition_inventory(path)
    if not inventory:
        raise ValueError(f"empty checkpoint source: {path}")
    item = next(
        (row for row in summary.get("tables", [])
         if (row["schema"], row["table"]) == (path.parent.name, path.name)),
        {},
    )
    rows = conn.execute(f"SELECT count(*) FROM {lake_files.layer_scan(path)}").fetchone()[0]
    if item.get("row_count", rows) != rows:
        raise ValueError(f"source count mismatch: {path}")

    manifest = path / "manifest.json"
    expected = {}
    if manifest.exists() or item.get("manifest"):
        data = json.loads(manifest.read_text("utf-8"))
        if data["row_count"] != rows or len(data["files"]) != len(inventory):
            raise ValueError(f"manifest count mismatch: {path}")
        for entry in data["files"]:
            # A historical combined release retained its original tag in the manifest.
            # Only compare relative names. Never open a path supplied by a manifest.
            parts = entry["path"].replace("\\", "/").split("/")
            if parts[1:3] != [path.parent.name, path.name]:
                raise ValueError(f"manifest table mismatch: {path}")
            expected["/".join(parts[3:])] = (entry["size"], entry["sha256"])
    digests = []
    for name, size in inventory:
        file = path / name
        if file.resolve() != file or not file.is_relative_to(path):
            raise ValueError(f"external partition: {file}")
        with file.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if expected and expected.get(name) != (size, digest):
            raise ValueError(f"partition mismatch: {file}")
        digests.append((name, size, digest))
    return {
        "tag": tag,
        "files": len(inventory),
        "physical_rows": rows,
        "bytes": sum(size for _, size in inventory),
        "inventory": checkpoint_hash(inventory),
        "content_sha256": checkpoint_hash(digests),
    }


def verified_layers(conn, store, tag, schema, table, *, checked=None):
    """Check ancestors and full checkpoint digests before skipping any new write."""
    summaries = {}
    for parent in store.release_sources(tag):
        folder = store.release_path(parent)
        path = folder / "export_summary.json"
        if path.resolve() != path or not store._release_is_complete(parent):
            raise ValueError(f"unverified warm parent: {parent}")
        payload = json.loads(path.read_bytes())
        summaries[parent] = payload
        for item in payload.get("tables", []):
            if (item["schema"], item["table"]) == (schema, table):
                declared = folder / schema / table
                if not declared.is_dir() or declared.resolve() != declared:
                    raise ValueError(f"missing declared layer: {declared}")
    root = store.release_lineage(tag)[-1]
    index = summaries[root].get("checkpoint", {}).get("tables", {})
    pinned = {item["tag"]: item for item in index.get(f"{schema}.{table}", [])}
    folders = store.table_globs(schema, table, tag)
    for path in folders:
        name = path.parents[1].name
        if path.resolve() != path or name not in summaries:
            raise ValueError(f"unverified layer: {path}")
        registered = parquet_registry.registered(path)
        if (name not in pinned and not (path / "manifest.json").is_file()
                and not registered and not shared_lake.binding(path)):
            raise ValueError(f"missing parent manifest: {path}")
        # A catalog audit visits common ancestors repeatedly under one publisher
        # lock. Recheck each pin, while streaming the physical contents just once.
        if checked is None:
            actual = checked_layer(conn, path, summaries[name])
        else:
            if path not in checked:
                checked[path] = checked_layer(conn, path, summaries[name])
            actual = checked[path]
        if name in pinned and pinned[name] != actual:
            raise ValueError(f"checkpoint content changed: {path}")
    return folders
