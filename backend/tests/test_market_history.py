"""Exercise control "first change" semantics through the original ORM and native paths."""

from datetime import date
from decimal import Decimal

import duckdb
import pytest
from sqlalchemy import create_engine, delete, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.database import history_writes as writes, market_history as history, sealed_lake
from app.database.session import initialize_database
from app.models import (
    DailyBar,
    FinancialIndicator,
    FinancialStatement,
    RawDailyBar,
    ValuationSnapshot,
)
from app.models.fundamental import FinancialStatementRevision
from app.repositories.market.daily_bar import DailyBarRepository
from app.repositories.market.valuation_snapshot import ValuationSnapshotRepository
from scripts.maintenance import history_control

DAY = date(2025, 4, 30)
SYMBOL = "000001.SZ"
REST = "000002.SZ"


def prepare(c, folder):
    c.execute("""
        INSERT INTO raw.daily_bar(
            batch_id,source_name,source_type,source_priority,symbol,security_type,trade_date,
            adjust_type,open,high,low,close,limit_down,limit_up,raw_payload,row_hash)
        VALUES (812,'v','vendor',40,'000001.SZ','stock','2025-04-30','none',10,15,8,11,7,16,
                '{"n": 2}','daily');
        INSERT INTO raw.financial_payload(
            batch_id,source_name,symbol,dataset,report_key,report_date,raw_payload,row_hash)
        VALUES (812,'v','000001.SZ','income','annual','2025-04-30','{"old": 1}','before');
        INSERT INTO market.daily_bar(
            symbol,security_type,trade_date,adjust_type,open,high,low,close,source_name,
            quality_status,is_suspect,selected_raw_id,quality_score)
        VALUES ('000001.SZ','stock','2025-04-30','none',10,15,8,11,'v','trusted',false,1,100),
               ('000002.SZ','stock','2025-04-30','none',10,15,8,12,'v','manual_fixed',false,2,100);
        INSERT INTO market.adjustment_factor(symbol,trade_date,adjust_type,factor,source_name)
        VALUES ('000001.SZ','2025-04-30','qfq',1.000001,'v');
        INSERT INTO market.valuation_snapshot(symbol,trade_date,source_name,currency,close,
            total_shares,raw_payload)
        VALUES ('000001.SZ','2025-04-30','v','CNY',11,500,'{"source": "fixed"}');
        INSERT INTO fundamental.financial_indicator(symbol,report,ability,indicator_name,
            source_name,value) VALUES ('000001.SZ','2025','profit','net','v',123);
        INSERT INTO fundamental.financial_statement(symbol,statement_type,period,fiscal_year,
            fiscal_period,report_date,period_end,currency,source_name,metrics)
        VALUES ('000001.SZ','income','year',2024,'annual','2025-04-30','2024-12-31',
                'CNY','v','{"n": 2}');
        INSERT INTO fundamental.financial_statement_revision(
            symbol,statement_type,period,fiscal_year,fiscal_period,report_date,period_end,currency,
            source_name,metrics,revision_no,row_hash)
        SELECT symbol,statement_type,period,fiscal_year,fiscal_period,report_date,period_end,
            currency,source_name,metrics,1,'before' FROM fundamental.financial_statement;
    """)
    queries = {}
    for name in history.KEYS:
        file = (folder / f"{name}.parquet").as_posix()
        c.execute(f"COPY {name} TO '{file}' (FORMAT PARQUET, COMPRESSION UNCOMPRESSED)")
        queries[history.base(name)] = f"SELECT * FROM read_parquet('{file}')"
        queries[name] = history.visible(name)
    return queries


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    src, dst = tmp_path / "source.db", tmp_path / "control.db"
    engine = create_engine(f"duckdb:///{src}")
    initialize_database(engine)
    engine.dispose()
    with duckdb.connect(str(src)) as c:
        queries = prepare(c, tmp_path)
    with duckdb.connect() as c:
        c.execute(f"ATTACH '{src.as_posix()}' AS src (READ_ONLY)")
        c.execute(f"ATTACH '{dst.as_posix()}' AS dst")
        c.execute("COPY FROM DATABASE src TO dst (SCHEMA); USE dst")
        history_control.install(c, queries)
    with duckdb.connect(str(dst)) as c:
        views = history.definitions(c, "control")
        fingerprint = sealed_lake.fingerprint(views)
    monkeypatch.setattr(
        history, "receipt", lambda data: {"views": fingerprint, "views_sql": views}
    )
    engine = create_engine(f"duckdb:///{dst}")
    initialize_database(engine)
    yield engine
    engine.dispose()


