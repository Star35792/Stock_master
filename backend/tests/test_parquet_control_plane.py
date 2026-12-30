import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.session import initialize_database
from app.models.factor import FactorValue
from app.repositories.factor.factor_value import FactorValueRepository, delete_factor_values
from app.repositories.market.security_status_event import SecurityStatusEventRepository
from app.repositories.warm_layer import WarmLayerStore
from app.utils.duckdb_write_lock import DuckDbWriteLockTimeout, duckdb_write_lock
from scripts.ingest.baostock_publication import insert_missing
from scripts.maintenance import parquet_control_plane as archive
from scripts.maintenance.control_archive_checks import digest

DAY = date(2026, 1, 5)
ROW = dict(
    symbol="000001.SZ", trade_date=DAY, factor_name="test", factor_version="v1",
    value=Decimal("98765432101234.1234567890"), run_id=7,
)
EVENT = dict(
    symbol=ROW["symbol"], trade_date=DAY, source_name="baostock", status="suspended",
    batch_id=17, effective_from=DAY, effective_to=date(2026, 1, 7),
    raw_payload={"isST": "1", "note": "停牌"},
)
factors = FactorValueRepository()
statuses = SecurityStatusEventRepository()


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "master.duckdb"
    engine = create_engine(f"duckdb:///{path}")
    initialize_database(engine)
    with Session(engine) as db:
        factors.upsert_values(db, [ROW, dict(ROW, factor_version="v2")])
        statuses.record_status(db, **EVENT)
        db.commit()
    engine.dispose()
    return path


def _values(path):
    with duckdb.connect(str(path), read_only=True) as con:
        return con.execute(
            "SELECT id, value, created_at, run_id FROM factor.factor_value ORDER BY factor_version"
        ).fetchall()


def test_borrowed_archive_survives_promote_fold_and_restore(database, monkeypatch):
    from app.database import lake_binding as lake

    archive.migrate(database, apply=True)
    with duckdb.connect(str(database)) as c:
        paths = dict(c.execute("SELECT name,path FROM control_archive.files").fetchall())
        hashes = {Path(p): digest(Path(p)) for p in paths.values()}
        monkeypatch.setattr(lake, "ROWS", {lake.FACTOR: 2, lake.STATUS: 1})
        monkeypatch.setattr(lake, "receipt", lambda data: {})
        monkeypatch.setattr(lake, "files", lambda data, name: [paths[name]])
        monkeypatch.setattr(lake, "MEMBERS", "run_id IS NOT NULL")
        for name, query in lake.control_views(database.parent).items():
            c.execute(f"CREATE OR REPLACE VIEW {name} AS {query}")
        c.execute("UPDATE control_archive.files SET path=?,sha256=?", [
            (database.parent / lake.GENERATION / "READY.json").as_posix(), lake.READY,
        ])
    engine = create_engine(f"duckdb:///{database}")
    with Session(engine) as db:
        factors.upsert_values(db, [dict(ROW, run_id=99), dict(ROW, symbol="000002.SZ")])
        db.commit()
        delete_factor_values(db, run_id=99)
        statuses.record_status(db, **dict(EVENT, trade_date=date(2026, 1, 6)))
        db.commit()
    engine.dispose()
    original = _values(database)
    assert archive.migrate(database, apply=True)["result"] == "archived"
    assert _values(database) == original
    assert archive.migrate(database, apply=True)["result"] == "already archived"
    with Session(engine) as db:
        factors.upsert_value(db, **dict(ROW, symbol="000002.SZ", run_id=12))
        factors.upsert_value(db, **dict(ROW, symbol="000003.SZ"))
        db.commit()
    engine.dispose()
    current = _values(database)
    assert archive.migrate(database, apply=True)["result"] == "archived"
    assert sorted(_values(database)) == sorted(current)
    assert archive.migrate(database, apply=True, restore=True)["result"] == "restored"
    assert sorted(_values(database)) == sorted(current)
    assert all(digest(path) == sha for path, sha in hashes.items())


def test_switch_write_fold_and_restore(database: Path) -> None:
    original = _values(database)
    assert archive.migrate(database)["result"] == "preview"
    assert archive.migrate(database, apply=True)["result"] == "archived"
    assert _values(database) == original
    assert archive.migrate(database, apply=True)["result"] == "already archived"
    engine = create_engine(f"duckdb:///{database}")
    initialize_database(engine)
    initialize_database(engine)
    updated = dict(ROW, value=Decimal("0.0000000001"), run_id=12)
    with Session(engine) as db:
        factors.upsert_value(db, **updated)
        db.rollback()
        assert db.scalars(select(FactorValue.value)).all() == [ROW["value"]] * 2
        factors.upsert_values(db, [ROW, updated, dict(ROW, symbol="000002.SZ")])
        db.commit()
        factors.upsert_value(db, **updated)
        db.commit()
        assert len(db.scalars(select(FactorValue)).all()) == 3
        delete_factor_values(db, run_id=7)
        db.commit()
        row = db.scalars(select(FactorValue)).one()
        assert (row.id, row.created_at) == (original[0][0], original[0][2])
        assert row.value == updated["value"]
        assert statuses.status_on_date(db, symbol=ROW["symbol"], trade_date=DAY) == "suspended"
        with pytest.raises(IntegrityError):
            statuses.record_status(db, **EVENT)
        db.rollback()
        second = date(2026, 1, 6)
        event = statuses.record_status(db, **dict(EVENT, trade_date=second, status="normal"))
        assert event.id > 1 and event.raw_payload == EVENT["raw_payload"]
        assert statuses.explicit_statuses_on_date(
            db, symbols=[ROW["symbol"]], trade_date=second
        ) == {ROW["symbol"]: "conflict"}
        db.commit()
    engine.dispose()

    assert archive.migrate(database, apply=True)["result"] == "archived"
    assert _values(database) == [(original[0][0], updated["value"], original[0][2], 12)]
    assert len(list(database.parent.rglob("*.parquet"))) == 2
    assert archive.migrate(database, apply=True, restore=True)["result"] == "restored"
    assert not list(database.parent.rglob("*.parquet"))
    engine = create_engine(f"duckdb:///{database}")
    initialize_database(engine)
    with Session(engine) as db:
        factors.upsert_value(db, **dict(ROW, factor_version="v2"))
        assert max(db.scalars(select(FactorValue.id))) > max(row[0] for row in original)
        db.commit()
    engine.dispose()


