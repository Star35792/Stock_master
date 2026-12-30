from datetime import date

import duckdb
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.database.base import Base
from app.database.session import SCHEMAS, initialize_database
from app.models import FactorRun, RawVendorSnapshot
from app.repositories.factor.factor_run import FactorRunRepository
from scripts.maintenance import deduplicate_json as migration, parquet_control_plane as archive
from scripts.maintenance.control_archive_checks import digest


def _snapshot(batch, data):
    return RawVendorSnapshot(batch_id=batch, dataset="filing", source_name="source",
                             snapshot_date=date(2024, 1, 1), raw_payload=data, row_hash="same")


def _run(data):
    return FactorRun(definition_id=1, factor_name="a", factor_version="v", parameters={},
                     code_version="1", metadata_=data)


def _native(path):
    engine = create_engine(f"duckdb:///{path}")
    with engine.begin() as c:
        for schema in SCHEMAS:
            c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        Base.metadata.create_all(c)
    with Session(engine) as db:
        db.add_all([_run({"a": 1}), _run({"a": 1}), _run({}), _run({}),
                    _snapshot(5, {"a": 1}), _snapshot(6, {"a": 2})])
        db.flush()
        db.execute(text("UPDATE factor.factor_run SET metadata=NULL WHERE id=3"))
        db.execute(text("UPDATE factor.factor_run SET metadata='null' WHERE id=4"))
        db.execute(text("UPDATE raw.vendor_snapshot SET raw_payload='{ \"a\" : 1 }' WHERE id=2"))
        db.commit()
    engine.dispose()


def _switch(path, restore=False):
    receipt = migration.migrate(path, prepare=True, restore=restore)
    assert receipt["source"] == digest(path)
    result = migration.migrate(path, publish=receipt["candidate"], restore=restore)
    assert result["result"] == "published"
    assert result["candidate"] == digest(path)
    return result


def test_fresh_flush_shared_across_models_and_rollback(tmp_path):
    path = tmp_path / "fresh.duckdb"
    engine = create_engine(f"duckdb:///{path}")
    initialize_database(engine)
    initialize_database(engine)
    body = {"rows": [{"action_id": 101}], "中文": "首次公告"}
    # The default empty parameters have one shared body as well.
    with Session(engine) as db:
        a, b = _snapshot(1, body), _snapshot(2, body)
        first, second = _run(body), _run(body)
        db.add_all([a, b, first, second])
        db.flush()
        assert a.id != b.id and first.id != second.id
        assert db.scalar(text("SELECT count(*) FROM metadata.json_body")) == 2
        assert len(db.scalars(select(RawVendorSnapshot).where(
            RawVendorSnapshot.raw_payload["rows"][0]["action_id"].as_integer() == 101
        )).all()) == 2
        db.commit()
        first.metadata_ = {"changed": True}
        b.raw_payload = {"changed": True}
        FactorRunRepository().update_status(db, run_id=first.id, status="success")
        db.flush()
        db.expire_all()
        assert first.status == "success" and first.metadata_ == b.raw_payload == {"changed": True}
        assert second.metadata_ == a.raw_payload == body
        assert db.scalar(text("SELECT count(*) FROM metadata.json_body")) == 3
        db.rollback()
        assert first.metadata_ == b.raw_payload == body
        assert db.scalar(text("SELECT count(*) FROM metadata.json_body")) == 2
    engine.dispose()


def test_roundtrip_preserves_null_exact_text_ids_and_archive(tmp_path):
    path = tmp_path / "control.duckdb"
    _native(path)
    archive.migrate(path, apply=True)
    files = {p: digest(p) for p in tmp_path.rglob("*.parquet")}
    result = _switch(path)
    assert result["bodies"] == 4
    assert migration.migrate(path, prepare=True)["result"] == "preview"
    assert archive.migrate(path)["result"] == "preview"
    with duckdb.connect() as c:
        c.execute(f"ATTACH '{path.as_posix()}' AS ctrl (READ_ONLY)")
        assert c.execute("SELECT metadata FROM ctrl.factor.factor_run ORDER BY id").fetchall() == [
            ('{"a": 1}',), ('{"a": 1}',), (None,), ("null",),
        ]
        assert c.execute(
            "SELECT batch_id,raw_payload FROM ctrl.raw.vendor_snapshot ORDER BY id"
        ).fetchall() == [(5, '{"a": 1}'), (6, '{ "a" : 1 }')]
    engine = create_engine(f"duckdb:///{path}")
    initialize_database(engine)
    with Session(engine) as db:
        hit = _snapshot(7, {"a": 1})
        db.add(hit)
        db.flush()
        assert hit.id > 2 and db.scalar(text("SELECT count(*) FROM metadata.json_body")) == 4
        run = _run({"new": True})
        db.add(run)
        db.commit()
        assert run.id > 4
    engine.dispose()
    _switch(path, restore=True)
    with duckdb.connect(str(path), read_only=True) as c:
        assert c.sql("select count(*) from factor.factor_run").fetchone()[0] == 5
        assert c.sql("select metadata from factor.factor_run where id>4").fetchone()[0] == (
            '{"new": true}'
        )
    assert files and all(digest(p) == h for p, h in files.items())


