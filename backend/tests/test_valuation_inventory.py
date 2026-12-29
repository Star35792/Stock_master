"""The research reader can consume only the exact layers the publisher declared."""

import json
from datetime import date
from hashlib import sha256
from pathlib import Path

import duckdb
import pytest

from app.repositories.warm_layer import WARM_TABLES, WarmLayerStore, checkpoint_hash
from scripts.maintenance.checkpoint_warm_layer import _layer as describe_layer
from scripts.research import stock_path_snapshot as stock
from scripts.research.valuation_inventory import valuation_layers

ENTRY = dict(schema="research", table="valuation_history", row_count=1,
             min_date="2025-03-03", max_date="2025-03-03")


def _write(path, content):
    path.write_text(json.dumps(content), encoding="utf-8")


def _layer(store, tag, entries, *, parent=None, files=True):
    root = store.release_path(tag)
    root.mkdir(parents=True, exist_ok=True)
    _write(root / "export_summary.json", dict(
        release_tag=tag, all_ok=True, tables=entries, base_release_tag=parent,
    ))
    folder = root / "research" / "valuation_history"
    if files and not folder.exists():
        folder.mkdir(parents=True)
        with duckdb.connect(":memory:") as db:
            db.execute("COPY (SELECT DATE '2025-03-03' AS trade_date) TO ? (FORMAT PARQUET)",
                       [str(folder / "data_0.parquet")])
    return folder


def test_an_unannounced_newer_table_must_never_mask_a_published_parent(tmp_path, monkeypatch):
    store = WarmLayerStore(tmp_path)
    base = _layer(store, "base", [ENTRY])
    newer = _layer(store, "new", [dict(schema="market", table="daily_bar")], parent="base")
    assert store.table_globs("research", "valuation_history", "new") == [newer, base]
    monkeypatch.setattr(stock, "WarmLayerStore", lambda: store)
    monkeypatch.setattr(stock, "checked_release", lambda *args: "new")
    monkeypatch.setattr(stock, "daily_bar_layers", lambda *args: ["available"])
    monkeypatch.setattr(stock.duckdb, "connect", lambda *a, **kw: pytest.fail("unexpected read"))
    for review in (False, True):
        with pytest.raises(stock.InputIssue, match="invalid_valuation_inventory"):
            stock.read(date(2025, 3, 3), ["000001.SZ"], "new", review_archived_shares=review)


def test_empty_gap_legacy_delta_snapshot_and_reader_order(tmp_path, monkeypatch):
    store = WarmLayerStore(tmp_path)
    _layer(store, "absent", [], files=False)
    assert valuation_layers(store, "absent") == []
    base = _layer(store, "base", [ENTRY])
    delta = _layer(store, "new", [dict(ENTRY, mode="delta")], parent="base")
    assert valuation_layers(store, "new") == [delta, base]
    latest = _layer(store, "snap", [dict(ENTRY, mode="snapshot")], parent="new")
    assert valuation_layers(store, "snap") == [latest]
    monkeypatch.setattr(store, "table_globs", lambda *args: [base, delta])
    with pytest.raises(ValueError, match="unexpected_valuation_layers"):
        valuation_layers(store, "new")


def test_legacy_export_requires_unique_declaration_and_exact_day_counts(tmp_path):
    store = WarmLayerStore(tmp_path)
    for declarations, error in (
        ([ENTRY, ENTRY], "ambiguous_valuation_declaration"),
        ([dict(ENTRY, mode="other")], "ambiguous_valuation_declaration"),
        ([dict(ENTRY, row_count=True)], "inconsistent_valuation_counts_or_dates"),
        ([dict(ENTRY, row_count=2)], "inconsistent_valuation_counts_or_dates"),
        ([dict(ENTRY, min_date="2025-01-01")], "inconsistent_valuation_counts_or_dates"),
        ([dict(ENTRY, max_date="2025-12-31")], "inconsistent_valuation_counts_or_dates"),
        ([dict(ENTRY, manifest="manifest.json")], "missing_valuation_manifest"),
    ):
        _layer(store, "base", declarations)
        with pytest.raises(ValueError, match=error):
            valuation_layers(store, "base")
    folder = _layer(store, "base", [ENTRY])
    (folder / "extra.parquet").write_bytes(b"extra")
    with pytest.raises(ValueError, match="unexpected_legacy_valuation_files"):
        valuation_layers(store, "base")


