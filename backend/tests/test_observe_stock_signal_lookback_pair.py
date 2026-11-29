from datetime import UTC, datetime, time, timedelta

import duckdb
import pytest
from sqlalchemy import create_engine, text

from app.models.raw import ImportBatch, RawVendorSnapshot
from scripts.research import observe_stock_signal_lookback_pair as forward


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    start = datetime.now(forward.SHANGHAI).date() - timedelta(days=60)
    target = start + timedelta(days=forward.LOOKBACK)
    monkeypatch.setattr(forward, "WARMUP_START", start)
    monkeypatch.setattr(forward, "FIRST_TARGET", target)
    path = tmp_path / "witness.duckdb"
    engine = create_engine(f"duckdb:///{path.as_posix()}")
    try:
        with engine.begin() as sql:
            sql.execute(text("CREATE SCHEMA raw"))
            sql.execute(text("CREATE SEQUENCE raw.raw_import_batch_id_seq"))
            sql.execute(text("CREATE SEQUENCE raw.raw_vendor_snapshot_id_seq"))
            ImportBatch.__table__.create(sql)
            RawVendorSnapshot.__table__.create(sql)
    finally:
        engine.dispose()
    capture = datetime.combine(target, time(9, 11), forward.SHANGHAI)
    with duckdb.connect(path) as db:
        db.execute("""
            CREATE SCHEMA market;
            CREATE TABLE market.trading_calendar(exchange VARCHAR, trade_date DATE, is_open BOOL);
            CREATE TABLE market.corporate_action(
                symbol VARCHAR, ex_date DATE, created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ
            );
        """)
        _calendar(db, start, 0, forward.LOOKBACK + 3)
        db.execute("""
            INSERT INTO raw.import_batch (
                id, batch_no, source_name, source_type, dataset, started_at, finished_at, status
            ) VALUES (700, 'source-batch', 'source', 'file', 'daily_bar', ?, ?, 'success')
        """, [capture - timedelta(days=30), capture - timedelta(minutes=1)])
        db.execute("""
            CREATE TABLE raw.daily_bar AS
            SELECT i*4+n+1 AS id, 700 AS batch_id, 'source' AS source_name,
                   '60000' || (n+1) || '.SH' AS symbol, ?::DATE+i::INT AS trade_date,
                   'stock' AS security_type, 'none' AS adjust_type,
                   10::DECIMAL(18,4) AS open, 11::DECIMAL(18,4) AS high,
                   9::DECIMAL(18,4) AS low, 10::DECIMAL(18,4) AS close,
                   10000000::DECIMAL(24,4) AS volume, 60000000::DECIMAL(24,4) AS amount,
                   timezone('Asia/Shanghai', trade_date::TIMESTAMP + INTERVAL 16 HOUR)
                       AS imported_at
            FROM range(21) dates(i), range(4) stocks(n)
        """, [start])
        db.execute("""
            CREATE TABLE market.daily_bar AS
            SELECT * EXCLUDE (id, batch_id, imported_at), id AS selected_raw_id,
                   imported_at + interval 1 hour AS created_at,
                   imported_at + interval 1 hour AS updated_at, 'trusted' AS quality_status,
                   false AS is_suspect, false AS is_suspended
            FROM raw.daily_bar
        """)
    return path, start, capture


def _calendar(db, start, begin, end):
    db.execute("""
        INSERT INTO market.trading_calendar
        SELECT exchange, ?::DATE+i::INT, TRUE
        FROM (VALUES ('SH'), ('SZ')) AS e(exchange), range(?,?) AS offsets(i)
    """, [start, begin, end])


def _clock(monkeypatch, *times):
    stamps = iter(times)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(stamps).astimezone(tz)

    monkeypatch.setattr(forward, "datetime", Clock)


