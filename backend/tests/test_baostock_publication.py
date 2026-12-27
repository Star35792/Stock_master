"""Real DuckDB transactions, no network or user's databases."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.data_sources.baostock_status import (
    BASIC_DATASET,
    BASIC_FIELDS_LIST,
    DAILY_ENDPOINT,
    DAILY_FIELDS,
    HISTORY_DATASET,
    STATUS_FIELDS_LIST,
    BasicCapture,
    HistoryCapture,
)
from app.database.base import Base
from app.models.market import Security, SecurityStatusEvent, TradingCalendar
from app.models.raw import ImportBatch, RawVendorSnapshot
from app.models.system.job_log import JobLog
from scripts.ingest import (
    baostock_daily_status as daily,
    collect_baostock_status_history as collector,
)
from scripts.ingest.baostock_publication import checked_rows, digest

D1 = date(2026, 12, 17)
D2 = date(2026, 12, 18)
D3 = date(2026, 12, 21)
NOW = datetime(2026, 12, 23, tzinfo=UTC)
BASIC = BasicCapture(
    NOW,
    BASIC_FIELDS_LIST,
    [
        ["sh.600001", "old", "2001-01-01", str(D1), "1", "0"],
        ["sh.600002", "active", "2001-01-01", "", "1", "1"],
    ],
    "0",
    "",
)
HISTORY = HistoryCapture(
    "600002.SH",
    D1,
    D2,
    NOW,
    STATUS_FIELDS_LIST,
    [
        [str(D1), "1", "0"],
        [str(D2), "0", "1"],
    ],
    "0",
    "",
)


def receipt(db, i, capture):
    dataset = BASIC_DATASET if isinstance(capture, BasicCapture) else HISTORY_DATASET
    params = (
        dict(
            **capture.payload()["request"],
            response_sha256=digest(capture.payload()),
            observed_at_utc=capture.observed_at.isoformat(),
        )
        if dataset == BASIC_DATASET
        else {"symbols": [capture.symbol]}
    )
    db.add(
        ImportBatch(
            id=i,
            batch_no=str(i),
            source_name="baostock",
            source_type="api",
            dataset=dataset,
            status="success",
            request_params=params,
            row_count=len(capture.rows),
            accepted_count=len(capture.rows),
        )
    )
    db.add(
        RawVendorSnapshot(
            id=i,
            batch_id=i,
            source_name="baostock",
            dataset=dataset,
            snapshot_date=D3,
            raw_payload=capture.payload(),
            row_hash=digest(capture.payload()),
        )
    )
    db.flush()


@pytest.fixture
def db():
    engine = create_engine("duckdb:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE SCHEMA raw"))
        conn.execute(text("CREATE SCHEMA market"))
        conn.execute(text("CREATE SCHEMA metadata"))
    models = [
        ImportBatch,
        RawVendorSnapshot,
        Security,
        SecurityStatusEvent,
        TradingCalendar,
        JobLog,
    ]
    Base.metadata.create_all(engine, tables=[m.__table__ for m in models])
    with Session(engine) as session:
        with session.begin():
            for exchange in ["SH", "SZ"]:
                for d in (D1, D2, D3):
                    session.add(TradingCalendar(exchange=exchange, trade_date=d, is_open=True))
            session.add(
                Security(symbol="600002.SH", name="active", security_type="stock", exchange="SH")
            )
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
        assert db.execute(
            text("""
            select status,trade_date,batch_id from market.security_status_event order by symbol
        """)
        ).all() == [("delisted", D2, 1), ("suspended", D2, 2)]
    with db.begin():
        assert collector._collected_symbols(db, D1, D3, BASIC.rows) == set()
        assert collector._collected_symbols(db, D1, D2, BASIC.rows) == {"600002.SH"}
        assert collector._history_keys(db, {"600002.SH"}) == {
            collector._content_key(replace(HISTORY, observed_at=NOW + timedelta(days=1)).payload())
        }
        receipt(db, 3, replace(BASIC, observed_at=NOW + timedelta(days=1)))
        receipt(
            db,
            4,
            replace(
                HISTORY,
                start=D2,
                end=D3,
                rows=[
                    [str(D2), "0", "1"],
                    [str(D3), "1", "1"],
                ],
            ),
        )
        assert collector._publish(db, start=D1, end=D3)["missing"] == 3
    with db.begin():
        assert collector._publish(db, start=D1, end=D3)["missing"] == 0
        assert db.execute(
            text("""
            select batch_id from market.security_status_event
            where status='delisted' order by trade_date
        """)
        ).scalars().all() == [1, 3]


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
        db.add(
            SecurityStatusEvent(
                symbol="600002.SH",
                trade_date=D3,
                status="normal",
                source_name="other",
                effective_from=D1,
                effective_to=D2,
            )
        )
    with pytest.raises(ValueError, match="effective status"), db.begin():
        collector._publish(db, start=D1, end=D2, dry_run=True)


def test_conflicting_dates_and_revision_block(db):
    with pytest.raises(ValueError, match="delist date conflict"), db.begin():
        db.add(
            Security(
                symbol="600001.SH", name="old", security_type="stock", exchange="SH", delist_date=D3
            )
        )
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


def _daily_payload(day, code="sh.600002", state="1", st="0"):
    row = [""] * len(DAILY_FIELDS)
    row[0], row[1], row[9], row[11], row[17] = str(day), code, "3", state, st
    return dict(
        request=dict(endpoint=DAILY_ENDPOINT, date=str(day)),
        fields=DAILY_FIELDS,
        rows=[row],
        error_code="0",
        error_message="success",
        observed_at_utc=NOW.isoformat(),
    )


@pytest.fixture
def daily_db(db):
    with db.begin():
        db.execute(text("UPDATE raw.import_batch SET status='failed' WHERE id=2"))
        db.execute(text("UPDATE market.security SET list_date='2001-01-01'"))
        db.add(
            Security(
                symbol="600001.SH",
                name="old",
                list_date=date(2001, 1, 1),
                security_type="stock",
                exchange="SH",
                delist_date=D1,
                is_active=False,
            )
        )
        db.add(Security(symbol="000008.SZ", name="unknown", security_type="stock", exchange="SZ"))
        db.flush()
        # Explicit receipt IDs in the fixture do not advance the two sequences.
        for _ in range(2):
            db.execute(
                text(
                    "SELECT nextval('raw_import_batch_id_seq'),"
                    "nextval('raw_vendor_snapshot_id_seq')"
                )
            )
    return db


def test_basic_retry_revalidates_original_snapshot_only_for_the_latest_failure(daily_db):
    db = daily_db
    failed = replace(BASIC, rows=BASIC.rows[:1], observed_at=NOW + timedelta(hours=1))
    retry = replace(BASIC, observed_at=NOW + timedelta(hours=2))
    with db.begin():
        assert not collector._store_basic(db, failed)["valid"]
        assert collector._store_basic(db, failed)["basic"] == "unchanged"
        with pytest.raises(ValueError, match="latest basic"):
            daily._basic(db)
        with pytest.raises(ValueError, match="must follow"):
            collector._store_basic(db, BASIC)
    with db.begin():
        assert collector._store_basic(db, retry)["basic"] == "revalidated"
        assert daily._basic(db)[0].batch_id == 1
        assert collector._store_basic(db, retry)["basic"] == "unchanged"
        assert db.scalar(text("SELECT count(*) FROM raw.vendor_snapshot")) == 3
        assert db.scalar(text("SELECT count(*) FROM metadata.job_log")) == 1
        assert daily._store(db, D3, _daily_payload(D3))["status"] == "success"
        assert daily.refresh(db, D3, D3, {(D3, "600002.SH")}, "r1")["basic_batch_id"] == 1
    with pytest.raises(ValueError, match="integrity"), db.begin():
        db.execute(text("""
            UPDATE metadata.job_log SET metadata=json_merge_patch(metadata,'{"snapshot_id": 9}')
        """))
        daily._basic(db)
    with db.begin():
        again = replace(failed, observed_at=NOW + timedelta(hours=3))
        assert collector._store_basic(db, again)["basic"] == "stored"
        with pytest.raises(ValueError, match="latest basic"):
            daily._basic(db)


def test_daily_preflight_publish_idempotence_and_reused_receipts(daily_db):
    db = daily_db
    payload = _daily_payload(D2, state="0", st="1")
    bars = {(D3, "600002.SH")}
    with db.begin():
        a = daily._store(db, D2, payload)
        copied = {**payload, "observed_at_utc": (NOW + timedelta(hours=1)).isoformat()}
        assert daily._store(db, D2, copied) == {**a, "reused": True}
        daily._store(db, D3, _daily_payload(D3, st="1"))
        plan = daily.refresh(db, D2, D3, bars, "r1")
        assert plan["missing"] == 4 and plan["inserted"] == 0
        assert plan["unknown_list_dates"] == ["000008.SZ"]
        assert plan["daily"][str(D2)]["suspended_st"] == 1
    with pytest.raises(ValueError, match="preflight changed"), db.begin():
        daily.refresh(db, D2, D3, bars, "different", plan["plan_sha256"])
    with db.begin():
        assert not db.scalar(text("SELECT count(*) FROM market.security_status_event"))
        result = daily.refresh(db, D2, D3, bars, "r1", plan["plan_sha256"])
        assert result["inserted"] == 4
        assert db.execute(
            text("""
            SELECT status,batch_id FROM market.security_status_event ORDER BY trade_date,symbol
        """)
        ).all() == [("delisted", 1), ("suspended", 3), ("delisted", 1), ("st", 4)]
        assert db.scalar(text("SELECT count(*) FROM market.security")) == 3
        check = daily.refresh(db, D2, D3, bars, "r1")
        assert check["missing"] == 0
        assert daily.refresh(db, D2, D3, bars, "r1", check["plan_sha256"])["inserted"] == 0
        assert db.scalar(text("SELECT count(*) FROM metadata.job_log")) == 1


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "wrong_stock",
        "calendar",
        "master",
        "conflict",
        "stale_basic",
        "hash",
        "stale_bar",
        "unknown_date",
        "basic_metadata",
        "daily_duplicate",
        "overlap",
    ],
)
def test_daily_rejects_incomplete_and_ambiguous_evidence(daily_db, case):
    db = daily_db
    bars = {(D3, "600002.SH")}
    with db.begin():
        if case != "missing":
            daily._store(
                db, D3, _daily_payload(D3, "sh.600099" if case == "wrong_stock" else "sh.600002")
            )
        if case == "calendar":
            db.execute(
                text("DELETE FROM market.trading_calendar WHERE exchange='SZ' AND trade_date=:d"),
                {"d": D3},
            )
        if case == "master":
            db.execute(text("UPDATE market.security SET is_active=true WHERE symbol='600001.SH'"))
        if case == "conflict":
            daily._store(db, D3, _daily_payload(D3, st="1"))
        if case == "stale_basic":
            receipt(db, 9, BASIC)
            db.execute(text("UPDATE raw.import_batch SET status='failed' WHERE id=9"))
        if case == "hash":
            db.execute(text("UPDATE raw.vendor_snapshot SET row_hash='bad' WHERE id=3"))
        if case == "stale_bar":
            bars = {(D3, "600001.SH")}
        if case == "unknown_date":
            bars.add((D3, "000008.SZ"))
        if case == "basic_metadata":
            db.execute(text("UPDATE raw.import_batch SET request_params='{}' WHERE id=1"))
        if case == "daily_duplicate":
            db.execute(
                text("""
                INSERT INTO raw.vendor_snapshot
                SELECT * REPLACE(17 AS id) FROM raw.vendor_snapshot WHERE id=3
            """)
            )
        if case == "overlap":
            db.execute(text("UPDATE raw.import_batch SET status='success' WHERE id=2"))
    with pytest.raises(ValueError), db.begin():
        daily.refresh(db, D3, D3, bars, "r1")
    assert not db.scalar(text("SELECT count(*) FROM market.security_status_event"))


def test_daily_insertion_and_audit_rollback_together(daily_db, monkeypatch):
    db = daily_db
    bars = {(D3, "600002.SH")}
    with db.begin():
        daily._store(db, D3, _daily_payload(D3))
        plan = daily.refresh(db, D3, D3, bars, "r1")
    original = daily.pub.insert_missing

    def incomplete(session, start, end):
        original(session, start, end)
        session.execute(text("DELETE FROM market.security_status_event WHERE status='normal'"))

    monkeypatch.setattr(daily.pub, "insert_missing", incomplete)
    with pytest.raises(ValueError, match="incomplete incremental"), db.begin():
        daily.refresh(db, D3, D3, bars, "r1", plan["plan_sha256"])
    assert not db.scalar(text("SELECT count(*) FROM market.security_status_event"))
    assert not db.scalar(text("SELECT count(*) FROM metadata.job_log"))


def test_daily_wrong_members_failed_and_complete_retry_usable(daily_db):
    db = daily_db
    with db.begin():
        failed = daily._store(db, D3, _daily_payload(D3, "sh.600099"))
        assert failed["status"] == "failed"
        assert daily._store(db, D3, _daily_payload(D3, "sh.600099"))["reused"]
        good = daily._store(db, D3, _daily_payload(D3))
        result = daily.refresh(db, D3, D3, {(D3, "600002.SH")}, "r1")
        assert result["daily"][str(D3)]["batch_id"] == good["batch_id"]
        assert result["observations"] == 1


@pytest.mark.parametrize("source,ok", [("parent", False), ("different", True)])
def test_daily_rejects_bad_release_even_with_a_good_child(tmp_path, source, ok):
    import json

    store = daily.WarmLayerStore(warm_root=tmp_path)
    for tag, parent in [("child", "parent"), ("parent", None)]:
        folder = store.release_path(tag)
        folder.mkdir(parents=True, exist_ok=True)
        summary = dict(
            release_tag=source if not parent else tag,
            all_ok=ok if not parent else True,
            base_release_tag=parent,
        )
        (folder / "export_summary.json").write_text(json.dumps(summary), encoding="utf8")
    with pytest.raises(ValueError, match="unverified release"):
        daily._lineage(store, "child")
