import os
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import pytest

from app.utils.duckdb_write_lock import DuckDbWriteLockTimeout, duckdb_write_lock
from scripts.maintenance import cleanup_duckdb_spill as spill

pytestmark = pytest.mark.skipif(os.name != "nt", reason="uses Windows file sharing locks")


@pytest.fixture
def workspace(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as scratch:
        database = Path(scratch) / "stock_master.duckdb"
        with duckdb.connect(str(database), config={"temp_directory": ""}) as connection:
            connection.execute("CREATE TABLE retained AS SELECT 1 AS id")
        temporary = database.with_suffix(".duckdb.tmp")
        temporary.mkdir()
        (temporary / "duckdb_temp_block-4611686018427399267.block").write_bytes(b"block")
        (temporary / "duckdb_temp_storage_DEFAULT-0.tmp").write_bytes(b"spill")
        yield database, temporary


def test_preview_and_apply_preserve_database_and_sidecars(workspace, capsys):
    database, temporary = workspace
    before = database.read_bytes()
    wal = database.with_suffix(".duckdb.wal")
    wal.write_bytes(b"recovery evidence")
    warm = database.parent / "warm.parquet"
    warm.write_bytes(b"historical evidence")

    spill.cleanup(database, apply=False)
    assert len(list(temporary.iterdir())) == 2
    assert not (database.parent / "duckdb_write.lock.guard").exists()
    assert "SHA-256" in capsys.readouterr().out

    spill.cleanup(database, apply=True)
    spill.cleanup(database, apply=True)
    assert not list(temporary.iterdir())
    assert database.read_bytes() == before
    assert wal.read_bytes() == b"recovery evidence"
    assert warm.read_bytes() == b"historical evidence"


def test_apply_refuses_active_duckdb_reader_and_project_writer(workspace):
    database, temporary = workspace
    with duckdb.connect(str(database), read_only=True, config={"temp_directory": ""}):
        with pytest.raises(RuntimeError, match="无法锁定"):
            spill.cleanup(database, apply=True)
    with duckdb_write_lock(database.parent / "duckdb_write.lock"):
        with pytest.raises(DuckDbWriteLockTimeout):
            spill.cleanup(database, apply=True)
    assert len(list(temporary.iterdir())) == 2


def test_apply_stops_before_deleting_if_directory_contains_unknown_or_link(workspace):
    database, temporary = workspace
    unknown = temporary / "manifest.json"
    unknown.write_bytes(b"evidence")
    with pytest.raises(RuntimeError, match="manifest.json"):
        spill.cleanup(database, apply=True)
    assert len(list(temporary.iterdir())) == 3
    unknown.unlink()

    evidence = database.parent / "warm.parquet"
    evidence.write_bytes(b"historical evidence")
    linked_spill = temporary / "duckdb_temp_storage_S64K-1.tmp"
    os.link(evidence, linked_spill)
    with pytest.raises(RuntimeError, match="路径类型异常"):
        spill.cleanup(database, apply=True)
    assert len(list(temporary.iterdir())) == 3
    assert os.path.samefile(evidence, linked_spill)


def test_apply_refuses_linked_writer_guard(workspace):
    database, temporary = workspace
    evidence = database.parent / "audit.json"
    evidence.write_bytes(b"")
    os.link(evidence, database.parent / "duckdb_write.lock.guard")

    with pytest.raises(RuntimeError, match="路径类型异常"):
        spill.cleanup(database, apply=True)
    assert evidence.read_bytes() == b""
    assert len(list(temporary.iterdir())) == 2