def test_archive_readers_and_invalidation(database: Path) -> None:
    archive.migrate(database, apply=True)
    release = database.parent / "warm" / "exported" / "fixed"
    release.mkdir(parents=True)
    (release / "export_summary.json").write_text('{"all_ok":true}')
    store = WarmLayerStore(database.parent / "warm")
    with store.connect(database) as con:
        assert con.execute("SELECT count(*) FROM factor.factor_value").fetchone() == (2,)
        assert con.execute("SELECT batch_id FROM market.security_status_event").fetchone() == (17,)
    with store.connect(release_tag="fixed", attach_control=False) as con:
        assert not con.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_name LIKE '%_hot'"
        ).fetchall()
    engine = create_engine(f"duckdb:///{database}")
    with Session(engine) as db:
        db.connection().exec_driver_sql("""
            CREATE TEMP TABLE bs_expected AS
            SELECT * FROM (VALUES
                ('000001.SZ', date '2026-01-05', 'suspended', 17, 3),
                ('000002.SZ', date '2026-01-05', 'normal', 18, 0)
            ) AS t(symbol, trade_date, status, batch_id, flag)
        """)
        for _ in range(2):
            insert_missing(db, DAY, DAY)
        assert db.connection().exec_driver_sql(
            "SELECT count(*) FROM market.security_status_event"
        ).scalar() == 2
        delete_factor_values(db, names=("test",))
        assert not db.scalars(select(FactorValue)).all()
        factors.upsert_value(db, **ROW)
        assert db.scalars(select(FactorValue)).one().id > 2
        db.commit()
    engine.dispose()
    archive.migrate(database, apply=True, restore=True)
    assert len(_values(database)) == 1


def test_failed_verification_and_corrupt_archive_fail_closed(database: Path, monkeypatch) -> None:
    before = digest(database)

    def fail(*args):
        raise ValueError("row mismatch")

    with monkeypatch.context() as patch:
        patch.setattr(archive, "verify", fail)
        with pytest.raises(ValueError, match="row mismatch"):
            archive.migrate(database, apply=True)
    assert digest(database) == before
    assert not list(database.parent.rglob("*.parquet"))
    assert not list(database.parent.glob(".parquet-build-*"))
    archive.migrate(database, apply=True)
    published = digest(database)
    path = next(database.parent.rglob("*factor_value.parquet"))
    path.write_bytes(b"invalid")
    with pytest.raises(ValueError, match="checksum"):
        archive.migrate(database, apply=True, restore=True)
    assert digest(database) == published
    path.unlink()
    with pytest.raises(duckdb.Error):
        _values(database)


def test_refuse_stale_wal_writer_and_foreign_catalog(database: Path) -> None:
    with duckdb_write_lock(database.parent / "duckdb_write.lock"):
        with pytest.raises(DuckDbWriteLockTimeout):
            archive.migrate(database, apply=True)
    wal = Path(str(database) + ".wal")
    wal.write_bytes(b"pending")
    with pytest.raises(ValueError, match="WAL"):
        archive.migrate(database, apply=True)
    assert wal.read_bytes() == b"pending"
    wal.unlink()
    archive.migrate(database, apply=True)
    other = database.with_name("other.duckdb")
    shutil.copyfile(database, other)
    with pytest.raises(ValueError, match="owner mismatch"):
        archive.migrate(other, apply=True, restore=True)
    assert len(_values(database)) == 2


def test_replace_denied_preserves_active_files(database: Path, monkeypatch) -> None:
    archive.migrate(database, apply=True)
    engine = create_engine(f"duckdb:///{database}")
    with Session(engine) as db:
        factors.upsert_value(db, **dict(ROW, run_id=99))
        db.commit()
    engine.dispose()
    previous = {p: digest(p) for p in database.parent.rglob("*.parquet")}
    before = digest(database)

    def fail(*args):
        raise PermissionError("in use")

    monkeypatch.setattr(archive.os, "replace", fail)
    with pytest.raises(PermissionError):
        archive.migrate(database, apply=True)
    assert digest(database) == before
    assert {p: digest(p) for p in database.parent.rglob("*.parquet")} == previous
    assert _values(database)[0][-1] == 99
