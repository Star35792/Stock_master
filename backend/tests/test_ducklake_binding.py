from pathlib import Path

import duckdb
import pytest

from app.database import lake_binding as lake
from scripts.maintenance import share_ducklake as migration


def test_members_exclude_quarantined_and_unbound_runs():
    with duckdb.connect() as con:
        result = con.sql(f"""
            SELECT run_id FROM (SELECT * FROM unnest([
                390,391,462,1249,1250,1323,1414,NULL,1415
            ]) AS t(run_id) CROSS JOIN (VALUES (DATE '2026-09-29'),
                (DATE '2026-09-30'), (DATE '2026-12-21'), (DATE '2026-12-22')) d(trade_date))
            WHERE {lake.MEMBERS}
        """).fetchall()
        assert result == [(1415,), (1415,)]


def test_price_publication_and_changed_files(tmp_path, monkeypatch):
    active = tmp_path / "warm/curated/prices_qfq"
    active.mkdir(parents=True)
    flag = active / lake.MARKER
    flag.write_bytes(lake.marker(lake.QFQ))
    file = tmp_path / "immutable.parquet"
    file.write_bytes(b"frozen")
    expected = migration.digest(file)

    def files(data, table):
        assert data == tmp_path and table == lake.QFQ
        lake.verify(file, expected)
        return [file.as_posix()]

    monkeypatch.setattr(lake, "files", files)
    assert lake.qfq_files(active) == [file.as_posix()]
    local = active / "extra.parquet"
    local.touch()
    with pytest.raises(ValueError, match="mixed"):
        lake.qfq_files(active)
    local.unlink()
    previous = active.with_name(".prices_qfq.replacing-123")
    active.rename(previous)
    assert lake.qfq_files(lake.published_prices(active)) == [file.as_posix()]
    active.mkdir()
    assert lake.qfq_files(lake.published_prices(active)) == (active / "**/*.parquet").as_posix()
    file.write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        lake.qfq_files(previous)


def test_reject_catalog_wal(tmp_path):
    root = tmp_path / lake.GENERATION
    root.mkdir(parents=True)
    (root / "catalog.ducklake.wal").touch()
    with pytest.raises(ValueError, match="WAL"):
        lake.receipt(tmp_path)


def test_failed_publication_restores_original_names(tmp_path, monkeypatch):
    old = tmp_path / "stock_master.duckdb"
    new = tmp_path / "candidate"
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    prices = tmp_path / "prices_qfq"
    factors = tmp_path / "factor_value"
    control = tmp_path / "control_parquet"
    for path in (prices, factors, control):
        path.mkdir()
        (path / "one.parquet").write_bytes(path.name.encode())
    (factors / "manifest.json").write_bytes(b"evidence")
    for name, path in dict(DATA=tmp_path, DB=old, CANDIDATE=new, QDIR=prices, FDIR=factors).items():
        monkeypatch.setattr(migration, name, path)
    state = iter([{}, {"different": True}])
    monkeypatch.setattr(migration, "_locked_inventory", lambda: next(state))
    monkeypatch.setattr(migration, "_original_files", lambda _: dict.fromkeys(
        [prices, factors, control], {}
    ))
    monkeypatch.setattr(migration.migration, "verify_ready", lambda: {})

    def inventory():
        return {p.relative_to(tmp_path): p.read_bytes()
                for p in Path(tmp_path).rglob("*") if p.is_file()}

    prior = inventory()
    key = migration.digest(new)
    with pytest.raises(ValueError, match="inventory mismatch"):
        migration.publish_verified({"candidate": key}, {}, key)
    assert inventory() == prior
    assert not (tmp_path / ".retiring-131").exists()
