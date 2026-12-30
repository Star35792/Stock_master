"""Exact historical memberships, retention, interrupted switches and failure injection."""

import json

import duckdb
import pytest

from app.database import legacy_layers as old, sealed_lake as seal, shared_lake, version_members
from app.repositories.warm_layer import WarmLayerStore
from scripts.maintenance import legacy_layers as publish, publish_vault
from scripts.maintenance.control_archive_checks import digest


def _store(root):
    store = WarmLayerStore(root / "warm")
    for key in (old.RAW, old.FACTOR, old.EXTENDED, version_members.RAW):
        tag = key.split("/")[0]
        path = root / "warm/exported" / tag
        path.mkdir(parents=True)
        payload = {"all_ok": True, "tables": []}
        if key == old.FACTOR:
            payload["base_release_tag"] = old.RAW.split("/")[0]
        (path / "export_summary.json").write_text(json.dumps(payload))
    return store


@pytest.mark.parametrize("signal", [".retiring-v4b", "shared-v4b-transition.json"])
def test_missing_published_or_interrupted_layer_never_inherits(tmp_path, signal):
    store = _store(tmp_path)
    (tmp_path / signal).touch()
    with pytest.raises(ValueError, match="missing historical"):
        store.table_globs("factor", "factor_value", old.FACTOR.split("/")[0])
    with pytest.raises(ValueError, match="missing historical"):
        old.active(tmp_path)


def test_donors_are_not_input_releases(tmp_path, monkeypatch):
    store = _store(tmp_path)
    tag = old.FACTOR.split("/")[0]
    monkeypatch.setattr(shared_lake, "binding", lambda path: True)
    assert store.release_sources(tag) == [tag, old.RAW.split("/")[0]]
    assert set(store.release_dependencies(tag)) == {
        k.split("/")[0] for k in (old.RAW, old.FACTOR, old.EXTENDED, version_members.RAW)
    }


def test_immutable_parent_manifest_and_members(tmp_path, monkeypatch):
    _store(tmp_path)
    root = tmp_path / "warm/exported"
    layer = root / old.FACTOR
    donor = root / old.EXTENDED
    layer.mkdir(parents=True)
    donor.mkdir(parents=True)
    (layer / old.MARKER).write_bytes(old.marker(old.FACTOR))
    physical = donor / "one.parquet"
    physical.write_bytes(b"fixed")

    def describe(folder, files):
        return dict(summary=digest(folder.parents[1] / "export_summary.json"),
                    files=files, manifest=None, layer={})

    desc = describe(layer, {"original.parquet": [3, "old"]})
    source = describe(donor, {physical.name: [5, digest(physical)]})
    info = dict(parent=shared_lake.READY, layers={old.FACTOR: desc},
                sources={old.EXTENDED: source})
    monkeypatch.setattr(seal, "read", lambda root, ready: info)
    monkeypatch.setattr(seal, "scans", lambda root, info: {"factor_members": "members"})
    desc["projection"] = seal.fingerprint(old.projection(tmp_path, info, old.FACTOR))
    assert shared_lake.logical_files(layer) == desc["files"]
    with monkeypatch.context() as m:
        m.setattr(shared_lake, "READY", "changed")
        with pytest.raises(ValueError, match="parent"):
            shared_lake.logical_files(layer)
    physical.write_bytes(b"replacement")
    with pytest.raises(ValueError, match="dependency"):
        shared_lake.logical_files(layer)
    physical.unlink()
    with pytest.raises(ValueError, match="membership"):
        shared_lake.logical_files(layer)


def test_failed_publication_restores_manifest_and_all_partitions(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    _store(root)
    monkeypatch.setattr(publish_vault, "DATA", root)
    for name, path in (("DATA", root), ("WARM", root / "warm/exported"),
                       ("HOLD", root / ".retiring-v4b"), ("RECEIPT", root / "record")):
        monkeypatch.setattr(publish, name, path)
    layers = {}
    for key in old.DEPENDENCIES:
        folder = publish.WARM / key
        folder.mkdir(parents=True)
        (folder / "part.parquet").write_bytes(key.encode())
        if key == old.RAW:
            (folder / "manifest.json").write_bytes(b"manifest")
        layers[key] = dict(manifest=key == old.RAW, files={})

    def files():
        return {p: (p.stat().st_ino, digest(p)) for p in root.rglob("*") if p.is_file()}

    def interrupt(info):
        assert all((publish.WARM / k / old.MARKER).is_file() for k in info["layers"])
        assert (publish.WARM / old.RAW / "manifest.json").is_file()
        raise ValueError("readback")

    before = files()
    monkeypatch.setattr(publish, "_readback", interrupt)
    with pytest.raises(ValueError, match="readback"):
        publish._switch({"layers": layers})
    assert files() == before
    assert not publish.HOLD.exists() and not publish.RECEIPT.exists()


def test_both_vendor_formats_are_exact_bytes():
    with duckdb.connect() as c:
        rows = c.execute(f"""
            SELECT {old._payload()}::VARCHAR
            FROM (VALUES (5619), (29), (5623)) t(batch_id),
                (SELECT DATE '1970-01-02' trade_date, 'SYM' symbol,
                10.0000 AS "open", 11.1000 AS high, 9.2000 AS low,
                10.0123 AS "close", 1510.0000 AS amount, 150.0000 AS volume) m
            ORDER BY t.batch_id
        """).fetchall()
    spaced = ('{"close_price": 10.0123, "date_ms": 57600000, "high_price": 11.1, '
              '"low_price": 9.2, "open_price": 10, "turnover": 1510, "volume": 150}')
    compact = ('{"thscode":"SYM","currency":"CNY","interval":"1d","adjusted":"none",'
               '"date_ms":57600000,"open_price":10.0,"high_price":11.1,"low_price":9.2,'
               '"close_price":10.0123,"volume":150.0,"turnover":1510.0}')
    assert rows == [(compact,), (spaced,), (compact,)]
