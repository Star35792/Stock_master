"""Exercise the combined catalog, raw registration and existing maintenance paths."""

import json

import duckdb
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.database import lake_binding, market_history as history, raw_history, sealed_lake
from app.repositories.market.adjustment_factor import AdjustmentFactorRepository
from scripts.maintenance import (
    deduplicate_json,
    history_control,
    parquet_control_plane,
    raw_history_files,
    restore_financial_unique_indexes,
)
from scripts.maintenance.control_archive_checks import digest
from tests.test_evidence_parts import fixture as evidence_fixture  # noqa: F401
from tests.test_market_history import _bar, prepare, upsert
from tests.test_originals import catalog as documents  # noqa: F401


def test_verified_rebuild_and_document_restore_preserve_history(documents, tmp_path, monkeypatch):  # noqa: F811
    with duckdb.connect(str(documents)) as c:
        queries = prepare(c, tmp_path)
        for name in history.KEYS:
            c.execute(f"DELETE FROM {name}")
        history_control.install(c, queries)
    with duckdb.connect(str(documents)) as c:
        views = history.definitions(c, documents.stem)
        monkeypatch.setattr(history, "receipt", lambda data: {
            "views": sealed_lake.fingerprint(views)
        })
        assert history.validate(c, documents.stem, tmp_path)
        audit = restore_financial_unique_indexes.audit(c)
        assert all(t["present"] and t["physical"].endswith("_hot") for t in audit["targets"])
    engine = create_engine(f"duckdb:///{documents}")
    with Session(engine) as db:
        upsert(db, _bar(price=13, selected=7))
        AdjustmentFactorRepository().assign_release(
            db, source_name="v", version="v1", release_id="new"
        )
        db.commit()
        assert db.scalar(text("SELECT count(*) FROM control_history.masked")) == 1
    engine.dispose()

    def check():
        with duckdb.connect(str(documents), read_only=True) as con:
            lake_binding.validate_control(con)
            assert con.execute("SELECT close FROM market.daily_bar WHERE id=1").fetchone() == (13,)
            assert con.execute("SELECT release_id FROM market.adjustment_factor").fetchone() == (
                "new",
            )
            assert con.execute("FROM control_history.masked").fetchall() == [(history.DAILY, 1)]
            labels = con.execute("SELECT count(*) FROM control_history.adjustment_labels")
            assert labels.fetchone() == (1,)
            assert con.execute("SELECT count(*) FROM raw.daily_bar").fetchone() == (1,)

    check()
    parquet_control_plane.migrate(documents, apply=True)
    check()
    parquet_control_plane.migrate(documents, apply=True, restore=True)
    check()
    ready = deduplicate_json.migrate(documents, prepare=True, restore=True)
    deduplicate_json.migrate(documents, publish=ready["candidate"], restore=True)
    check()


def test_registration_uses_existing_parquet_and_rejects_corruption(tmp_path):
    root = tmp_path / history.ROOT
    root.mkdir(parents=True)
    catalog = root / "catalog.ducklake"
    files = root / "files"
    with duckdb.connect() as c:
        if not c.execute("""
            SELECT installed FROM duckdb_extensions() WHERE extension_name='ducklake'
        """).fetchone()[0]:
            pytest.skip("DuckLake extension not installed")
        for i, key in enumerate(raw_history.SOURCES.values()):
            folder = tmp_path / "warm/exported" / key
            folder.mkdir(parents=True)
            (folder.parents[1] / "export_summary.json").write_text('{"all_ok":true}')
            file = folder / "a.parquet"
            c.execute(f"""COPY (SELECT {i + 11281835}::BIGINT AS id,
                DATE '2026-09-01' AS trade_date, DATE '2026-09-01' AS report_date,
                '{{"n": 1}}'::JSON AS raw_payload) TO ? (FORMAT PARQUET, COMPRESSION UNCOMPRESSED)
            """, [str(file)])
            (folder / "manifest.json").write_text(json.dumps(dict(row_count=1, files=[{
                "path": f"{key}/a.parquet", "size": file.stat().st_size, "sha256": digest(file),
            }])))
        c.execute(f"LOAD ducklake; ATTACH 'ducklake:{catalog.as_posix()}' AS vault "
                  f"(DATA_PATH '{files.as_posix()}', DATA_INLINING_ROW_LIMIT 0)")
        raw_history_files.register(c, tmp_path)
    with duckdb.connect() as c:
        info = raw_history_files.inventory(c, tmp_path, root)
        assert info["snapshot"] == 1 and not list(files.rglob("*.parquet"))
        scans = raw_history.sources(tmp_path, info)
        members = raw_history.membership(scans)
        assert c.execute(f"SELECT count(*) FROM {members[raw_history.DAILY]}").fetchone() == (3,)
    file.write_bytes(file.read_bytes() + b"broken")
    with pytest.raises(ValueError):
        raw_history.sources(tmp_path, info)


