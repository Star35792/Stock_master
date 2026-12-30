import json
from datetime import date

import duckdb
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.database import evidence_parts as parts, shared_lake
from app.database.json_bodies import create_layout
from app.database.session import initialize_database
from app.models import FactorRun, RawVendorSnapshot
from scripts.maintenance import deduplicate_json, evidence_parts as migration
from scripts.maintenance.control_archive_checks import archive_files, digest

VENDOR = {"thscode": "000001.SZ", "name": "甲"}
REFERENCE = {"captured_at_utc": "T", "offset": 0, "items": [
    {"observation_round": None, "observed_at_utc": "T", "vendor_item": VENDOR},
    {"observation_round": 1, "observed_at_utc": "U", "vendor_item": VENDOR},
]}
HISTORY = {"request": {}, "fields": ["date", "tradestatus", "isST"], "rows": [
    ["2020-01-02", "0", "1"], ["2019-01-03", "1", "0"], ["2019-01-03", "1", "1"],
]}
FOUR_COLUMNS = {"request": {}, "fields": ["date", "code", "tradestatus", "isST"],
                "rows": [["2020-01-02", "sz.000001", "1", "0"]]}
EMPTY = {"request": {}, "fields": [], "rows": [], "error_code": "login_failed"}
FACTOR = {"statement_revision_binding": {"policy": "asof", "revisions": {"A": "X"}}}


def _snapshot(i, data):
    return RawVendorSnapshot(
        batch_id=i, dataset="hithink_security_reference" if "items" in data
        else "baostock_status_history", source_name="test", snapshot_date=date(2024, 1, 2),
        raw_payload=data, row_hash="raw",
    )


def _run(data):
    return FactorRun(definition_id=1, factor_name="a", factor_version="v",
                     code_version="1", metadata_=data)


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    tables = {}
    monkeypatch.setattr(shared_lake, "receipt", lambda data: {"tables": tables})
    src = tmp_path / "old.db"
    dst = tmp_path / "new.db"
    engine = create_engine(f"duckdb:///{src}")
    initialize_database(engine)
    with Session(engine) as db:
        for i, item in enumerate([REFERENCE, HISTORY, FOUR_COLUMNS, EMPTY]):
            db.add(_snapshot(i, item))
        db.add_all([_run(FACTOR), _run(dict(FACTOR, other=2))])
        db.commit()
    engine.dispose()
    with duckdb.connect() as c:
        c.execute(f"ATTACH '{src.as_posix()}' AS src (READ_ONLY)")
        c.execute("ATTACH ':memory:' AS vault")
        scans = {}
        root = tmp_path / shared_lake.ROOT / "files"
        root.mkdir(parents=True)
        for name in migration.build(c):
            path = root / f"{name}.parquet"
            file = path.as_posix()
            c.execute(f"COPY vault.main.{name} TO '{file}' (FORMAT PARQUET)")
            tables[name] = {path.name: [path.stat().st_size, digest(path)]}
            scans[name] = f"read_parquet('{file}',hive_partitioning=false)"
        c.execute(f"ATTACH '{dst.as_posix()}' AS dst")
        c.execute("COPY FROM DATABASE src TO dst (SCHEMA)")
        c.execute("USE dst")
        migration.install(c, scans)
        for name in ("raw.vendor_snapshot_refs", "factor.factor_run_refs"):
            c.execute(f"INSERT INTO dst.{name} SELECT * FROM src.{name}")
    return src, dst


