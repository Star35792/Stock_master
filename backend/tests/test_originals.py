"""Native and ORM contracts for lossless original bytes and later revisions."""

import base64
import hashlib
import json

import duckdb
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.database import json_bodies as jb, legacy_layers, originals, sealed_lake, shared_lake
from app.models import RawVendorSnapshot
from scripts.maintenance import deduplicate_json, original_control, original_files
from scripts.maintenance.control_archive_checks import archive_files, digest
from tests.test_evidence_parts import (
    HISTORY,
    _run,
    _snapshot,
    fixture as evidence_fixture,  # noqa: F401
)

STREAM = b"\x00\xffTEXT" * 150
ITEM = {"name": "unicode \u7532" * 40}


def pdf(revision, stream=STREAM):
    data = b"%PDF-1.4\nstream\r\n" + stream + b"\nendstream\n" + revision + b"\n%%EOF"
    return {"pdf_base64": base64.b64encode(data).decode("ascii")}


def document(revision, item=ITEM):
    return {"rows": [item, {"revision": revision}]}


@pytest.fixture
def catalog(evidence_fixture, tmp_path, monkeypatch):  # noqa: F811
    _, src = evidence_fixture
    dst = tmp_path / "fourth.db"
    root = tmp_path / originals.ROOT
    base = root / "files"
    base.mkdir(parents=True)
    tables = {}
    with duckdb.connect() as c:
        c.execute(f"ATTACH '{src.as_posix()}' AS src")
        for owner, payload in enumerate((pdf(b"A"), pdf(b"B"), document(1), document(2)), 1):
            raw = json.dumps(payload)
            binary = jb.pdf_bytes(raw)
            c.execute("INSERT INTO src.metadata.json_body(id,digest) VALUES (?,sha256(?))",
                      [-owner, raw])
            c.execute("INSERT INTO src.metadata.json_body_history(id,body,pdf) VALUES (?,?,?)",
                      [-owner, None if binary else raw, binary])
        for n in (1, 2):
            v = json.dumps({"symbols": ["AB" * 150], "other": n})
            c.execute("INSERT INTO src.metadata.json_body(digest,body) VALUES (sha256(?),?)",
                      [v, v])
        c.execute("ATTACH ':memory:' AS vault")
        original_files.build(c)
        for name, in c.execute("""
            SELECT table_name FROM duckdb_tables() WHERE database_name='vault'
        """).fetchall():
            file = base / f"{name}.parquet"
            c.execute(f"""COPY vault.main.{name} TO '{file.as_posix()}'
                         (FORMAT PARQUET, COMPRESSION UNCOMPRESSED)""")
            tables[name] = {file.name: [file.stat().st_size, digest(file)]}
        c.execute(f"ATTACH '{dst.as_posix()}' AS dst")
        c.execute("COPY FROM DATABASE src TO dst (SCHEMA)")
        c.execute("USE dst")
        scans = sealed_lake.scans(root, {"tables": tables})
        original_control.install(c, scans)
        for t in jb.FIELDS:
            c.execute(f"INSERT INTO {t}_refs SELECT * FROM src.{t}_refs")
    with duckdb.connect() as c:
        c.execute(f"ATTACH '{dst.as_posix()}' AS dst (READ_ONLY)")
        catalog_file = root / "catalog.ducklake"
        catalog_file.write_bytes(b"pinned")
        info = dict(catalog=digest(catalog_file), tables=tables,
                    parent=legacy_layers.READY, evidence=shared_lake.READY,
                    views=shared_lake.view_digest(c, "dst"), duckdb=duckdb.__version__)
        ready = root / "READY.json"
        ready.write_text(json.dumps(info))
        monkeypatch.setattr(originals, "READY", digest(ready))
        assert archive_files(c, "dst", dst) == {}
    return dst