def _bar(symbol=SYMBOL, price=11, selected=1):
    return RawDailyBar(id=selected, source_name="v", symbol=symbol, raw_symbol=symbol,
                       trade_date=DAY, adjust_type="none", security_type="stock",
                       open=Decimal(10), high=Decimal(15), low=Decimal(8), close=Decimal(price),
                       is_suspended=False)


def upsert(db, raw):
    DailyBarRepository().upsert_from_raw(
        db, raw_bar=raw, quality_status="trusted", is_suspect=False, quality_score=Decimal(100)
    )


def test_identical_and_manual_bars_do_not_leave_duplicate_hot_rows(catalog):
    with Session(catalog) as db:
        upsert(db, _bar())
        upsert(db, _bar(REST, 14, 30))
        db.commit()
        assert db.scalar(text("SELECT count(*) FROM market.daily_bar_hot")) == 0
        assert db.scalar(text("SELECT count(*) FROM control_history.masked")) == 0
        assert db.get(DailyBar, 2).close == 12
        upsert(db, _bar(price=13, selected=3))
        db.commit()
        assert db.get(DailyBar, 1).close == 13
        assert db.scalar(text("SELECT count(*) FROM market.daily_bar_hot")) == 1
    catalog.dispose()
    with Session(catalog) as db:
        assert db.get(DailyBar, 1).selected_raw_id == 3
        assert db.scalar(text("SELECT count(*) FROM market.daily_bar")) == 2
        assert db.scalar(text("SELECT close FROM control_history.daily_bar WHERE id=1")) == 11


def test_correction_conflict_rejection_and_rollback(catalog):
    repo = DailyBarRepository()
    key = dict(symbol=SYMBOL, trade_date=DAY, adjust_type="none")
    with Session(catalog) as db:
        repo.mark_rejected(db, **key)
        assert db.get(DailyBar, 1).quality_status == "rejected"
        db.rollback()
        assert db.get(DailyBar, 1).quality_status == "trusted"
        repo.mark_source_conflict(db, source_count=3, **key)
        db.commit()
        assert db.get(DailyBar, 1).source_count == 3
        repo.apply_manual_correction(db, daily_bar=db.get(DailyBar, 2),
                                     field_name="close", value=Decimal(14))
        db.commit()
        assert db.get(DailyBar, 2).close == 14


def test_valuation_partial_update_delete_and_reinsert(catalog):
    repo = ValuationSnapshotRepository()
    values = dict(symbol=SYMBOL, trade_date=DAY, source_name="v", currency="CNY",
                  close=Decimal("12.2"), raw_payload={"x": "y"})
    with Session(catalog) as db:
        repo.insert_research_rows(db, rows=[values])
        db.commit()
        row = db.get(ValuationSnapshot, 1)
        assert row.total_shares == 500 and row.close == Decimal("12.2")
        db.execute(delete(ValuationSnapshot).where(ValuationSnapshot.symbol == SYMBOL))
        db.commit()
        assert db.scalar(select(ValuationSnapshot)) is None
        repo.upsert_many(db, rows=[values])
        db.commit()
        assert db.scalar(select(ValuationSnapshot.id)) > 1


def test_statement_and_next_revision(catalog):
    from app.repositories.fundamental.revision import FinancialStatementRevisionRepository

    with Session(catalog) as db:
        row = db.get(FinancialStatement, 1)
        row.metrics = {"n": 3}
        db.commit()
        assert db.get(FinancialStatement, 1).metrics == {"n": 3}
        payload = {k: getattr(row, k) for k in (*history.STATEMENT_KEY,
                   "currency", "source_name", "metrics", "report_date", "period_end")}
        repo = FinancialStatementRevisionRepository()
        revision = repo.append(db, row=payload, revision_no=2, row_hash="changed", batch_id=9)
        db.commit()
        assert revision.id > 1
        assert db.get(FinancialStatementRevision, 1).row_hash == "before"
        assert [item.revision_no for item in repo.list_for_statement(
            db, **{k: payload[k] for k in history.STATEMENT_KEY})] == [1, 2]


