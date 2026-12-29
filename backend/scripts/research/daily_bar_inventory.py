"""Check the resolved market.daily_bar inventory without opening paths from a manifest."""

import json
from pathlib import Path

from app.repositories.warm_layer import WarmLayerStore, partition_inventory


def manifest_inventory(folder: Path, schema: str, table: str) -> dict:
    """Compare relative file names and sizes. This is not a content hash audit."""
    manifest = folder / "manifest.json"
    if folder.resolve() != folder or manifest.resolve() != manifest:
        raise ValueError(f"external_{table}_inventory")
    payload = json.loads(manifest.read_text("utf-8"))
    if (not isinstance(payload, dict) or payload.get("schema") != schema
            or payload.get("table") != table or not isinstance(payload.get("files"), list)):
        raise ValueError(f"invalid_{table}_manifest")
    expected = {}
    for item in payload["files"]:
        key = item.get("path") if isinstance(item, dict) else None
        parts = key.replace("\\", "/").split("/") if isinstance(key, str) else []
        # Some combined releases retain the exporter tag as the first component.
        if (len(parts) < 4 or parts[1:3] != [schema, table]
                or any(p in ("", ".", "..") for p in parts)):
            raise ValueError(f"invalid_{table}_entry")
        name = "/".join(parts[3:])
        if name in expected or type(item.get("size")) is not int or item["size"] <= 0:
            raise ValueError(f"invalid_{table}_file")
        expected[name] = item["size"]
    observed = partition_inventory(folder)
    if not observed or observed != sorted(expected.items()):
        raise ValueError(f"incomplete_{table}_inventory")
    if any((folder / name).resolve() != folder / name for name, _ in observed):
        raise ValueError(f"external_{table}_partition")
    return payload


def daily_bar_layers(store: WarmLayerStore, tag: str) -> list[Path]:
    """Check declarations even when a whole legacy delta directory has vanished.

    table_globs validates checkpoint inventories and supplies the read order.
    Ordinary layers must be declared, with an intact per-table file inventory.
    Never fall through to an older snapshot on a failed check.
    """
    folders = store.table_globs("market", "daily_bar", tag)
    chain = list(store.release_lineage(tag))
    if store.base_release_tag and store.base_release_tag not in chain:
        chain.append(store.base_release_tag)
    expected = []
    for parent in chain:
        path = store.release_path(parent)
        summary = json.loads((path / "export_summary.json").read_text("utf-8"))
        if not isinstance(summary, dict) or not isinstance(summary.get("tables"), list):
            raise ValueError("invalid_release_declarations")
        if "checkpoint" in summary:
            # table_globs already checked physical paths, the inventory hashes,
            # source summaries and the order of this checkpoint.
            layers = summary["checkpoint"]["tables"]["market.daily_bar"]
            for layer in layers:
                folder = store.release_path(layer["tag"]) / "market" / "daily_bar"
                if folder not in expected:
                    expected.append(folder)
            if layers and store.table_mode_for(
                layers[-1]["tag"], "market", "daily_bar",
            ) == "snapshot":
                break
            continue
        entries = [
            item for item in summary["tables"] if isinstance(item, dict)
            and item.get("schema") == "market" and item.get("table") == "daily_bar"
        ]
        if not entries:
            continue
        if len(entries) != 1 or entries[0].get("mode") not in (None, "delta", "snapshot"):
            raise ValueError("ambiguous_daily_bar_declaration")
        folder = path / "market" / "daily_bar"
        if folder not in expected:
            manifest_inventory(folder, "market", "daily_bar")
            expected.append(folder)
        if entries[0].get("mode") == "snapshot":
            break
    if not expected or expected != folders:
        raise ValueError("unexpected_daily_bar_layers")
    return folders
