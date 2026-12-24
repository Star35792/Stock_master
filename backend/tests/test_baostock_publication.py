"""Real DuckDB transactions, no network or user's databases."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.data_sources.baostock_status import (
    BASIC_DATASET,
    BASIC_FIELDS_LIST,
    HISTORY_DATASET,
    STATUS_FIELDS_LIST,
    BasicCapture,
    HistoryCapture,
)
from app.database.base import Base
from app.models.market import Security, SecurityStatusEvent, TradingCalendar
from app.models.raw import ImportBatch, RawVendorSnapshot
from scripts.ingest import collect_baostock_status_history as collector
from scripts.ingest.baostock_publication import checked_rows, digest

D1 = date(2026, 12, 17)
D2 = date(2026, 12, 18)
D3 = date(2026, 12, 21)
NOW = datetime(2026, 12, 23, tzinfo=UTC)
BASIC = BasicCapture(NOW, BASIC_FIELDS_LIST, [
    ["sh.600001", "old", "2001-01-01", str(D1), "1", "0"],
    ["sh.600002", "active", "2001-01-01", "", "1", "1"],
], "0", "")
HISTORY = HistoryCapture("600002.SH", D1, D2, NOW, STATUS_FIELDS_LIST, [
    [str(D1), "1", "0"], [str(D2), "0", "1"],
], "0", "")


def receipt(db, i, capture):
    dataset = BASIC_DATASET if isinstance(capture, BasicCapture) else HISTORY_DATASET
    params = {} if dataset == BASIC_DATASET else {"symbols": [capture.symbol]}
    db.add(ImportBatch(id=i, batch_no=str(i), source_name="baostock", source_type="api",
                       dataset=dataset, status="success", request_params=params,
                       row_count=len(capture.rows), accepted_count=len(capture.rows)))
    db.add(RawVendorSnapshot(id=i, batch_id=i, source_name="baostock", dataset=dataset,
                             snapshot_date=D3, raw_payload=capture.payload(),
                             row_hash=digest(capture.payload())))
    db.flush()


@pytest.fixture
def db():
    engine = create_engine("duckdb:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE SCHEMA raw"))
        conn.execute(text("CREATE SCHEMA market"))
    models = [ImportBatch, RawVendorSnapshot, Security, SecurityStatusEvent, TradingCalendar]
    Base.metadata.create_all(engine, tables=[m.__table__ for m in models])
    with Session(engine) as session:
        with session.begin():
            for exchange in ["SH", "SZ"]:
                for d in (D1, D2, D3):
                    session.add(TradingCalendar(exchange=exchange, trade_date=d, is_open=True))
            session.add(Security(symbol="600002.SH", name="active",
                                 security_type="stock", exchange="SH"))
            receipt(session, 1, BASIC)
            receipt(session, 2, HISTORY)
        yield session
    engine.dispose()


def test_preflight_window_overlap_idempotence_and_lineage(db):
    with db.begin():
        assert collector._publish(db, start=D2, end=D2, dry_run=True)["missing"] == 2
        assert db.scalar(text("select count(*) from market.security")) == 1
    with db.begin():
        assert collector._publish(db, start=D2, end=D2)["missing"] == 2
        assert db.execute(text("""
            select status,trade_date,batch_id from market.security_status_event order by symbol
        """)).all() == [("delisted", D2, 1), ("suspended", D2, 2)]
    with db.begin():
        assert collector._collected_symbols(db, D1, D3, BASIC.rows) == set()
        assert collector._collected_symbols(db, D1, D2, BASIC.rows) == {"600002.SH"}
        assert collector._history_keys(db, {"600002.SH"}) == {
            collector._content_key(replace(HISTORY, observed_at=NOW+timedelta(days=1)).payload())
        }
        receipt(db, 3, replace(BASIC, observed_at=NOW+timedelta(days=1)))
        receipt(db, 4, replace(HISTORY, start=D2, end=D3, rows=[
            [str(D2), "0", "1"], [str(D3), "1", "1"],
        ]))
        assert collector._publish(db, start=D1, end=D3)["missing"] == 3
    with db.begin():
        assert collector._publish(db, start=D1, end=D3)["missing"] == 0
        assert db.execute(text("""
            select batch_id from market.security_status_event
            where status='delisted' order by trade_date
        """)).scalars().all() == [1, 3]


def test_publish_atomic_on_failure_after_insert(db, monkeypatch):
    original = collector.insert_missing

    def fail(*args):
        original(*args)
        raise RuntimeError("test interrupted")

    monkeypatch.setattr(collector, "insert_missing", fail)
    with pytest.raises(RuntimeError, match="interrupted"), db.begin():
        collector._publish(db, start=D1, end=D2)
    assert db.scalar(text("select count(*) from market.security_status_event")) == 0
    assert db.scalar(text("select count(*) from market.security")) == 1


def test_conflicts_block_preflight_even_on_replay(db):
    with db.begin():
        collector._publish(db, start=D1, end=D2)
        db.add(SecurityStatusEvent(symbol="600002.SH", trade_date=D3, status="normal",
                                   source_name="other", effective_from=D1, effective_to=D2))
    with pytest.raises(ValueError, match="effective status"), db.begin():
        collector._publish(db, start=D1, end=D2, dry_run=True)


def test_conflicting_dates_and_revision_block(db):
    with pytest.raises(ValueError, match="delist date conflict"), db.begin():
        db.add(Security(symbol="600001.SH", name="old", security_type="stock",
                        exchange="SH", delist_date=D3))
        db.flush()
        collector._publish(db, start=D1, end=D2)
    with pytest.raises(ValueError, match="conflicting source"), db.begin():
        receipt(db, 3, replace(HISTORY, rows=[[str(D1), "1", "1"]]))
        collector._publish(db, start=D1, end=D2)


def test_reject_bad_receipts_and_legacy_code(db):
    with pytest.raises(ValueError, match="hash"), db.begin():
        db.execute(text("update raw.vendor_snapshot set row_hash='bad' where id=2"))
        collector._publish(db, start=D1, end=D2)
    legacy = HISTORY.payload()
    legacy["request"]["fields"] = "date,code,tradestatus,isST"
    legacy["fields"] = legacy["request"]["fields"].split(",")
    legacy["rows"] = [[str(D1), "sh.600001", "1", "0"]]
    with pytest.raises(ValueError, match="code"):
        list(checked_rows(legacy))