def test_interrupted_publish_blocks_native_maintenance_but_allows_verification(tmp_path):
    from app.utils.duckdb_write_lock import duckdb_write_lock

    path = tmp_path / "stock_master.duckdb"
    with duckdb.connect(str(path)) as c:
        c.execute("CREATE TABLE verify_only AS SELECT 1 n")
    original = digest(path)
    hold = tmp_path / ".retiring-v4c"
    hold.mkdir()
    with pytest.raises(RuntimeError, match="switch unfinished"):
        deduplicate_json.migrate(path, prepare=True)
    with pytest.raises(RuntimeError, match="switch unfinished"):
        parquet_control_plane.migrate(path, apply=True)
    with pytest.raises(RuntimeError, match="switch unfinished"):
        with duckdb_write_lock(tmp_path / "duckdb_write.lock", timeout_seconds=0):
            pytest.fail("unexpected lock grant during unresolved publication")
    with duckdb.connect(str(path), read_only=True) as c:
        assert c.execute("FROM verify_only").fetchall() == [(1,)]
    assert digest(path) == original
    hold.rmdir()
    with duckdb_write_lock(tmp_path / "duckdb_write.lock", timeout_seconds=0):
        assert digest(path) == original


def test_legacy_control_tools_observe_interrupted_publication(tmp_path, monkeypatch):
    from scripts.ingest import _rebuild_curated_qfq_supplement
    from scripts.maintenance import (
        drop_big_indexes,
        fix_slimmed_constraints,
        fix_slimmed_defaults,
        fix_slimmed_sequences,
        recover_duckdb_wal,
    )

    monkeypatch.chdir(tmp_path)
    root = tmp_path / "data"
    root.mkdir()
    path = root / "stock_master.duckdb"
    with pytest.raises(duckdb.Error):
        lake_binding.read_control(path)
    assert not path.exists()
    hold = root / ".retiring-v4c"
    hold.mkdir()
    with pytest.raises(RuntimeError, match="switch unfinished"):
        _rebuild_curated_qfq_supplement.main()
    assert not path.exists()
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE payload AS SELECT 1 id")
    original = digest(path)
    for script in (fix_slimmed_sequences, fix_slimmed_defaults, fix_slimmed_constraints):
        with pytest.raises(RuntimeError, match="switch unfinished"):
            script.main(["--db-path", str(path)])
    with pytest.raises(RuntimeError, match="switch unfinished"):
        drop_big_indexes.main()
    monkeypatch.setattr("sys.argv", ["recover_duckdb_wal"])
    with pytest.raises(RuntimeError, match="switch unfinished"):
        recover_duckdb_wal.main()
    assert digest(path) == original


def test_history_reconciliation_checks_failed_accounts_paths_and_batches():
    from copy import deepcopy

    from scripts.maintenance import verify_history_replay as check

    period = {"calendar_sha256": "frozen", "accounts": [{"blocked": "coverage"}] + [{}] * 479}
    replay = dict(
        research_only=True, automatic_promotion=False,
        paths=[[[1_288_131, "digest"]] + [[0, "digest"]] * 479] + [[[0, "digest"]] * 480] * 6,
        proof={"old": "digest"}, result={"continuous": period, "windows": [period] * 6,
                                       "batches": [1, 12, 15]},
    )
    locked = dict(replay, source_sha256=check.SOURCE[1], snapshot=131)
    assert check.reconcile(replay, locked, replay)["blocked"] == [1] * 7
    for field in ("path", "blocked", "batches", "source_sha256"):
        changed = deepcopy(locked)
        if field == "path":
            changed["paths"][0][0][1] = "different"
        elif field == "blocked":
            changed["result"]["continuous"]["accounts"][0]["blocked"] = "new reason"
        elif field == "batches":
            changed["result"]["batches"].pop()
        else:
            changed["source_sha256"] = "different"
        with pytest.raises(ValueError):
            check.reconcile(replay, changed, replay)