def test_full_body_and_fragment_reuse_across_restart_and_rollback(catalog):
    engine = create_engine(f"duckdb:///{catalog}")
    with Session(engine) as db:
        for n, obj in enumerate((pdf(b"A"), document(1), pdf(b"C"), pdf(b"C"), document(3)),
                                90):
            db.add(_snapshot(n, obj))
        run = _run({"key": "v"})
        run.parameters = {"symbols": ["AB" * 150], "other": 3}
        db.add(run)
        db.commit()
        assert db.execute(text("""
            SELECT raw_payload FROM raw.vendor_snapshot_refs WHERE batch_id>=90 ORDER BY batch_id
        """)).scalars().all()[:2] == [-1, -3]
        assert db.scalar(text("SELECT count(*) FROM metadata.original_recipes")) == 3
        assert db.scalar(text("SELECT count(*) FROM metadata.original_blocks")) == 0
        assert db.scalar(text("""
            SELECT count(DISTINCT raw_payload) FROM raw.vendor_snapshot_refs
            WHERE batch_id IN (92,93)
        """)) == 1
        db.add(_snapshot(95, pdf(b"new", b"z" * 900)))
        db.flush()
        assert db.scalar(text("SELECT count(*) FROM metadata.original_blocks")) == 1
        db.rollback()
        assert db.scalar(text("SELECT count(*) FROM metadata.original_blocks")) == 0
    engine.dispose()
    with Session(engine) as db:
        db.add_all([_snapshot(96, pdf(b"p", b"z" * 900)), _snapshot(97, pdf(b"q", b"z" * 900))])
        db.commit()
        assert db.scalar(text("SELECT count(*) FROM metadata.original_blocks")) == 1
        changed = db.query(RawVendorSnapshot).filter_by(batch_id=97).one()
        assert changed.raw_payload == pdf(b"q", b"z" * 900)
        changed.raw_payload = pdf(b"B")
        db.commit()
        assert db.scalar(text("""
            SELECT raw_payload FROM raw.vendor_snapshot_refs WHERE batch_id=97
        """)) == -2
        assert db.scalar(text("SELECT count(*) FROM raw.vendor_snapshot WHERE batch_id=95")) == 0
    engine.dispose()
    with duckdb.connect() as c:
        c.execute(f"ATTACH '{catalog.as_posix()}' AS arbitrary (READ_ONLY)")
        after = c.execute("""
            SELECT parameters::VARCHAR FROM arbitrary.factor.factor_run ORDER BY id DESC LIMIT 1
        """).fetchone()[0]
        assert json.loads(after) == {"symbols": ["AB" * 150], "other": 3}
        assert c.execute("""
            SELECT raw_payload::VARCHAR FROM arbitrary.raw.vendor_snapshot WHERE batch_id=96
        """).fetchone() == (json.dumps(pdf(b"p", b"z" * 900)),)


def test_originals_keep_exact_text_and_verify_on_hit(catalog):
    engine = create_engine(f"duckdb:///{catalog}")
    with engine.begin() as conn:
        for raw in ('null', ' { "x" : null } ', '{"x":null}', '{"x":"甲"}'):
            owner = jb.intern(conn, raw)
            assert jb.intern(conn, raw) == owner
            assert conn.scalar(text("SELECT body::VARCHAR FROM metadata.json_body WHERE id=:id"),
                               {"id": owner}) == raw
        assert jb.intern(conn, None) is None
        damaged = '{"bad":"payload"}'
        conn.execute(text("UPDATE metadata.original_index SET digest=:digest WHERE id=-1"),
                     {"digest": hashlib.sha256(damaged.encode()).hexdigest()})
        with pytest.raises(ValueError, match="collision"):
            jb.intern(conn, damaged)
    engine.dispose()


def test_tampering_does_not_become_a_missing_payload(catalog):
    with duckdb.connect() as c:
        c.execute(f"ATTACH '{catalog.as_posix()}' AS db (READ_ONLY)")
        originals.validate(c, "db", catalog.parent)
        file = catalog.parent / originals.ROOT / "files/filing_dictionary.parquet"
        file.write_bytes(file.read_bytes() + b"x")
        with pytest.raises(ValueError, match="changed DuckLake"):
            originals.validate(c, "db", catalog.parent)


