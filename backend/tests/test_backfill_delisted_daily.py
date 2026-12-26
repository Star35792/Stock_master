"""Contract tests for the in-window delisted daily-bar backfill."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.data_sources.delist_probe import history_request
from app.database.base import Base
from app.models.market.daily_bar import DailyBar
from app.models.raw import ImportBatch, RawDailyBar, RawVendorSnapshot
from app.services.delist_probe import digest
from scripts.ingest import backfill_delisted_daily as cli

SYMBOL = "600695.SH"
START = date(2022, 1, 1)
END = date(2022, 1, 31)
LTD = date(2022, 1, 20)
DAY = date(2022, 1, 10)


@pytest.fixture
def db():
    engine = create_engine("duckdb:///:memory:")
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE SCHEMA raw")
            conn.exec_driver_sql("CREATE SCHEMA market")
            Base.metadata.create_all(
                conn,
                tables=[
                    ImportBatch.__table__,
                    RawVendorSnapshot.__table__,
                    RawDailyBar.__table__,
                    DailyBar.__table__,
                ],
            )
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def _window(*, ltd=LTD):
    return cli.Window(SYMBOL, START, END, ltd, "forced_delisting", None, "A")


def _cap(day=DAY):
    request = history_request("daily", SYMBOL, START, END)
    item = [
        SYMBOL,
        day.strftime("%Y%m%d"),
        "1.00",
        "1.10",
        "0.90",
        "1.05",
        "1.00",
        "100",
        "10.5",
    ]
    payload = {
        "request": request,
        "response": {"fields": request["fields"].split(","), "items": [item]},
    }
    return {
        "payload": payload,
        "digest": digest(payload),
        "observed": datetime.now(UTC),
        "error": None,
    }


def _counts(db):
    return (
        db.scalar(select(func.count()).select_from(RawDailyBar)),
        db.scalar(select(func.count()).select_from(DailyBar)),
        db.scalar(select(func.count()).select_from(RawVendorSnapshot)),
        db.scalar(select(func.count()).select_from(ImportBatch)),
    )


def test_classification_list_matches_the_95_symbol_scope():
    rows = cli.load_classification(cli.CLASSIFICATION_DOC)
    assert len(rows) == 95
    reasons = {reason for reason, _subtype, _level in rows.values()}
    assert reasons == {"forced_delisting", "merger_delisting", "voluntary_delisting"}
    assert sum(r == "merger_delisting" for r, _s, _l in rows.values()) == 2
    assert sum(r == "voluntary_delisting" for r, _s, _l in rows.values()) == 1
    assert "0.3407" in rows["000780.SZ"][1]
    assert "0.6647" in rows["002013.SZ"][1]
    assert rows["603555.SH"][2] == "C"


def test_year_long_window_request_and_ltd_upper_bound():
    window = cli.Window(
        SYMBOL, START, date(2022, 12, 31), LTD, "forced_delisting", None, "A"
    )
    assert window.key == (SYMBOL, "20220101", "20221231")
    assert (window.end - window.start).days <= cli.WINDOW_DAYS - 1
    assert cli.MAX_ROWS_PER_WINDOW >= 242
    request = cli.request_for(window)
    assert request["api_name"] == "daily"
    assert request["params"] == {
        "ts_code": SYMBOL,
        "start_date": "20220101",
        "end_date": "20221231",
    }
    assert request["fields"] == history_request("daily", SYMBOL, START, END)["fields"]
    # The request window may extend past LTD; publication must reject those days.
    assert window.ltd < window.end


def test_fully_covered_skips_legacy_short_windows():
    window = cli.Window(
        SYMBOL, START, date(2022, 12, 31), date(2023, 1, 10), "forced_delisting", None, "A"
    )
    intervals: dict[str, list[tuple[date, date]]] = {SYMBOL: []}
    cursor = START
    while cursor <= date(2022, 12, 31):
        end = min(cursor + timedelta(days=30), date(2022, 12, 31))
        intervals[SYMBOL].append((cursor, end))
        cursor = end + timedelta(days=1)
    assert cli.fully_covered(window, intervals)
    intervals[SYMBOL].remove(intervals[SYMBOL][6])
    assert not cli.fully_covered(window, intervals)
    assert not cli.fully_covered(window, {})


def test_publish_writes_one_pit_bar_and_keeps_required_fields(db):
    outcome = cli.publish_window(db, _window(), _cap(), {(SYMBOL, DAY): "st"})
    assert outcome == {
        "rows": 1,
        "published": 1,
        "skipped": {},
        "error": None,
        "snapshot": outcome["snapshot"],
    }
    assert _counts(db) == (1, 1, 1, 1)
    bar = db.scalar(select(DailyBar))
    assert bar.symbol == SYMBOL and bar.trade_date == DAY
    assert bar.adjust_type == "none" and bar.quality_status == "trusted"
    assert bar.source_name == "tushare" and bar.selected_raw_id is not None
    assert bar.pre_close == Decimal("1.0000")
    assert bar.volume == Decimal("10000.0000")
    assert bar.amount == Decimal("10500.0000")
    assert bar.limit_up is None and bar.limit_down is None
    assert bar.is_suspended is False
    assert bar.special_treatment_status == "st"
    batch = db.scalar(select(ImportBatch))
    params = batch.request_params
    assert params["source_adjust_flag"] == "none"
    assert params["delist_reason"] == "forced_delisting"
    assert params["evidence_level"] == "A"
    assert params["ltd_proxy"] == LTD.isoformat()
    assert params["publication_scope"] == "raw_only"
    assert params["response_sha256"] == _cap()["digest"]


def test_publish_is_idempotent_on_a_reused_snapshot(db):
    first = cli.publish_window(db, _window(), _cap(), {(SYMBOL, DAY): "normal"})
    before = _counts(db)
    second = cli.publish_window(db, _window(), _cap(), {(SYMBOL, DAY): "normal"})
    assert first["published"] == 1
    assert second == {
        "rows": 0,
        "published": 0,
        "skipped": {},
        "error": None,
        "snapshot": "reused",
    }
    assert _counts(db) == before


def test_publish_rejects_days_beyond_ltd(db):
    beyond = date(2022, 1, 21)
    with pytest.raises(ValueError, match="LTD upper bound violated"):
        cli.publish_window(db, _window(), _cap(beyond), {(SYMBOL, beyond): "normal"})
    assert _counts(db)[1] == 0


def test_publish_skips_suspended_and_unknown_pit_status(db):
    outcome = cli.publish_window(db, _window(), _cap(), {(SYMBOL, DAY): "suspended"})
    assert outcome["rows"] == 1 and outcome["published"] == 0
    assert outcome["skipped"] == {"suspended": 1}
    assert _counts(db)[:2] == (0, 0)
    missing = cli.publish_window(db, _window(), _cap(date(2022, 1, 11)), {})
    assert missing["skipped"] == {"pit_missing": 1}
