"""Pin a resolved warm release without copying or modifying any Parquet data.

Run from backend/. Dry run by default. All physical source layers remain live
dependencies, including layers retained for independently pinned research.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

import duckdb

from app.repositories.warm_layer import (
    _RELEASE_TAG,
    WARM_TABLES,
    WarmLayerStore,
    checkpoint_hash,
)
from app.repositories.warm_verification import checked_layer as _layer


def prepare(store: WarmLayerStore, source: str, tag: str) -> dict:
    if not all(_RELEASE_TAG.fullmatch(t) for t in (source, tag)) or tag <= source:
        raise ValueError("invalid checkpoint tags or order")
    if store.latest_release_tag != source or store.release_path(tag).exists():
        raise ValueError("expected current source and a fresh checkpoint tag")
    summaries = {}
    sources = {}
    for parent in store.release_dependencies(source):
        if not _RELEASE_TAG.fullmatch(parent) or parent >= tag:
            raise ValueError(f"invalid source: {parent}")
        folder = store.release_path(parent)
        if folder.resolve() != folder or not store._release_is_complete(parent):
            raise ValueError(f"unverified source: {parent}")
        raw = (folder / "export_summary.json").read_bytes()
        summaries[parent] = json.loads(raw)
        sources[parent] = hashlib.sha256(raw).hexdigest()
        for item in summaries[parent].get("tables", []):
            path = folder / item["schema"] / item["table"]
            if (item["schema"], item["table"]) not in WARM_TABLES or not path.is_dir():
                raise ValueError(f"unknown or missing release table: {path}")

    previous = summaries[store.release_lineage(source)[-1]].get("checkpoint", {})
    tables = {}
    with duckdb.connect(":memory:", config={"threads": 1}) as conn:
        for schema, table in sorted(WARM_TABLES):
            layers = []
            for path in store.table_globs(schema, table, source):
                if path.resolve() != path:
                    raise ValueError(f"external source table: {path}")
                layer = _layer(conn, path, summaries[path.parents[1].name])
                for prior in previous.get("tables", {}).get(f"{schema}.{table}", []):
                    if prior["tag"] == layer["tag"] and prior != layer:
                        raise ValueError(f"checkpoint content changed: {path}")
                layers.append(layer)
            tables[f"{schema}.{table}"] = layers
    if not any(tables.values()):
        raise ValueError("empty checkpoint")
    index = {"version": 1, "source": source, "sources": sources, "tables": tables}
    summary = {
        "release_tag": tag,
        "base_release_tag": source,
        "partial_release": True,
        "tables": [],
        "checkpoint": index,
        "checkpoint_sha256": checkpoint_hash(index),
        "all_ok": True,
    }
    store._validate_checkpoint(tag, summary)
    return summary


def checkpoint(store: WarmLayerStore, source: str, tag: str, *, publish: bool = False) -> dict:
    summary = prepare(store, source, tag)
    if not publish:
        return summary
    target = store.release_path(tag)
    target.mkdir(exist_ok=False)
    temp = target / ".export_summary.json.tmp"
    try:
        with temp.open("x", encoding="utf-8") as stream:
            json.dump(summary, stream, sort_keys=True, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        if store.latest_release_tag != source:
            raise ValueError("warm release changed during checkpoint")
        store._validate_checkpoint(tag, summary)
        os.replace(temp, target / "export_summary.json")
    except Exception:
        temp.unlink(missing_ok=True)
        target.rmdir()
        raise
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warm-root", type=Path, help="Root containing exported/")
    parser.add_argument("--source", required=True)
    parser.add_argument("--release-tag", required=True)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    store = WarmLayerStore(args.warm_root)
    summary = checkpoint(store, args.source, args.release_tag, publish=args.publish)
    tables = summary["checkpoint"]["tables"]
    layers = [item for refs in tables.values() for item in refs]
    print(json.dumps({
        "published": args.publish,
        "release_tag": args.release_tag,
        "source": args.source,
        "layers": {name: len(refs) for name, refs in tables.items()},
        "files": sum(item["files"] for item in layers),
        "bytes_referenced": sum(item["bytes"] for item in layers),
        "checkpoint_sha256": summary["checkpoint_sha256"],
    }))


if __name__ == "__main__":
    main()
