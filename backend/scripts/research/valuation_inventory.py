"""Resolve published share data without accepting stray or incomplete valuation layers."""

import json
from collections import deque
from pathlib import Path

import duckdb

from app.repositories.warm_layer import WarmLayerStore, checkpoint_hash, partition_inventory
from scripts.maintenance.checkpoint_warm_layer import _layer as describe_layer
from scripts.research.daily_bar_inventory import manifest_inventory

SCHEMA, TABLE = "research", "valuation_history"


class MissingDeclaredValuation(ValueError):
    """The release declares a table, but it has no physical partitions."""


def _summary(store, tag):
    file = store.release_path(tag) / "export_summary.json"
    if file.resolve() != file:
        raise ValueError("external_valuation_summary")
    summary = json.loads(file.read_text("utf-8"))
    if (not isinstance(summary, dict) or summary.get("release_tag") != tag
            or summary.get("all_ok") is not True or not isinstance(summary.get("tables"), list)):
        raise ValueError("invalid_valuation_summary")
    return summary


def _physical(folder, summary, entry):
    if folder.resolve() != folder:
        raise ValueError("external_valuation_folder")
    files = partition_inventory(folder)
    if not files:
        raise MissingDeclaredValuation("missing_declared_valuation")
    for name, size in files:
        path = folder / name
        if size <= 0 or not path.is_file() or path.resolve() != path:
            raise ValueError("invalid_valuation_partition")

    manifest = folder / "manifest.json"
    published = [entry]
    if manifest.exists() or manifest.is_symlink() or entry.get("manifest") is not None:
        if not manifest.is_file():
            raise ValueError("missing_valuation_manifest")
        published.append(manifest_inventory(folder, SCHEMA, TABLE))
    elif len(files) != 1 or files[0][0] != "data_0.parquet":
        # The historical exporter has no manifest, just one dated file.
        raise ValueError("unexpected_legacy_valuation_files")
    limits = {"threads": 1, "memory_limit": "128MB", "max_temp_directory_size": "0B"}
    with duckdb.connect(":memory:", config=limits) as db:
        total, dated, first, last = db.execute("""
            SELECT count(*), count(trade_date), min(trade_date), max(trade_date)
            FROM read_parquet(?, hive_partitioning=false, union_by_name=true)
        """, [[str(folder / name) for name, _ in files]]).fetchone()
        for declaration in published:
            if (type(declaration.get("row_count")) is not int or not total or dated != total
                    or total != declaration["row_count"]
                    or str(first) != declaration.get("min_date")
                    or str(last) != declaration.get("max_date")):
                raise ValueError("inconsistent_valuation_counts_or_dates")
        # Recompute the publisher's file hashes and physical row count in memory.
        # Only its read-only descriptor is used, never checkpoint preparation or publication.
        return describe_layer(db, folder, summary)


def _chain(store, tag):
    """Expand checkpoints through their source instead of trusting the indexed layer order."""
    pending = deque(store.release_lineage(tag))
    seen, pins, folders, records = set(), [], [], []
    snapshot = False
    while pending:
        parent = pending.popleft()
        if parent in seen:
            raise ValueError("repeated_valuation_parent")
        seen.add(parent)
        summary = _summary(store, parent)
        folder = store.release_path(parent) / SCHEMA / TABLE
        if "checkpoint" in summary:
            if pending or summary["tables"] or folder.exists() or folder.is_symlink():
                raise ValueError("ambiguous_valuation_checkpoint")
            index = summary["checkpoint"]
            pins.append((len(records), index))
            pending.extend(store.release_lineage(index["source"]))
            if not set(pending).issubset(index["sources"]):
                raise ValueError("untracked_valuation_source")
            continue
        entries = [
            row for row in summary["tables"] if isinstance(row, dict)
            and row.get("schema") == SCHEMA and row.get("table") == TABLE
        ]
        if not entries:
            if folder.exists() or folder.is_symlink():
                raise ValueError("undeclared_valuation_layer")
            continue
        if len(entries) != 1 or entries[0].get("mode") not in (None, "snapshot", "delta"):
            raise ValueError("ambiguous_valuation_declaration")
        folders.append(folder)
        records.append(_physical(folder, summary, entries[0]))
        if entries[0].get("mode") == "snapshot":
            snapshot = True
            break

    for offset, index in pins:
        declared = index["tables"][f"{SCHEMA}.{TABLE}"]
        actual = records[offset:]
        if (not all(layer["tag"] in index["sources"] for layer in actual)
                or checkpoint_hash(declared) != checkpoint_hash(actual)):
            raise ValueError("inconsistent_valuation_checkpoint")
    return folders, snapshot


def valuation_layers(store: WarmLayerStore, tag: str) -> list[Path]:
    """Require the read order to agree with the effective chain, including old exports."""
    actual = store.table_globs(SCHEMA, TABLE, tag)
    expected, complete = _chain(store, tag)
    fallback = store.base_release_tag
    if not complete and fallback and fallback not in store.release_lineage(tag):
        extra, _ = _chain(store, fallback)
        expected.extend(folder for folder in extra if folder not in expected)
    if actual != expected:
        raise ValueError("unexpected_valuation_layers")
    return actual
