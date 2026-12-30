"""Membership equality, retained identities, and interrupted historical switches."""

import json

import duckdb
import pytest

from app.database import (
    lake_binding,
    market_history,
    release_members as rm,
    sealed_lake as seal,
    shared_lake,
)
from app.repositories.warm_layer import WarmLayerStore
from app.utils.duckdb_write_lock import assert_stable
from scripts.maintenance import publish_vault, release_members as job
from scripts.maintenance.control_archive_checks import digest


def test_historical_membership_excludes_later_values_and_keeps_anonymous_rows():
    with duckdb.connect() as c:
        c.execute("""
            CREATE TABLE raw AS FROM (VALUES (NULL),(NULL),(11275687),(11275688)) t(id);
            CREATE TABLE prices AS
            SELECT 'A' symbol, 'old' factor_name, d::date trade_date, 1::DECIMAL(24,10) AS "value"
            FROM range(DATE '2026-01-01',DATE '2026-01-05',INTERVAL 1 DAY) AS t(d);
            CREATE TABLE bounds AS SELECT 'A' symbol, 'old' factor_name,
                   DATE '2026-01-02' first_day, DATE '2026-01-03' last_day;
            CREATE TABLE correction AS SELECT symbol, factor_name, trade_date,
                   1.0000000001::DECIMAL(24,10) AS "value" FROM prices WHERE day(trade_date)=2;
            CREATE TABLE attrs AS SELECT 'v1-qfq' factor_version,NULL::BIGINT run_id,
                   TIMESTAMPTZ '2026-10-22 05:00:00+08' updated_at,
                   TIMESTAMPTZ '2026-10-22 04:00:00+08' created_at
        """)
        raw = rm.select_rows(rm.RAW, "raw", {})
        assert c.execute(f"SELECT count(*), max(id), count(id) FROM {raw}").fetchone() == (
            3, 11275687, 1,
        )
        tables = dict(ic_bounds="bounds", ic_exception="correction", ic_attributes="attrs")
        factors = rm.select_rows(rm.IC, "prices", tables)
        assert c.execute(f"""SELECT day(trade_date),value::VARCHAR,factor_version,run_id,
                      epoch_us(updated_at)-epoch_us(created_at) FROM {factors}
                      ORDER BY trade_date""").fetchall() == [
            (2, "1.0000000001", "v1-qfq", None, 3600_000_000),
            (3, "1.0000000000", "v1-qfq", None, 3600_000_000),
        ]
        assert rm.select_rows(rm.ADJUSTMENT, "prices", {}) == "prices"
        assert rm.select_rows(rm.FACTOR, "prices", {}) == "prices"
        with pytest.raises(ValueError):
            rm.select_rows("latest", "prices", {})


def _fixture(tmp_path, monkeypatch):
    data = tmp_path.resolve()
    root = data / "warm/exported"
    monkeypatch.setattr(publish_vault, "DATA", data)
    for name, path in dict(DATA=data, WARM=root, HOLD=data / rm.HOLD,
                           RECEIPT=data / rm.RECEIPT).items():
        monkeypatch.setattr(job, name, path)
    for key in (*rm.DONORS, *rm.DONORS.values()):
        folder = root / key
        folder.mkdir(parents=True)
        (folder.parents[1] / "export_summary.json").write_text('{"all_ok":true,"tables":[]}')
        (folder / "one.parquet").write_bytes(key.encode())
    raw = root / rm.RAW
    link = raw / "shared.parquet"
    donor = root / rm.DONORS[rm.RAW] / link.name
    donor.write_bytes(b"shared")
    link.hardlink_to(donor)
    manifest = raw / "manifest.json"
    manifest.write_text(json.dumps({"files": [
        dict(path=rm.RAW + "/" + k, size=n, sha256=h) for k, (n, h) in job.files(raw).items()
    ]}))
    monkeypatch.setitem(shared_lake._ANONYMOUS_COPIES, rm.EARLY, digest(manifest))

    def describe(key):
        folder = root / key
        files = job.files(folder)
        return dict(files=files, manifest=files.pop("manifest.json", None), layer={},
                    summary=digest(folder.parents[1] / "export_summary.json"))

    info = dict(parent=market_history.READY, snapshot=1,
                sources={k: describe(k) for k in rm.DONORS.values()},
                layers={k: describe(k) for k in rm.DONORS})
    tables = dict(ic_bounds="bounds", ic_exception="correction", ic_attributes="attrs")
    monkeypatch.setattr(seal, "read", lambda *args: info)
    monkeypatch.setattr(seal, "scans", lambda *args: tables)
    for key, item in info["layers"].items():
        item["projection"] = seal.fingerprint(rm.projection(data, info, key))
        item["linked"] = job.check_links(key, root / key, item["files"])
    return data, root, info


