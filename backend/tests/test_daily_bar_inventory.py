"""An incomplete delta must not quietly turn into its parent snapshot."""

import json
from hashlib import sha256

import pytest

from app.repositories.warm_layer import WARM_TABLES, WarmLayerStore, checkpoint_hash
from scripts.research import index_range_strength as index
from scripts.research.daily_bar_inventory import daily_bar_layers


def _write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def _layer(store, tag, mode=None, base=None, *, present=True):
    root = store.release_path(tag)
    root.mkdir(parents=True)
    item = dict(schema="market", table="daily_bar")
    if mode:
        item["mode"] = mode
    _write(root / "export_summary.json", dict(
        release_tag=tag, all_ok=True, tables=[item], base_release_tag=base,
    ))
    folder = root / "market" / "daily_bar"
    if present:
        folder.mkdir(parents=True)
        (folder / "a.parquet").write_bytes(b"a")
        _write(folder / "manifest.json", dict(
            schema="market", table="daily_bar",
            files=[dict(path="old/market/daily_bar/a.parquet", size=1)],
        ))
    return folder


@pytest.fixture
def layers(tmp_path):
    store = WarmLayerStore(tmp_path)
    base = _layer(store, "base", "snapshot")
    delta = _layer(store, "new", "delta", "base")
    return store, delta, base


def test_layers_follow_snapshot_cutoff_and_ignore_old_exporter_tag(layers):
    store, delta, base = layers
    assert daily_bar_layers(store, "new") == [delta, base]
    current = _layer(store, "current", "snapshot", "new")
    (delta / "a.parquet").write_bytes(b"length changed")
    assert daily_bar_layers(store, "current") == [current]
    with pytest.raises(ValueError, match="incomplete_daily_bar_inventory"):
        daily_bar_layers(store, "new")


@pytest.mark.parametrize("damage", ["missing", "extra", "name", "size", "ambiguous", "escape"])
def test_new_delta_inventory_must_be_complete(layers, damage):
    store, delta, _ = layers
    file = delta / "manifest.json"
    payload = json.loads(file.read_text("utf-8"))
    item, = payload["files"]
    if damage == "missing":
        payload["files"].append(dict(path="new/market/daily_bar/b.parquet", size=4))
    elif damage == "extra":
        (delta / "extra.parquet").write_bytes(b"1")
    elif damage == "name":
        item["path"] = "old/market/daily_bar/different.parquet"
    elif damage == "size":
        item["size"] = True
    elif damage == "ambiguous":
        payload["files"].append(item)
    else:
        item["path"] = "old/market/daily_bar/../a.parquet"
    _write(file, payload)
    with pytest.raises(ValueError):
        daily_bar_layers(store, "new")


def test_whole_legacy_directory_missing_stops_before_opening_main(layers, monkeypatch, capsys):
    store, _, _ = layers
    _layer(store, "legacy", base="new", present=False)
    monkeypatch.setattr(index, "WarmLayerStore", lambda: store)
    monkeypatch.setattr(index, "checked_release", lambda *args: "legacy")
    monkeypatch.setattr(index.duckdb, "connect", lambda *a, **kw: pytest.fail("unexpected read"))
    assert index.main(["--as-of", "2025-12-01"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["reason"] == "invalid_daily_bar_inventory" and not report["results"]


def test_bad_summary_returns_a_safe_reason_before_opening_main(layers, monkeypatch, capsys):
    store, _, _ = layers
    _write(store.release_path("new") / "export_summary.json", dict(
        release_tag="new", all_ok=True, tables=None, base_release_tag="base",
    ))
    monkeypatch.setattr(index, "WarmLayerStore", lambda: store)
    monkeypatch.setattr(index.duckdb, "connect", lambda *a, **kw: pytest.fail("unexpected read"))
    assert index.main(["--as-of", "2025-12-01", "--release-tag", "new"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "invalid_daily_bar_inventory"


def test_checkpoint_uses_existing_inventory_hash_and_blocks_changes(layers):
    store, _, base = layers
    root = store.release_path("pinned")
    root.mkdir()
    source = (store.release_path("base") / "export_summary.json").read_bytes()
    tables = {f"{s}.{t}": [] for s, t in WARM_TABLES}
    tables["market.daily_bar"] = [
        dict(tag="base", inventory=checkpoint_hash([("a.parquet", 1)])),
    ]
    checkpoint = dict(version=1, source="base", sources={"base": sha256(source).hexdigest()},
                      tables=tables)
    _write(root / "export_summary.json", dict(
        release_tag="pinned", base_release_tag="base", tables=[], all_ok=True,
        checkpoint=checkpoint, checkpoint_sha256=checkpoint_hash(checkpoint),
    ))
    assert daily_bar_layers(store, "pinned") == [base]
    (base / "a.parquet").write_bytes(b"aa")
    with pytest.raises(ValueError, match="changed checkpoint partitions"):
        daily_bar_layers(store, "pinned")