def test_indicator_batch_and_adjustment_patch(catalog):
    with Session(catalog) as db:
        rows = [dict(symbol=sym, report="2025", ability="profit", indicator_name="net",
                     source_name="v", value=Decimal("42.0123456789")) for sym in (SYMBOL, REST)]
        q = insert(FinancialIndicator).values(rows)
        db.execute(q.on_conflict_do_update(
            index_elements=list(history.KEYS[history.INDICATOR]), set_={"value": q.excluded.value},
        ))
        table = writes.native_target(db, history.ADJUSTMENT, "b.version='v1'")
        db.execute(text(f"UPDATE {table} SET release_id='test' WHERE version='v1'"))
        db.commit()
        assert db.scalar(text("SELECT release_id FROM market.adjustment_factor")) == "test"
        assert db.get(FinancialIndicator, 1).value == Decimal("42.0123456789")
        assert db.scalar(text("SELECT count(*) FROM fundamental.financial_indicator")) == 2
        db.execute(update(FinancialIndicator).where(FinancialIndicator.symbol == REST)
                   .values(value=10))
        db.rollback()

        assert db.scalar(text("SELECT count(*) FROM market.adjustment_factor_hot")) == 0
        assert db.scalar(text("SELECT count(*) FROM control_history.adjustment_labels")) == 1


def test_conflicting_business_key_on_untouched_cold_row_is_atomic(catalog):
    with Session(catalog) as db:
        db.execute(update(DailyBar).where(DailyBar.id == 1).values(symbol=REST))
        with pytest.raises(ValueError, match="conflicting historical key"):
            db.commit()
        db.rollback()
    with Session(catalog) as db:
        assert db.get(DailyBar, 1).symbol == SYMBOL
        assert db.get(DailyBar, 2).symbol == REST
        assert db.scalar(text("SELECT count(*) FROM control_history.masked")) == 0


def test_rebuild_and_release_metadata_keep_only_changed_factors(catalog):
    from app.services.adjustment_build import AdjustmentBuildService

    sql = "SELECT factor,release_id,updated_at FROM market.adjustment_factor WHERE id=1"
    with Session(catalog) as db:
        from app.repositories.market.adjustment_factor import AdjustmentFactorRepository

        repo = AdjustmentFactorRepository()
        for label in ("old", "first", "first"):
            repo.assign_release(db, source_name="v", version="v1", release_id=label)
        assert db.scalar(text("SELECT count(*) FROM market.adjustment_factor_hot")) == 0
        db.commit()
        original = db.execute(text(sql)).one()
        assert original[:2] == (Decimal("1.000001"), "first")
        table = writes.native_target(db, history.ADJUSTMENT, "b.id=1")
        db.execute(text(f"UPDATE {table} SET release_id=NULL WHERE id=1"))
        db.rollback()
        assert db.execute(text(sql)).one() == original
        result = AdjustmentBuildService().rebuild_qfq(db, source_name="v", release_id="second")
        assert result.factor_rows == 2
        assert db.execute(text(sql)).one()[:2] == (1, "second")
        assert db.scalar(text("SELECT count(*) FROM market.adjustment_factor_hot")) == 2
        assert db.scalar(text("SELECT count(*) FROM control_history.adjustment_labels")) == 0
        table = writes.native_target(db, history.ADJUSTMENT, "b.id=1")
        db.execute(text(f"UPDATE {table} SET release_id=NULL, factor=1.000001 WHERE id=1"))
        db.commit()
        assert db.execute(text(sql)).one()[:2] == (Decimal("1.000001"), None)
        assert db.scalar(text("SELECT count(*) FROM market.adjustment_factor_hot")) == 1
        assert db.scalar(text("SELECT count(*) FROM control_history.adjustment_labels")) == 1


