"""External adoption has one physical owner, no promotion, and no data rewrite."""

import json
from contextlib import nullcontext

import duckdb
import pytest

from app.database import (
    lake_binding,
    market_history,
    parquet_registry as reg,
    raw_history,
    release_members,
)
from app.repositories.warm_layer import WarmLayerStore, partition_inventory
from scripts.maintenance import parquet_registry as job, publish_vault
from scripts.maintenance.control_archive_checks import digest


def _sources(tmp_path, monkeypatch):
    data = tmp_path.resolve()
    root = data / reg.ROOT
    root.mkdir(parents=True)
    cache = data / "hithink_dumps"
    cache.mkdir()
    warm = data / "warm/exported"
    fixture = data / "single.parquet"
    with duckdb.connect() as c:
        c.execute(f"""COPY (SELECT 1 id,'x' symbol, DATE '2026-01-01' trade_date,
                       1.0000000001::DECIMAL(24,10) AS "value")
                   TO '{fixture.as_posix()}' (FORMAT parquet, COMPRESSION uncompressed)""")
    monkeypatch.setattr(job, "DUMPS", {name: "events" for name in reg.ROTATING})
    monkeypatch.setattr(raw_history, "SOURCES", {"bars": "p1/raw/daily_bar"})
    monkeypatch.setattr(market_history, "receipt", lambda data: {
        "layers": {"bars": {"files": {"row.parquet": []}}}
    })
    monkeypatch.setattr(job, "RAW_FILES", 1)
    monkeypatch.setattr(job, "EXTERNAL_FILES", 5)
    for tag in ("p1", "p2", reg.FAILED):
        layer = warm / tag
        raw = layer / "raw/daily_bar"
        raw.mkdir(parents=True)
        row = raw / "row.parquet"
        if tag == "p2":
            row.hardlink_to(warm / "p1/raw/daily_bar/row.parquet")
        else:
            row.write_bytes(fixture.read_bytes())
        (layer / "export_summary.json").write_text(json.dumps({
            "all_ok": tag != reg.FAILED, "release_tag": tag, "tables": []
        }))
    factor = warm / "p1/factor/factor_value"
    factor.mkdir(parents=True)
    (factor / "part.parquet").write_bytes(fixture.read_bytes())
    for name in reg.ROTATING:
        (cache / name).write_bytes(fixture.read_bytes())
    (data / "backups").mkdir()
    (data / job.CONTAMINATED).write_bytes(fixture.read_bytes())
    job.anchor(data)
    with duckdb.connect() as c:
        info = job.describe(c, data)
    return data, root, info


def test_all_external_files_are_checked_in_place(tmp_path, monkeypatch):
    data, root, info = _sources(tmp_path, monkeypatch)
    tables = job.groups(data, info)
    assert info["aliases"] == {
        "warm/exported/p2/raw/daily_bar/row.parquet": "warm/exported/p1/raw/daily_bar/row.parquet"
    }
    assert set(tables) == {"blocks.factor_factor_value", "quarantine.raw_daily_bar",
                           "quarantine.industry_factor", "vendor.events"}
    before = {p: (digest(p), p.stat().st_ino) for paths in tables.values() for p in paths}
    catalog = root / "catalog.ducklake"
    with duckdb.connect() as c:
        if not c.execute("""SELECT installed FROM duckdb_extensions()
                              WHERE extension_name='ducklake'""").fetchone()[0]:
            pytest.skip("DuckLake extension not installed")
        c.execute(f"LOAD ducklake; ATTACH 'ducklake:{catalog.as_posix()}' AS vault "
                  f"(DATA_PATH '{(root / 'files').as_posix()}', DATA_INLINING_ROW_LIMIT 0)")
        job.register(c, tables)
    with duckdb.connect() as c:
        stamp, totals = job.inventory(c, root, tables, reconcile=True)
    assert stamp["snapshot"] == 1 and sum(totals.values()) == 5
    assert before == {p: (digest(p), p.stat().st_ino) for p in before}
    with duckdb.connect() as c, pytest.raises(ValueError, match="unexpected registered"):
        job.inventory(c, root, {**tables, "vendor.events": []}, reconcile=False)
    (root / "READY.json").write_text(json.dumps(dict(
        duckdb=duckdb.__version__, raw=market_history.READY, parent=release_members.READY,
        **stamp, **info,
    )))
    monkeypatch.setattr(reg, "READY", digest(root / "READY.json"))
    assert reg.active(data) == reg.READY
    store = WarmLayerStore(data / "warm")
    assert store.release_sources("p1") == ["p1"]
    assert set(store.release_dependencies("p1")) == {"p1", "p2", reg.FAILED}
    assert not store._release_is_complete(reg.FAILED)
    with pytest.raises(ValueError, match="quarantined"):
        store.release_lineage(reg.FAILED)
    for alias in (reg.FAILED.upper(), reg.FAILED + ".", "P1", "p1."):
        with pytest.raises(ValueError, match="noncanonical"):
            store.release_lineage(alias)
        with pytest.raises(ValueError, match="noncanonical"):
            lake_binding.layer_scan(data / "warm/exported" / alias / "raw/daily_bar")
    if (data / "WARM/EXPORTED").exists():
        with pytest.raises(ValueError, match="noncanonical"):
            lake_binding.layer_scan(data / "WARM/EXPORTED" / reg.FAILED.upper() / "raw/daily_bar")
    with pytest.raises(ValueError, match="quarantined"):
        reg.registered(data / "warm/exported" / reg.FAILED / "market/injected")
    extra = data / "warm/exported/p1/market/daily_bar"
    assert not store.table_globs("market", "daily_bar", "p1")
    extra.mkdir(parents=True)
    (extra / "extra.parquet").touch()
    with pytest.raises(ValueError, match="unregistered"):
        store.table_globs("market", "daily_bar", "p1")
    with pytest.raises(ValueError, match="unregistered"):
        reg.active(data)
    (extra / "extra.parquet").unlink()
    with pytest.raises(ValueError, match="quarantined"):
        lake_binding.layer_scan(data / "warm/exported" / reg.FAILED / "raw/daily_bar")
    folder = data / "warm/exported/p1/factor/factor_value"
    assert "part.parquet" in lake_binding.layer_scan(folder)
    # The download service publishes by replacement. A future cache is not this generation.
    newer = data / "new.tmp"
    newer.write_bytes(b"changed")
    newer.replace(data / "hithink_dumps" / reg.ROTATING[0])
    assert reg.active(data) == reg.READY
    with pytest.raises(ValueError, match="changed"):
        job.anchor(data)
    (folder / "extra.parquet").touch()
    with pytest.raises(ValueError, match="membership"):
        lake_binding.layer_scan(folder)
    (folder / "extra.parquet").unlink()
    alias = data / next(iter(info["aliases"]))
    raw = alias.read_bytes()
    alias.unlink()
    alias.write_bytes(raw)
    with pytest.raises(ValueError, match="detached"):
        reg.active(data)