def test_originals_restore_including_later_evidence(catalog):
    engine = create_engine(f"duckdb:///{catalog}")
    with Session(engine) as db:
        db.add_all([_snapshot(50, pdf(b"added")), _snapshot(51, dict(HISTORY, page="now")),
                    _snapshot(52, document(7)), _snapshot(53, pdf(b"A"))])
        db.commit()
    engine.dispose()
    ready = deduplicate_json.migrate(catalog, prepare=True, restore=True)
    deduplicate_json.migrate(catalog, publish=ready["candidate"], restore=True)
    with duckdb.connect(str(catalog), read_only=True) as c:
        rows = c.execute("""
            SELECT raw_payload::VARCHAR FROM raw.vendor_snapshot
            WHERE batch_id>=50 ORDER BY batch_id
        """).fetchall()
        assert [json.loads(r[0]) for r in rows] == [
            pdf(b"added"), dict(HISTORY, page="now"), document(7), pdf(b"A"),
        ]


def test_warm_metadata_names_and_physical_isolation(catalog):
    from app.repositories.warm_layer import WarmLayerStore

    warm = catalog.parent / "warm"
    release = warm / "exported/release"
    release.mkdir(parents=True)
    (release / "export_summary.json").write_text('{"all_ok":true,"tables":[]}')
    with WarmLayerStore(warm).connect(catalog, release_tag="release") as c:
        assert c.execute("SELECT count(*) FROM metadata.json_body_history").fetchone() == (4,)
        assert c.execute("SELECT count(*) FROM metadata.json_body").fetchone()[0] > 4
        with pytest.raises(duckdb.CatalogException):
            c.execute("SELECT * FROM metadata.original_index")


def test_public_view_drift_blocked(catalog, evidence_fixture):  # noqa: F811
    from scripts.maintenance.verify_originals import verify_definitions, verify_public

    with duckdb.connect() as c:
        c.execute(f"ATTACH '{evidence_fixture[1].as_posix()}' AS src (READ_ONLY)")
        c.execute(f"ATTACH '{catalog.as_posix()}' AS dst")
        root = catalog.parent / originals.ROOT
        scans = sealed_lake.scans(root, sealed_lake.read(root, originals.READY))
        verify_definitions(c, root, scans)
        assert verify_public(c)["raw.vendor_snapshot"] == 4
        c.execute("""
            CREATE OR REPLACE VIEW dst.raw.vendor_snapshot AS
            SELECT r.* REPLACE ('{}'::JSON AS raw_payload) FROM dst.raw.vendor_snapshot_refs r
        """)
        with pytest.raises(ValueError, match="unexpected views"):
            verify_definitions(c, root, scans)
        with pytest.raises(ValueError, match="changed public"):
            verify_public(c)


def test_control_rollback_before_receipt(tmp_path, monkeypatch):
    from scripts.maintenance import control_generation as g, publish_vault

    data = tmp_path.resolve()
    monkeypatch.setattr(g, "DATA", data)
    monkeypatch.setattr(publish_vault, "DATA", data)
    monkeypatch.setattr(g, "DB", data / "db.duckdb")
    monkeypatch.setattr(g.gen, "idle", lambda: None)
    monkeypatch.setattr(g, "_archive", lambda path, extra: None)
    root = data / "shared_lake/v4a"
    staged = g.candidate(root)
    g.DB.write_bytes(b"original")
    staged.write_bytes(b"candidate")
    info = dict(master=digest(g.DB), candidate=[staged.stat().st_size, digest(staged)])

    def fail(expected):
        assert g.DB.read_bytes() == b"candidate"
        assert (data / ".retiring-v4a/db.duckdb").read_bytes() == b"original"
        raise ValueError("readback")

    monkeypatch.setattr(g.gen, "source", fail)
    with pytest.raises(ValueError, match="readback"):
        g.switch(root, info, "ready", "new", {})
    assert g.DB.read_bytes() == b"original" and staged.read_bytes() == b"candidate"
    assert not (data / ".retiring-v4a").exists()
    assert not (data / "shared-v4a-transition.json").exists()