def _raw_input(selected=1, symbol=SYMBOL, price=11):
    row = _bar(symbol, price, selected)
    row.batch_id, row.source_type, row.source_priority = 1, "vendor", 40
    row.limit_down, row.limit_up = Decimal("7"), Decimal("16")
    return row


def test_bulk_recovery_handles_old_manual_and_new_rows(catalog):
    from app.models.market import TradingCalendar
    from app.models.raw import ImportBatch
    from app.services.hithink_dump_collection import HithinkDumpCollectionService

    with Session(catalog) as db:
        db.add(ImportBatch(batch_no="test", source_name="v", source_type="vendor",
                           dataset="daily_bar", status="success", request_params={}))
        db.add(TradingCalendar(exchange="SZ", trade_date=DAY, is_open=True))
        db.add_all([_raw_input(10, price=13), _raw_input(11, REST, 14),
                    _raw_input(12, "000003.SZ", 14)])
        db.commit()
        service = HithinkDumpCollectionService()
        for _ in range(2):
            service.build_market_daily(db, batch_no="test")
            assert db.get(DailyBar, 1).close == 13
            assert db.get(DailyBar, 2).close == 12
            assert db.scalar(text("SELECT count(*) FROM market.daily_bar")) == 3
            assert db.scalar(text("SELECT count(*) FROM market.daily_bar_hot")) == 2


def test_scoped_repairs_keep_other_rows_cold(catalog, monkeypatch):
    from datetime import UTC, datetime

    from sqlalchemy.orm import sessionmaker

    from app.database import session
    from app.models.market import Security, TradingCalendar
    from scripts.maintenance import backfill_price_limits, backfill_special_treatment

    monkeypatch.setattr(session, "SessionLocal", sessionmaker(catalog))
    with Session(catalog) as db:
        db.add(TradingCalendar(exchange="SH", trade_date=DAY, is_open=True))
        db.add(Security(symbol=REST, security_type="stock", exchange="SZ", name="*ST样例"))
        db.commit()
        assert backfill_price_limits._run(5) == 0
        assert db.get(DailyBar, 1).limit_up == 16
        assert db.get(DailyBar, 1).limit_down == 7
        assert db.scalar(text("SELECT count(*) FROM market.daily_bar_hot")) == 1
        backfill_special_treatment.backfill(db, target=DAY,
                                            observed_at=datetime(2025, 5, 1, tzinfo=UTC))
        assert db.get(DailyBar, 2).special_treatment_status is not None
        assert db.scalar(text("SELECT count(*) FROM market.daily_bar_hot")) == 2


def test_warm_export_keeps_logical_names_and_no_physical_duplicates(catalog, tmp_path, monkeypatch):
    from app.repositories.warm_layer import WarmLayerStore
    from scripts.maintenance import export_warm_layer as export

    catalog.dispose()
    warm = tmp_path / "warm"
    db_path = tmp_path / "control.db"
    monkeypatch.setattr(export, "EXPORT_TABLES", [
        ("raw", "daily_bar", "trade_date"), ("raw", "financial_payload", "report_date"),
        ("market", "daily_bar", "trade_date"), ("market", "adjustment_factor", "trade_date"),
        ("fundamental", "financial_statement", "report_date"),
    ])
    args = ["--db-path", str(db_path), "--warm-root", str(warm / "exported"), "--release-tag"]
    assert export.main([*args, "base"]) == 0
    with Session(catalog) as db:
        upsert(db, _bar(price=14, selected=3))
        table = writes.native_target(db, history.ADJUSTMENT, "b.id=1")
        db.execute(text(f"UPDATE {table} SET release_id='release' WHERE id=1"))
        db.commit()
    catalog.dispose()
    assert export.main([*args, "release", "--base-release-tag", "base"]) == 0
    with WarmLayerStore(warm).connect(db_path, release_tag="release") as c:
        assert c.execute("SELECT close FROM market.daily_bar WHERE id=1").fetchone() == (14,)
        assert c.execute("SELECT release_id FROM market.adjustment_factor").fetchone() == (
            "release",
        )
        for name in history.KEYS:
            assert c.execute(f"SELECT count(*) FROM {name}").fetchone()[0] > 0
            with pytest.raises(duckdb.CatalogException):
                c.execute(f"SELECT * FROM {name}_hot")