def test_immutable_donors_preserve_lineage_and_original_manifests(tmp_path, monkeypatch):
    data, root, info = _fixture(tmp_path, monkeypatch)
    store = WarmLayerStore(data / "warm")
    assert rm.active(data) is None
    monkeypatch.setattr(job, "_readback", lambda info: rm.active(data))
    result = job._switch(info)
    assert result["bytes"] == sum(len(k) for k in rm.DONORS)
    assert result["partitions"] == 5
    assert rm.active(data) == rm.READY
    assert not job.HOLD.exists()
    assert store.release_sources(rm.EARLY) == [rm.EARLY]
    assert rm.LATER in store.release_dependencies(rm.EARLY)
    assert store.release_sources("20261022-181648") == ["20261022-181648"]
    assert "20261022-ic2y" in store.release_dependencies("20261022-181648")
    assert "ic_attributes" not in lake_binding.layer_scan(root / rm.RAW)
    assert "correction" in lake_binding.layer_scan(root / rm.IC)
    raw = root / rm.RAW
    assert shared_lake.logical_files(raw) == info["layers"][rm.RAW]["files"]
    assert shared_lake.anonymous_sources([raw]) == [0]
    base = root / shared_lake.vm.RAW
    base.mkdir(parents=True)
    (base / shared_lake.MARKER).touch()
    assert shared_lake.anonymous_sources([base, raw]) == [0]
    with monkeypatch.context() as m:
        m.setitem(info["layers"][rm.RAW], "projection", "bad")
        with pytest.raises(ValueError, match="projection"):
            shared_lake.anonymous_sources([base, raw])
    with monkeypatch.context() as m:
        m.setitem(info["layers"][rm.RAW]["files"], "one.parquet", [1, "bad"])
        with pytest.raises(ValueError, match="membership"):
            shared_lake.anonymous_sources([base, raw])
    (root / rm.IC / "unexpected.parquet").touch()
    with pytest.raises(ValueError, match="membership"):
        rm.active(data)
    (root / rm.DONORS[rm.RAW] / "shared.parquet").write_bytes(b"change")
    with pytest.raises(ValueError, match="dependency"):
        shared_lake.binding(raw)
    (raw / rm.MARKER).unlink()
    with pytest.raises(ValueError, match="missing"):
        shared_lake.binding(raw)


def test_readback_failure_restores_all_names_links_and_manifests(tmp_path, monkeypatch):
    data, root, info = _fixture(tmp_path, monkeypatch)
    before = job.files(root)

    def fail(_):
        assert rm.active(data) == rm.READY
        with pytest.raises(RuntimeError, match="switch"):
            assert_stable(data)
        raise ValueError("readback interrupted")

    monkeypatch.setattr(job, "_readback", fail)
    with pytest.raises(ValueError, match="interrupted"):
        job._switch(info)
    assert job.files(root) == before
    assert rm.active(data) is None
    assert not job.HOLD.exists() and not job.RECEIPT.exists()
    assert (root / rm.RAW / "shared.parquet").samefile(root / rm.DONORS[rm.RAW] / "shared.parquet")
    job.HOLD.mkdir()
    with pytest.raises(ValueError, match="missing"):
        shared_lake.binding(root / rm.IC)
    with pytest.raises(FileExistsError):
        job._switch(info)


def test_unknown_link_or_wrong_receipt_stops_before_retirement(tmp_path, monkeypatch):
    _, root, info = _fixture(tmp_path, monkeypatch)
    (root / "unknown").hardlink_to(root / rm.IC / "one.parquet")
    with pytest.raises(ValueError, match="hard link"):
        job.check_links(rm.IC, root / rm.IC, info["layers"][rm.IC]["files"])
    with pytest.raises(ValueError, match="unapproved"):
        job.publish("arbitrary", 0)


def test_interruption_after_receipt_blocks_writes_and_keeps_approved_views(tmp_path, monkeypatch):
    data, root, info = _fixture(tmp_path, monkeypatch)
    before = job.files(root / rm.DONORS[rm.RAW])
    original = job._held

    def interrupt(held, key, item):
        original(held, key, item)
        if job.RECEIPT.is_file():
            raise RuntimeError("simulated interruption")

    monkeypatch.setattr(job, "_readback", lambda _: rm.active(data))
    monkeypatch.setattr(job, "_held", interrupt)
    with pytest.raises(RuntimeError, match="simulated"):
        job._switch(info)
    assert job.HOLD.is_dir() and rm.active(data) == rm.READY
    assert json.loads(job.RECEIPT.read_bytes())["ready"] == rm.READY
    assert job.files(root / rm.DONORS[rm.RAW]) == before
    with pytest.raises(RuntimeError, match="switch"):
        assert_stable(data)
    with pytest.raises(FileExistsError):
        job._switch(info)