def test_reject_changed_source_candidate_and_wal(tmp_path):
    path = tmp_path / "test.duckdb"
    _native(path)
    receipt = migration.migrate(path, prepare=True)
    with pytest.raises(ValueError, match="fingerprint"):
        migration.migrate(path, publish="0" * 64)
    wal = tmp_path / "test.duckdb.wal"
    wal.write_bytes(b"test")
    with pytest.raises(ValueError, match="WAL"):
        migration.migrate(path, publish=receipt["candidate"])
    wal.unlink()
    with duckdb.connect(str(path)) as c:
        c.execute("UPDATE raw.vendor_snapshot SET row_hash='new' WHERE id=2")
    changed = digest(path)
    with pytest.raises(ValueError, match="content mismatch"):
        migration.migrate(path, publish=receipt["candidate"])
    assert digest(path) == changed


def test_only_sealed_pair_allows_storage_rewrite(monkeypatch):
    from scripts.research import migrate_research_lake as lake

    original = {"source": {"stock_master.duckdb": list(lake.ORIGINAL_CONTROL)}, "qfq": "v1"}
    modified = {**original, "source": {"stock_master.duckdb": [
        4282658816, "334fb44fdcd6e1a945da7b6a5634112f3da3626ac903a87ed061c3808e59ee7f",
    ]}}
    pin = lake.src.checkpoint_hash(original)
    monkeypatch.setattr(lake, "PIN", pin)
    receipt = {"source": pin, "snapshot": 131}
    assert lake.matches_ready_source(original, receipt)
    assert lake.matches_ready_source(modified, receipt)
    assert not lake.matches_ready_source(modified, dict(receipt, snapshot=130))
    assert not lake.matches_ready_source(dict(modified, qfq="v2"), receipt)
    assert modified["source"]["stock_master.duckdb"] == list(lake.SHARED_CONTROL)
    modified["source"]["stock_master.duckdb"][1] = "0" * 64
    assert not lake.matches_ready_source(modified, receipt)


def test_binary_evidence_default_parameters_and_rollback(tmp_path):
    import base64

    path = tmp_path / "binary.duckdb"
    engine = create_engine(f"duckdb:///{path}")
    initialize_database(engine)
    raw = b"%PDF-1.4\n\x00\xff"
    body = {"pdf_base64": base64.b64encode(raw).decode("ascii")}
    envelope = {**body, "revision": 2}
    with Session(engine) as db:
        a, b = _snapshot(1, body), _snapshot(2, body)
        run = FactorRun(definition_id=1, factor_name="a", factor_version="v",
                        code_version="1", metadata_=body)
        db.add_all([a, b, _snapshot(3, envelope), run])
        db.flush()
        db.expire_all()
        assert a.raw_payload == b.raw_payload == run.metadata_ == body
        assert run.parameters == {}
        assert db.execute(text(
            "SELECT pdf,body FROM metadata.json_body WHERE pdf IS NOT NULL"
        )).all() == [(raw, None)]
        assert db.get(RawVendorSnapshot, 3).raw_payload == envelope
        db.commit()
        run.parameters = body
        db.flush()
        assert db.scalar(text("SELECT parameters=metadata FROM factor.factor_run_refs"))
        run.metadata_ = envelope
        db.flush()
        db.expire_all()
        assert run.metadata_ == envelope and run.parameters == body
        db.rollback()
        assert run.parameters == {} and run.metadata_ == body
    engine.dispose()
    _switch(path, restore=True)
    with duckdb.connect(str(path), read_only=True) as conn:
        assert conn.sql("SELECT parameters::VARCHAR FROM factor.factor_run").fetchone() == ("{}",)