def test_changed_projection_fails_closed(catalog, tmp_path):
    catalog.dispose()
    with duckdb.connect(str(tmp_path / "control.db")) as c:
        assert history.validate(c, "control", tmp_path)
        c.execute("CREATE OR REPLACE VIEW market.daily_bar AS SELECT * FROM market.daily_bar_hot")
        with pytest.raises(ValueError, match="changed control history.*market\\.daily_bar"):
            history.validate(c, "control", tmp_path)
    from scripts.maintenance import export_warm_layer

    root = tmp_path / "warm/exported"
    assert export_warm_layer.main([
        "--db-path", str(tmp_path / "control.db"),
        "--warm-root", str(root), "--release-tag", "invalid",
    ]) == 1
    assert not (root / "invalid").exists()


def test_incomplete_or_replaced_control_cannot_open(tmp_path, catalog):
    catalog.dispose()
    retired = tmp_path / ".retiring-v4c"
    retired.mkdir()
    missing = tmp_path / "unopened.db"
    with pytest.raises(RuntimeError, match="switch unfinished"):
        create_engine(f"duckdb:///{missing}").connect()
    assert not missing.exists()
    retired.rmdir()
    with duckdb.connect(str(tmp_path / "control.db")) as c:
        c.execute("DROP TABLE control_history.adjustment_labels")
        with pytest.raises(ValueError, match="incomplete control history"):
            history.validate(c, "control", tmp_path)
    with pytest.raises(ValueError, match="incomplete control history"):
        catalog.connect()
    (tmp_path / "shared-v4c-transition.json").write_text("{}")
    missing_control = tmp_path / "stock_master.duckdb"
    with pytest.raises(RuntimeError, match="missing published control"):
        create_engine(f"duckdb:///{missing_control}").connect()
    assert not missing_control.exists()
    (tmp_path / "source.db").rename(missing_control)
    with pytest.raises(ValueError, match="missing after publication"):
        create_engine(f"duckdb:///{missing_control}").connect()
    research = create_engine(f"duckdb:///{tmp_path / 'research.duckdb'}")
    with research.begin() as conn:
        conn.execute(text("CREATE SCHEMA strategy"))
        assert conn.scalar(text("SELECT current_database()")) == "research"
    research.dispose()


def test_legacy_missing_unique_index_or_default_rejected():
    with duckdb.connect() as c:
        c.execute("""CREATE SCHEMA market;
            CREATE TABLE market.daily_bar_hot(
                id BIGINT, symbol VARCHAR, trade_date DATE, adjust_type VARCHAR);
            CREATE UNIQUE INDEX rowid_key ON market.daily_bar_hot(id)
        """)
        with pytest.raises(ValueError, match="missing unique key"):
            history_control._check_writer(c, "memory", history.DAILY)
        c.execute("CREATE UNIQUE INDEX k ON market.daily_bar_hot(symbol,trade_date,adjust_type)")
        with pytest.raises(ValueError, match="sequence default"):
            history_control._check_writer(c, "memory", history.DAILY)


def test_concurrent_promotions_never_publish_two_versions(catalog):
    with Session(catalog) as first, Session(catalog) as second:
        upsert(first, _bar(price=14, selected=3))
        upsert(second, _bar(price=13, selected=4))
        first.commit()
        with pytest.raises(Exception, match="(?i)conflict|duplicate|constraint"):
            second.commit()
        second.rollback()
    catalog.dispose()
    with Session(catalog) as db:
        assert db.get(DailyBar, 1).close == 14
        assert db.scalar(text("SELECT count(*) FROM market.daily_bar_hot")) == 1
        assert db.scalar(text("SELECT count(*) FROM control_history.masked")) == 1
        assert db.scalar(text("SELECT count(*) FROM market.daily_bar")) == 2


