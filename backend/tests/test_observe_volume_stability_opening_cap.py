from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest

from scripts.research import observe_etf_trend, observe_volume_stability_opening_cap as observe

SIGNAL = observe.FIRST_SIGNAL
OPENING = observe.FIRST_OPEN
AFTER_CLOSE = datetime(2026, 12, 11, 16, 30, tzinfo=observe.SHANGHAI)
VALID_PREOPEN = datetime(2026, 12, 14, 8, 45, tzinfo=observe.SHANGHAI)


@pytest.fixture
def market(tmp_path: Path) -> Path:
    path = tmp_path / "stock_master.duckdb"
    days = [SIGNAL - timedelta(days=offset) for offset in range(40)]
    inputs = sorted(day for day in days if day.weekday() < 5)[-20:]
    with duckdb.connect(path) as db:
        db.execute("""
            CREATE SCHEMA market;
            CREATE SCHEMA raw;
            CREATE TABLE market.trading_calendar (exchange VARCHAR, trade_date DATE, is_open BOOL);
            CREATE TABLE input_days (day_index BIGINT, trade_date DATE);
        """)
        db.executemany("INSERT INTO input_days VALUES (?,?)", enumerate(inputs, start=1))
        db.executemany("INSERT INTO market.trading_calendar VALUES (?,?,true)",
                       [(exchange, day) for exchange in ("SH", "SZ") for day in [*inputs, OPENING]])
        db.execute("""
            CREATE TABLE raw.import_batch AS
            SELECT day_index AS id, 't-' || day_index AS batch_no, 'feed' AS source_name,
                'success' AS status,
                timezone('Asia/Shanghai', trade_date::TIMESTAMP + INTERVAL '15:55') AS started_at,
                timezone('Asia/Shanghai', trade_date::TIMESTAMP + INTERVAL '16:04') AS finished_at
            FROM input_days;

            CREATE TABLE raw.daily_bar AS
            SELECT day_index * 100 + i AS id, day_index AS batch_id, 'feed' AS source_name,
                '6000' || lpad(i::VARCHAR, 2, '0') || '.SH' AS symbol, trade_date,
                'stock' AS security_type, 'none' AS adjust_type, false AS is_suspended,
                'normal' AS special_treatment_status, 'row-' || day_index || '-' || i AS row_hash,
                timezone('Asia/Shanghai', trade_date::TIMESTAMP + INTERVAL '16:00') AS imported_at,
                10.0130::DECIMAL(18,4) AS open, 11::DECIMAL(18,4) AS high,
                9::DECIMAL(18,4) AS low, 10.0130::DECIMAL(18,4) AS close,
                (100 + ((day_index % 2) * i))::DECIMAL(24,4) AS volume,
                60000000::DECIMAL(24,4) AS amount
            FROM input_days CROSS JOIN range(1,12) symbols(i);

            CREATE TABLE market.daily_bar AS
            SELECT id AS selected_raw_id, id, source_name, symbol, trade_date, security_type,
                adjust_type, is_suspended, special_treatment_status, open, high, low, close,
                volume, amount, 'trusted' AS quality_status, false AS is_suspect,
                timezone('Asia/Shanghai', trade_date::TIMESTAMP + INTERVAL '16:05') AS created_at,
                timezone('Asia/Shanghai', trade_date::TIMESTAMP + INTERVAL '16:06') AS updated_at
            FROM raw.daily_bar;
        """)
    return path


def _plan(path: Path) -> dict:
    with observe._open_read(path) as db:
        return observe._capture_plan(db, observe.slots(db)[0], VALID_PREOPEN)


def test_capture_ranks_original_pool_and_freezes_only_first_cash_orders(market):
    plan = _plan(market)
    assert plan["eligible_stock_count"] == 11
    picks = plan["candidates"]
    assert [r["symbol"] for r in picks] == [f"6000{i:02}.SH" for i in range(1, 11)]
    assert all(len(r["selected_raw_ids"]) == 20 for r in picks)
    assert picks[0]["baseline_buy_ceiling"] == "11.01"
    assert picks[0]["protected_buy_ceiling"] == "10.21"
    arms = plan["initial_frozen_orders"]
    assert len(arms["baseline"]["buys"]) == len(arms["protected"]["buys"]) == 10
    assert arms["baseline"]["order_sha256"] != arms["protected"]["order_sha256"]
    for original, candidate in zip(
        arms["baseline"]["buys"], arms["protected"]["buys"], strict=True,
    ):
        assert original[:2] == candidate[:2]
        assert original[3] == candidate[3]
        assert original[2] == Decimal("11.01")
        assert candidate[2] == Decimal("10.21")


