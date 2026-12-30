"""Transactional failure, dependency and duplicate-multiplicity tests for shared releases."""

import duckdb
import pytest

from app.database import shared_lake as lake
from scripts.maintenance import publish_vault as switch
from scripts.maintenance.control_archive_checks import digest
from scripts.maintenance.verify_vault import compare


def test_equal_counts_cannot_hide_different_duplicate_rows():
    with duckdb.connect() as c:
        a = "(SELECT * FROM (VALUES (1),(1),(2)) t(x))"
        b = "(SELECT * FROM (VALUES (2),(2),(1)) t(x))"
        assert compare(c, "example", a, a) == 3
        with pytest.raises(ValueError, match="row mismatch"):
            compare(c, "example", a, b)


def test_missing_binding_does_not_fall_through(tmp_path):
    folder = tmp_path / "warm/exported" / lake.vm.RAW
    (tmp_path / "shared-v3-transition.json").write_text("{}")
    with pytest.raises(ValueError, match="missing shared binding"):
        lake.binding(folder)


def test_switch_failure_reverts_every_path(tmp_path, monkeypatch):
    data = tmp_path.resolve()
    for name, path in {
        "DATA": data, "WARM": data / "warm/exported", "HOLD": data / ".retiring-v3",
        "DB": data / "db", "CANDIDATE": data / "candidate", "RECEIPT": data / "receipt",
    }.items():
        monkeypatch.setattr(switch, name, path)
    folder = switch.WARM / lake.vm.RAW
    folder.mkdir(parents=True)
    partition = folder / "month.parquet"
    manifest = folder / "manifest.json"
    alias, source = data / "alias", data / "other"
    for path in (switch.DB, switch.CANDIDATE, partition, manifest, alias, source):
        path.write_bytes(b"same" if path in (alias, source) else path.name.encode())
    before = {p: p.stat().st_ino for p in data.rglob("*") if p.is_file()}

    def fail(info, pairs):
        assert switch.DB.read_bytes() == b"candidate" and alias.samefile(source)
        assert manifest.exists() and not partition.exists()
        raise ValueError("drift")

    monkeypatch.setattr(switch, "_readback", fail)
    with pytest.raises(ValueError, match="drift"):
        switch._switch({"layers": {lake.vm.RAW: {"manifest": True, "files": {}}}},
                       [(source, alias, 4, digest(alias))])
    assert {p: p.stat().st_ino for p in data.rglob("*") if p.is_file()} == before
    assert not switch.HOLD.exists() and not switch.RECEIPT.exists()


def test_no_anonymous_suppression_without_complete_verified_batch(tmp_path, monkeypatch):
    import json

    root = tmp_path / "warm/exported"
    base = root / lake.vm.RAW
    base.mkdir(parents=True)
    child = root / "later/raw/daily_bar"
    child.mkdir(parents=True)
    part = child / "one.parquet"
    part.write_bytes(b"archived")
    manifest = child / "manifest.json"
    manifest.write_text(json.dumps({"files": [
        {"path": "later/raw/daily_bar/one.parquet", "sha256": digest(part), "size": 8},
    ]}))
    monkeypatch.setattr(lake, "_ANONYMOUS_COPIES", {"later": digest(manifest)})
    assert lake.anonymous_sources([child, base]) == [0, 1]
    (base / lake.MARKER).write_bytes(lake.marker(lake.vm.RAW))
    assert lake.anonymous_sources([child, base]) == [1]
    part.write_bytes(b"modified")
    with pytest.raises(ValueError, match="changed DuckLake dependency"):
        lake.anonymous_sources([child, base])