def test_raw_bulk_api_and_new_statements_use_one_write_location(catalog, tmp_path):
    from app.models.raw.financial import RawFinancialPayload
    from app.repositories.raw.daily_bar_import import RawDailyBarImportRepository

    raw = RawDailyBarImportRepository()
    with Session(catalog) as db:
        assert not raw.add_daily_bar_if_changed(db, _raw_input(selected=9))
        item = RawFinancialPayload(
            batch_id=9, source_name="v", symbol=SYMBOL, dataset="income", report_key="annual",
            report_date=DAY, raw_payload={"changed": True}, row_hash="later",
        )
        db.add(item)
        db.commit()
        assert item.id > 1
        assert db.scalar(text("SELECT count(*) FROM raw.financial_payload_hot")) == 1
        assert db.get(RawFinancialPayload, 1).raw_payload == {"old": 1}
    catalog.dispose()
    dump = tmp_path / "dump.parquet"
    with duckdb.connect(str(tmp_path / "control.db")) as c:
        c.execute("""
            COPY (SELECT '600000.SH' thscode, 'CNY' currency, '1d' AS "interval",
                  'none' adjusted, epoch_ms('2025-04-30'::TIMESTAMP)-28800000 date_ms,
                  10.0::DOUBLE open_price, 11.0::DOUBLE high_price, 9.0::DOUBLE low_price,
                  10.25::DOUBLE close_price, 200::DOUBLE volume, 2050::DOUBLE turnover)
            TO ? (FORMAT PARQUET, COMPRESSION UNCOMPRESSED)
        """, [str(dump)])
        for batch in (60, 61):
            raw.bulk_import_hithink_daily_dump(c, batch_id=batch, source_name="v",
                                               source_type="vendor", path=dump)
        assert c.execute("SELECT count(*) FROM raw.daily_bar_hot").fetchone() == (1,)
        assert c.execute("SELECT count(*) FROM raw.daily_bar").fetchone() == (2,)
        assert c.execute("SELECT count(*) FROM market.daily_bar_hot").fetchone() == (0,)


def test_prepared_keys_cleared_on_rollback_and_commit(catalog):
    with Session(catalog) as db:
        repo = DailyBarRepository()
        for finish in (db.rollback, db.commit):
            repo.prepare_upserts(db, [_bar(), _bar(REST)])
            upsert(db, _bar())
            finish()
            assert db.scalar(text("SELECT count(*) FROM market.daily_bar_hot")) == 0
        upsert(db, _bar(price=15, selected=3))
        db.commit()
        assert db.scalar(text("SELECT count(*) FROM market.daily_bar WHERE id=1")) == 1
        assert db.get(DailyBar, 1).close == 15


def _copy_raw(row, batch, **changes):
    data = {c.name: getattr(row, c.name) for c in row.__table__.columns
            if c.name not in ("id", "batch_id", "imported_at")}
    return type(row)(batch_id=batch, **(data | changes))


def test_raw_receipts_keep_observations_and_exact_bytes_across_corrections(catalog):
    from app.models.raw.financial import RawFinancialPayload

    with Session(catalog) as db:
        bar, statement = db.get(RawDailyBar, 1), db.get(RawFinancialPayload, 1)
        daily = _copy_raw(bar, 900)
        financial = _copy_raw(statement, 901)
        other = _copy_raw(statement, 902, raw_payload={"old": 2})
        # The third row has the same supplier hash but genuinely different bytes.
        db.add_all([daily, financial, other])
        db.flush()
        day_id, financial_id, changed_id = daily.id, financial.id, other.id
        clock = db.scalar(select(RawDailyBar.imported_at).where(RawDailyBar.id == day_id))
        assert clock is not None
        db.commit()
        assert db.scalar(text("SELECT count(*) FROM raw.daily_bar_hot")) == 0
        assert db.scalar(text("SELECT count(*) FROM raw.financial_payload_hot")) == 1
        assert db.scalar(text("SELECT count(*) FROM control_history.raw_receipts")) == 2
        assert db.get(RawDailyBar, day_id).batch_id == 900
        assert db.get(RawDailyBar, day_id).imported_at == clock
        assert db.get(RawFinancialPayload, financial_id).raw_payload == {"old": 1}
        assert db.get(RawFinancialPayload, changed_id).raw_payload == {"old": 2}
        db.get(RawDailyBar, 1).close = 14
        db.delete(db.get(RawFinancialPayload, 1))
        db.commit()
        assert db.get(RawDailyBar, 1).close == 14
        assert db.get(RawDailyBar, day_id).close == 11
        assert db.get(RawFinancialPayload, financial_id).raw_payload == {"old": 1}
        assert db.scalar(text("SELECT count(*) FROM control_history.raw_receipts")) == 0