@pytest.mark.parametrize("corruption", [
    "UPDATE raw.daily_bar SET symbol='600099.SH' WHERE id=2011",
    "UPDATE raw.daily_bar SET trade_date=trade_date-1 WHERE id=2011",
    "UPDATE raw.daily_bar SET amount=amount+1 WHERE id=2011",
    "UPDATE raw.daily_bar SET special_treatment_status='st' WHERE id=2011",
    "UPDATE raw.daily_bar SET special_treatment_status=NULL WHERE id=2011",
    "UPDATE raw.daily_bar SET is_suspended=true WHERE id=2011",
    "UPDATE raw.import_batch SET finished_at=TIMESTAMPTZ '2026-12-14T09:00:00+08:00' WHERE id=20",
    "UPDATE market.daily_bar SET updated_at=TIMESTAMPTZ '2026-12-14T08:46:00+08:00' WHERE id=2011",
    "UPDATE market.daily_bar SET updated_at=TIMESTAMPTZ '2026-12-11T15:58:00+08:00' WHERE id=2011",
])
def test_missing_evidence_in_original_pool_blocks_instead_of_replacing(market, corruption):
    with duckdb.connect(market) as db:
        db.execute(corruption)
        assert len(observe.score_snapshot(db, SIGNAL)) == 11
    with pytest.raises(ValueError, match="lacks auditable inputs"):
        _plan(market)


def test_clock_and_calendar_fail_closed(market):
    with observe._open_read(market) as db:
        slot = observe.slots(db)[0]
    for invalid in (observe._close_time(SIGNAL), observe._deadline(OPENING),
                    AFTER_CLOSE.replace(tzinfo=None)):
        with pytest.raises(ValueError, match="pre-auction window"):
            observe._verify_clock(slot, invalid, invalid)
    with pytest.raises(ValueError, match="pre-auction window"):
        observe._verify_clock(slot, VALID_PREOPEN, AFTER_CLOSE)
    with duckdb.connect(market) as db:
        db.execute("UPDATE market.trading_calendar SET trade_date=trade_date+1 "
                   "WHERE exchange='SZ' AND trade_date=?", [OPENING])
        with pytest.raises(ValueError, match="calendars conflict"):
            observe.slots(db)


def test_status_never_creates_receipts_and_keeps_all_planned_slots(market, tmp_path):
    directory = tmp_path / "missing"
    audit = observe.status(market, directory, AFTER_CLOSE)
    assert [row["status"] for row in audit["slots"]] == [
        "preopen_capture_pending", *(["awaiting_calendar"] * 5),
    ]
    assert audit["recorded_signals"] == 0
    late = observe.status(market, directory, observe._deadline(OPENING))
    assert late["slots"][0]["status"] == "missed_preopen_capture"
    assert not directory.exists()
    separate_database = tmp_path / "separate.duckdb"
    assert observe._study_directory(market) != observe._study_directory(separate_database)


def test_atomic_receipt_preserves_first_signal_and_refuses_corrupt_record(
    market, tmp_path, monkeypatch,
):
    class Clock(datetime):
        at = VALID_PREOPEN

        @classmethod
        def now(cls, tz=UTC):
            return cls.at.astimezone(tz)

    monkeypatch.setattr(observe, "datetime", Clock)
    monkeypatch.setattr(observe_etf_trend, "datetime", Clock)
    directory = tmp_path / "receipts"
    digest = observe.capture(market, directory, OPENING)
    receipt = directory / "signal-01.json"
    payload = receipt.read_bytes()
    assert len(payload) <= observe.MAX_RECEIPT_BYTES
    assert observe.status(market, directory, VALID_PREOPEN)["recorded_signals"] == 1

    Clock.at = observe._deadline(OPENING)
    assert observe.capture(market, directory, OPENING) == digest
    assert receipt.read_bytes() == payload
    with pytest.raises(ValueError, match="pre-auction window"):
        observe.capture(market, tmp_path / "too-late", OPENING)
    assert not (tmp_path / "too-late").exists()

    receipt.write_bytes(payload.replace(b'"protected_buy_ceiling":"10.21"',
                                        b'"protected_buy_ceiling":"10.22"'))
    audit = observe.status(market, directory, Clock.at)
    assert len(audit["slots"]) == audit["planned_slots"] == 6
    assert audit["slots"][0]["status"] == "invalid_signal_receipt"
    assert audit["recorded_signals"] == 0
    with pytest.raises(ValueError, match="invalid CV20 receipt"):
        observe.capture(market, directory, OPENING)