def test_external_source_summary_folder_and_file_cannot_enter_a_layer(tmp_path, monkeypatch):
    store = WarmLayerStore(tmp_path)
    folder = _layer(store, "base", [ENTRY])
    resolve = Path.resolve

    def external(path, *args, **kwargs):
        return tmp_path / "outside" if path == target else resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", external)
    for target in (folder.parents[1] / "export_summary.json", folder, folder / "data_0.parquet"):
        assert target.resolve() == tmp_path / "outside"
        with pytest.raises(ValueError, match="external_valuation|invalid_valuation_partition"):
            valuation_layers(store, "base")


def test_manifest_is_bound_to_the_right_table_and_each_file_size(tmp_path):
    store = WarmLayerStore(tmp_path)
    folder = _layer(store, "base", [ENTRY])
    file = folder / "data_0.parquet"
    entry = dict(path="origin/research/valuation_history/data_0.parquet", size=file.stat().st_size,
                 sha256=sha256(file.read_bytes()).hexdigest())
    manifest = dict(ENTRY, files=[entry])
    _write(folder / "manifest.json", manifest)
    assert valuation_layers(store, "base") == [folder]
    for change in (dict(row_count=2), dict(max_date="2025-09-09"), dict(min_date="2024-09-09")):
        _layer(store, "base", [dict(ENTRY, **change)])
        with pytest.raises(ValueError, match="inconsistent_valuation_counts_or_dates"):
            valuation_layers(store, "base")
        _layer(store, "base", [ENTRY])
        _write(folder / "manifest.json", dict(manifest, **change))
        with pytest.raises(ValueError, match="inconsistent_valuation_counts_or_dates"):
            valuation_layers(store, "base")
        _write(folder / "manifest.json", manifest)
    _write(folder / "manifest.json", dict(manifest, files=[dict(entry, sha256="0"*64)]))
    with pytest.raises(ValueError, match="partition mismatch"):
        valuation_layers(store, "base")
    _write(folder / "manifest.json", dict(manifest, table="another"))
    with pytest.raises(ValueError, match="invalid_valuation_history_manifest"):
        valuation_layers(store, "base")
    entry["size"] += 1
    _write(folder / "manifest.json", manifest)
    with pytest.raises(ValueError, match="incomplete_valuation_history_inventory"):
        valuation_layers(store, "base")


def test_checkpoint_must_reproduce_the_original_order_digests_and_all_declared_layers(tmp_path):
    store = WarmLayerStore(tmp_path)
    root = store.release_path("pin")
    root.mkdir(parents=True)
    base = _layer(store, "base", [ENTRY])
    delta = _layer(store, "new", [dict(ENTRY, mode="delta")], parent="base")
    sources = {}
    tables = {f"{s}.{t}": [] for s, t in WARM_TABLES}
    with duckdb.connect(":memory:") as db:
        old, new = [describe_layer(db, p, {"tables": [ENTRY]}) for p in (base, delta)]

    def pin(layers):
        for tag in ("new", "base"):
            source = (store.release_path(tag) / "export_summary.json").read_bytes()
            sources[tag] = sha256(source).hexdigest()
        tables["research.valuation_history"] = layers
        checkpoint = dict(version=1, source="new", sources=sources, tables=tables)
        _write(root / "export_summary.json", dict(
            release_tag="pin", base_release_tag="new", tables=[], all_ok=True,
            checkpoint=checkpoint, checkpoint_sha256=checkpoint_hash(checkpoint),
        ))

    pin([new, old])
    assert valuation_layers(store, "pin") == [delta, base]
    for layers in ([old, new], [old], [], [new, old, old], [dict(new, physical_rows=2), old],
                   [dict(new, content_sha256="0"*64), old]):
        pin(layers)
        with pytest.raises(ValueError, match="inconsistent_valuation_checkpoint"):
            valuation_layers(store, "pin")
    _layer(store, "base", [])
    pin([new, old])
    with pytest.raises(ValueError, match="undeclared_valuation_layer"):
        valuation_layers(store, "pin")