def test_new_body_is_stored_once_and_a_rolled_back_receipt_is_not_reused(catalog):
    from app.models.raw.financial import RawFinancialPayload

    with Session(catalog) as db:
        row = db.get(RawFinancialPayload, 1)
        copies = [_copy_raw(row, i, row_hash="v2", raw_payload={"new": 2})
                  for i in (200, 201, 202)]
        db.add_all(copies)
        db.commit()
        assert db.scalar(text("SELECT count(*) FROM raw.financial_payload")) == 4
        assert db.scalar(text("SELECT count(*) FROM raw.financial_payload_hot")) == 1
        assert db.scalar(text("SELECT count(*) FROM control_history.raw_receipts")) == 2
        db.add(_copy_raw(copies[0], 203))
        db.flush()
        db.rollback()
        assert db.scalar(text("SELECT count(*) FROM raw.financial_payload")) == 4
        db.delete(copies[1])
        db.commit()
        assert db.scalar(text("SELECT count(*) FROM raw.financial_payload")) == 3
        assert db.scalar(text("SELECT count(*) FROM control_history.raw_receipts")) == 1


def test_raw_upsert_preserves_other_batches_and_rollback(catalog):
    from app.database.history_writes import native_target

    def change(db, index, batch, close):
        row = db.get(RawDailyBar, index)
        data = {column.name: getattr(row, column.name) for column in row.__table__.columns}
        statement = insert(RawDailyBar.__table__).values(data | {"batch_id": batch, "close": close})
        db.execute(statement.on_conflict_do_update(
            index_elements=["id"], set_={"close": statement.excluded.close}
        ))

    with Session(catalog) as db:
        with pytest.raises(ValueError, match="preserve receipts"):
            native_target(db, "raw.daily_bar", "true")
        rows = [_copy_raw(db.get(RawDailyBar, 1), 905) for _ in range(2)]
        db.add_all(rows)
        db.commit()
        assert db.scalar(text("SELECT count(*) FROM control_history.raw_receipts")) == 2
        change(db, 1, 812, 14)
        db.rollback()
        assert db.get(RawDailyBar, 1).close == 11
        assert db.scalar(text("SELECT count(*) FROM control_history.raw_receipts")) == 2
        change(db, 2, 905, 13)
        db.commit()
        assert db.get(RawDailyBar, 2).close == 13
        assert db.get(RawDailyBar, 1).close == 11
        change(db, 1, 812, 14)
        db.commit()
    catalog.dispose()
    with Session(catalog) as db:
        rows = db.execute(text("SELECT id, batch_id, close FROM raw.daily_bar ORDER BY id")).all()
        assert rows == [(1, 812, 14), (2, 905, 13), (3, 905, 11)]


@pytest.mark.parametrize("delete_owner", [False, True])
def test_raw_writers_reject_stale_owner_snapshots(catalog, delete_owner):
    with Session(catalog) as old, Session(catalog) as incoming:
        owner = old.get(RawDailyBar, 1)
        incoming.add(_copy_raw(incoming.get(RawDailyBar, 1), 914))
        incoming.flush()
        if delete_owner:
            incoming.commit()
            old.delete(owner)
        else:
            owner.close = 14
        with pytest.raises(Exception, match="(?i)conflict"):
            old.flush()
        old.rollback()
        if not delete_owner:
            incoming.commit()
    catalog.dispose()
    with Session(catalog) as db:
        assert db.execute(text("SELECT id, close FROM raw.daily_bar ORDER BY id")).all() == [
            (1, 11), (2, 11)
        ]
        assert db.scalar(text("SELECT count(*) FROM control_history.raw_receipts")) == 1