def test_real_storage_can_extend_reference_calendar_without_changing_frozen_seats(
    seeded, monkeypatch,
):
    path, start, capture = seeded
    execution = capture.date()
    with monkeypatch.context() as read:
        _clock(read, capture, capture + timedelta(seconds=1))
        payload = forward._capture(path, execution)
    assert payload["shared_pool"] == 4 and payload["batch_count"] == 1
    assert len(payload["reference"]) == 3
    assert all(len(ids) == forward.LOOKBACK for ids in payload["candidate_raw_ids"].values())

    original_create = forward.RawDailyBarImportRepository.create_batch

    def rollback_clock(*args, **kwargs):
        batch = original_create(*args, **kwargs)
        batch.started_at = capture - timedelta(seconds=1)
        return batch

    with monkeypatch.context() as transaction:
        transaction.setattr(forward.RawDailyBarImportRepository, "create_batch", rollback_clock)
        with pytest.raises(ValueError, match="clock moved behind"):
            forward._store(path, payload)

    # A transaction failure must leave neither half of the witness.
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic finish error")

    with monkeypatch.context() as transaction:
        transaction.setattr(forward.RawDailyBarImportRepository, "finish_batch", fail)
        with pytest.raises(RuntimeError, match="synthetic finish error"):
            forward._store(path, payload)
    with forward._open_read(path) as db:
        assert forward.audit(db, datetime.now(UTC))["witnessed_slots"] == 0

    forward._store(path, payload)
    forward._store(path, {**payload, "shared_price_sha256": "f" * 64})
    with forward._open_read(path) as db:
        report = forward.audit(db, datetime.now(UTC))
        assert report["witnessed_slots"] == 1
        assert report["slots"][0]["status"] == "awaiting_reference_calendar"
        assert report["slots"][0]["witness"] == payload
        preopen_budget = report["slots"][0]["one_lot_budget"]
        assert preopen_budget["fee_date"] == execution
        assert "touch" not in preopen_budget["groups"][20]
        assert db.execute("SELECT count(*) FROM raw.vendor_snapshot").fetchone() == (1,)

    with duckdb.connect(path) as db:
        _calendar(db, start, forward.LOOKBACK + 3, forward.LOOKBACK + 5)
        # The trusted history can be replaced. Only the forward labels may be read by evaluation.
        db.execute("DELETE FROM market.daily_bar")

    def unexpected_freeze(*args, **kwargs):
        pytest.fail("stored-pair evaluation attempted to rank the current market history")

    monkeypatch.setattr(forward, "freeze_pair", unexpected_freeze)
    with forward._open_read(path) as db:
        report = forward.audit(db, datetime.now(UTC))
    row = report["slots"][0]
    assert row["status"] == "reference_labels_checked"
    assert row["label_evidence"]["policy"] == "selected_postclose_raw_v1"
    assert (row["one_lot_budget"]["groups"][20]["candidates"]
            == preopen_budget["groups"][20]["candidates"])
    assert row["one_lot_budget"]["groups"][20]["touch"][1] == {"known": 0, "hit": 0}
    assert report["complete_price_pairs"] == {1: 0, 5: 0}
    assert [[s["symbol"], str(s["technical_limit"])] for s in row["groups"][20]["candidates"]] == (
        payload["candidates"]["20"]
    )
    assert report["orders"] == report["fills"] == []

    with duckdb.connect(path) as db:
        db.execute("UPDATE raw.daily_bar SET imported_at=imported_at - INTERVAL 1 HOUR WHERE id=1")
    with forward._open_read(path) as db:
        with pytest.raises(ValueError, match="candidate raw or batch link"):
            forward.audit(db, datetime.now(UTC))


def test_capture_refuses_at_deadline_and_filters_late_completed_batch(seeded, monkeypatch):
    path, _, capture = seeded
    execution = capture.date()
    deadline = datetime.combine(execution, time(9, 15), forward.SHANGHAI)
    with monkeypatch.context() as clock:
        _clock(clock, capture, deadline)
        with pytest.raises(ValueError, match="did not finish on time"):
            forward._capture(path, execution)
    with duckdb.connect(path) as db:
        db.execute("UPDATE raw.import_batch SET finished_at=? WHERE id=700", [capture])
    with monkeypatch.context() as clock:
        _clock(clock, capture, capture + timedelta(seconds=1))
        assert forward._capture(path, execution) is None


def test_schedule_preserves_first_date_and_rejects_conflicting_calendar(seeded):
    path, _, capture = seeded
    with forward._open_read(path) as db:
        as_of = capture - timedelta(days=1)
        report = forward.audit(db, as_of)
        assert [(r["execution"], r["status"]) for r in report["slots"]] == [
            (capture.date(), "awaiting_preopen_read"), (None, "calendar_pending"),
            (None, "calendar_pending"), (None, "calendar_pending"),
        ]
    with duckdb.connect(path) as db:
        db.execute("DELETE FROM market.trading_calendar WHERE exchange='SH' AND trade_date=?",
                   [capture.date()])
    with forward._open_read(path) as db:
        with pytest.raises(ValueError, match="calendar conflicts"):
            forward.audit(db, as_of)