def test_same_size_tamper_and_changed_status_are_rejected(tmp_path, monkeypatch):
    data, root, info = _sources(tmp_path, monkeypatch)
    monkeypatch.setattr(reg, "receipt", lambda data: info)
    path = data / "warm/exported/p1/factor/factor_value/part.parquet"
    path.write_bytes(b"x" * path.stat().st_size)
    with pytest.raises(ValueError, match="dependency"):
        reg.registered(path.parent)
    with pytest.raises(ValueError, match="dependency"):
        partition_inventory(path.parent)
    with pytest.raises(ValueError, match="dependency"):
        WarmLayerStore(data / "warm").table_globs("factor", "factor_value", "p1")
    (data / "warm/exported" / reg.FAILED / "export_summary.json").write_text('{"all_ok":true}')
    with duckdb.connect() as c, pytest.raises(ValueError, match="release status"):
        job.describe(c, data)


def test_later_file_schema_cannot_hide_behind_first_file(tmp_path):
    paths = [tmp_path / name for name in ("one.parquet", "two.parquet")]
    with duckdb.connect() as c:
        for path, sql in zip(paths, ("SELECT 1 id", "SELECT 1 id, 7 extra"), strict=True):
            c.execute(f"COPY ({sql}) TO '{path.as_posix()}' (FORMAT parquet)")
        c.execute("ATTACH ':memory:' AS vault; CREATE TABLE vault.main.probe AS "
                  "SELECT 1 id UNION ALL SELECT 1")
        with pytest.raises(ValueError, match="schema"):
            job._equivalent(c, "main.probe", paths)


def test_failed_registry_readback_restores_candidate(tmp_path, monkeypatch):
    data = tmp_path.resolve()
    root = data / reg.ROOT
    root.mkdir(parents=True)
    for name, path in dict(DATA=data, ROOT=root, CANDIDATE=root / "candidate.json",
                           HOLD=data / reg.HOLD, RECEIPT=data / reg.RECEIPT).items():
        monkeypatch.setattr(job, name, path)
    monkeypatch.setattr(publish_vault, "DATA", data)
    monkeypatch.setattr(job.gen, "publish_lock", lambda *a: nullcontext())
    monkeypatch.setattr(job.gen, "idle", lambda: None)
    monkeypatch.setattr(job, "_verify", lambda path: {})
    job.CANDIDATE.write_text("staged")

    def fail(_):
        assert job.HOLD.exists() and (root / "READY.json").exists()
        raise ValueError("readback failed")

    monkeypatch.setattr(job.gen, "source", fail)
    with pytest.raises(ValueError, match="readback"):
        job.publish(reg.READY, 0)
    assert job.CANDIDATE.read_text() == "staged"
    assert not (root / "READY.json").exists() and not job.HOLD.exists()
    assert not job.RECEIPT.exists()