def test_orphan_receipt_never_silently_returns_null_payload(catalog):
    with Session(catalog) as db:
        db.execute(text("""
            INSERT INTO control_history.raw_receipts
            VALUES ('raw.daily_bar',22,12,1000,current_timestamp)
        """))
        with pytest.raises(Exception, match="missing raw body"):
            db.execute(text("SELECT raw_payload FROM raw.daily_bar WHERE batch_id=1000")).all()
        db.rollback()


def test_missing_hash_exact_bytes_and_changed_batch_only(catalog):
    with Session(catalog) as db:
        original = db.get(RawDailyBar, 1)
        db.add_all([_copy_raw(original, i, row_hash=None) for i in (199, 200)])
        db.commit()
        assert db.scalar(text("SELECT count(*) FROM control_history.raw_receipts")) == 1
        db.get(RawDailyBar, 3).batch_id = 201
        db.commit()
        assert db.get(RawDailyBar, 3).batch_id == 201
        assert db.get(RawDailyBar, 2).batch_id == 199
        assert db.scalar(text("SELECT count(*) FROM control_history.raw_receipts")) == 1


@pytest.mark.parametrize("direct", [False, True])
def test_future_receipt_id_cannot_be_overwritten_by_sequence(catalog, tmp_path, direct):
    from app.repositories.raw.daily_bar_import import RawDailyBarImportRepository

    with Session(catalog) as db:
        db.add(_copy_raw(db.get(RawDailyBar, 1), 700, id=2))
        db.commit()
        assert db.scalar(text("SELECT count(*) FROM control_history.raw_receipts")) == 1
        if not direct:
            db.add(_copy_raw(db.get(RawDailyBar, 1), 701, close=14))
            with pytest.raises(ValueError, match="conflicting historical receipt"):
                db.commit()
            db.rollback()
    catalog.dispose()
    with duckdb.connect(str(tmp_path / "control.db")) as c:
        if direct:
            path = tmp_path / "dump.parquet"
            c.execute("""
                COPY (SELECT '600000.SH' thscode, 'CNY' currency, '1d' AS "interval",
                      'none' adjusted, epoch_ms('2025-04-30'::TIMESTAMP)-28800000 date_ms,
                      10.0::DOUBLE open_price, 11.0::DOUBLE high_price, 9.0::DOUBLE low_price,
                      10.25::DOUBLE close_price, 200::DOUBLE volume, 2050::DOUBLE turnover)
                TO ? (FORMAT PARQUET, COMPRESSION UNCOMPRESSED)
            """, [str(path)])
            with pytest.raises(duckdb.Error, match="conflicting historical receipt"):
                RawDailyBarImportRepository().bulk_import_hithink_daily_dump(
                    c, batch_id=701, source_name="v", source_type="vendor", path=path,
                )
        rows = c.execute("SELECT id, batch_id, close FROM raw.daily_bar ORDER BY id").fetchall()
        assert rows == [(1, 812, 11), (2, 700, 11)]


def test_implicit_id_conflict_cannot_change_an_existing_receipt(catalog):
    with Session(catalog) as db:
        owner = db.get(RawDailyBar, 1)
        db.add_all([_copy_raw(owner, 910 + key, id=key, close=13) for key in (2, 3)])
        db.commit()
        assert db.scalar(text("SELECT count(*) FROM control_history.raw_receipts")) == 1
        data = {c.name: getattr(owner, c.name) for c in owner.__table__.columns if c.name != "id"}
        stmt = insert(RawDailyBar.__table__).values(data | {"batch_id": 914, "close": 14})
        with pytest.raises(ValueError, match="require explicit IDs"):
            db.execute(stmt.on_conflict_do_update(
                index_elements=["id"], set_={"close": stmt.excluded.close}
            ))
        db.rollback()
    catalog.dispose()
    with Session(catalog) as db:
        assert db.get(RawDailyBar, 2).close == 13
        assert db.get(RawDailyBar, 3).close == 13
        assert db.scalar(text("SELECT count(*) FROM control_history.raw_receipts")) == 1