def test_lossless_and_transactional(fixture):
    src, dst = fixture
    with duckdb.connect() as c:
        for alias, db in [("src", src), ("dst", dst)]:
            c.execute(f"ATTACH '{db.as_posix()}' AS {alias} (READ_ONLY)")
        assert migration.verify(c)["evidence_parts"] == 6
        assert migration.verify_refs(c)["raw.vendor_snapshot_refs"] == 4
        assert archive_files(c, "dst", dst) == {}
        for table, column in [("raw.vendor_snapshot", "raw_payload"), ("factor.factor_run",
                                                                        "metadata")]:
            query = f"SELECT id,{column} FROM {{}}.{table} ORDER BY id"
            assert c.sql(query.format("src")).fetchall() == c.sql(query.format("dst")).fetchall()
        c.execute("ATTACH ':memory:' AS restored")
        c.execute("COPY FROM DATABASE dst TO restored (SCHEMA)")
        c.execute("USE restored")
        migration.restore_layout(c)
        create_layout(c.execute, restore=True)
    engine = create_engine(f"duckdb:///{dst}")
    initialize_database(engine)
    with Session(engine) as db:
        payload = dict(REFERENCE, items=[VENDOR, dict(VENDOR, name="乙"), VENDOR])
        db.add_all([_snapshot(10, payload), _snapshot(20, dict(payload, offset=1)),
                    _snapshot(30, HISTORY), _snapshot(40, dict(FOUR_COLUMNS, other=1)),
                    _run(dict(FACTOR, other=3))])
        db.flush()
        assert db.scalar(text("SELECT count(*) FROM metadata.evidence_vendor_items_hot")) == 1
        assert db.scalar(text("SELECT count(*) FROM metadata.evidence_revisions_hot")) == 0
        assert db.scalar(text("SELECT count(*) FROM metadata.evidence_status_hot")) == 1
        db.expire_all()
        assert db.scalar(text(
            "SELECT raw_payload::VARCHAR FROM raw.vendor_snapshot WHERE batch_id=10"
        )) == json.dumps(payload)
        db.rollback()
        assert db.scalar(text("SELECT count(*) FROM metadata.evidence_parts_hot")) == 0
    engine.dispose()


def test_tampered_reference_fails_verification(fixture):
    src, dst = fixture
    with duckdb.connect() as c:
        c.execute(f"ATTACH '{src.as_posix()}' AS src (READ_ONLY)")
        c.execute(f"ATTACH '{dst.as_posix()}' AS dst")
        c.execute("INSERT INTO dst.metadata.evidence_parts_hot VALUES (777,'status','','',NULL)")
        with pytest.raises(ValueError, match="unexpected new evidence"):
            migration.verify(c)


def test_restore_preserves_both_hot_and_sealed_captures(fixture):
    _, dst = fixture
    engine = create_engine(f"duckdb:///{dst}")
    with Session(engine) as db:
        db.add_all([_snapshot(44, dict(HISTORY, source="live")), _run(dict(FACTOR, run="live"))])
        db.commit()
    engine.dispose()
    prepared = deduplicate_json.migrate(dst, prepare=True, restore=True)
    deduplicate_json.migrate(dst, publish=prepared["candidate"], restore=True)
    with duckdb.connect(str(dst), read_only=True) as c:
        assert c.sql("SELECT count(*) FROM raw.vendor_snapshot").fetchone() == (5,)
        assert c.sql("SELECT count(*) FROM factor.factor_run").fetchone() == (3,)
        query = "SELECT raw_payload FROM raw.vendor_snapshot WHERE batch_id=44"
        assert c.sql(query).fetchone() == (json.dumps(dict(HISTORY, source="live")),)
        assert c.sql("""
            SELECT count(*) FROM duckdb_views() WHERE view_name LIKE 'evidence_%'
        """).fetchone() == (0,)


@pytest.mark.parametrize("raw", [
    json.dumps(REFERENCE, ensure_ascii=False), json.dumps(HISTORY, separators=(",", ":")),
    json.dumps(dict(HISTORY, rows=[["2024-02-30", "0", "1"]])),
    json.dumps(dict(HISTORY, rows=[["2024-02-28", "2", "0"]])),
    '{"items": [], "items": []}', '{"statement_revision_binding": null}', "null",
])
def test_unrecognized_envelopes_stay_inline(raw):
    assert parts.split(raw) is None


def test_null_body_and_invalid_item_sequence(fixture):
    _, dst = fixture
    with duckdb.connect(str(dst)) as c:
        # The older production reference schema allows SQL NULL unlike new ORM tables.
        c.execute("CREATE TABLE raw.legacy_refs AS SELECT * FROM raw.vendor_snapshot_refs")
        c.execute("UPDATE raw.legacy_refs SET raw_payload=NULL WHERE batch_id=1")
        c.execute("DROP VIEW raw.vendor_snapshot")
        c.execute(parts.raw_view("b.body").replace("raw.vendor_snapshot_refs", "raw.legacy_refs"))
        assert c.execute(
            "SELECT raw_payload FROM raw.vendor_snapshot WHERE batch_id=1"
        ).fetchone() == (None,)
        c.execute("INSERT INTO metadata.evidence_vendor_items_hot VALUES (2, 'invalid', 'bad')")
        with pytest.raises(duckdb.InvalidInputException, match="invalid hot evidence"):
            c.execute("SELECT body FROM (" + parts.body_sql() + ")").fetchall()
