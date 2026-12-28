import json
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from hashlib import sha256
from types import SimpleNamespace as NS

import duckdb
import pytest

from scripts.research import audit_stock_fill_evidence as audit

SYMBOL = "000001.SZ"
DAY = date(2025, 12, 31)
KEY = (SYMBOL, DAY)
OBSERVED = datetime(2026, 1, 1, tzinfo=UTC)
AS_OF = OBSERVED + timedelta(hours=1)
REQUEST = audit.Request(SYMBOL, DAY, DAY, "d")
ROW = dict(
    date=str(DAY), code="sz.000001", open="9.96", high="10.01", low="9.92", close="10",
    volume="100", amount="1000", preclose="10", tradestatus="1", isST="0", adjustflag="3",
)


def bar(day=DAY, **changes):
    base = dict(
        symbol=SYMBOL, trade_date=day, source_name="other", adjust_type="none",
        quality_status="trusted", is_suspended=False, is_suspect=False, selected_raw_id=None,
        **{k: D(ROW[k]) for k in (*audit.PRICE, "volume", "amount")},
    )
    return NS(**{**base, **changes})


@pytest.mark.parametrize("patch,expected", [
    ({}, "matched"), ({"preclose": "9.99"}, "previous_close"), ({"high": "10.02"}, "price"),
    ({"volume": "101", "amount": "999.99"}, "volume"), ({"amount": "999.99"}, "amount"),
    ({"isST": "1"}, "status"), ({"tradestatus": "0"}, "status"),
])
def test_first_difference_uses_exact_prices_volume_amount_and_status(patch, expected):
    assert audit.reconcile(bar(), bar(DAY - timedelta(days=1)), ROW | patch) == expected


def test_no_self_confirmation_or_invalid_reference_and_no_imputation():
    yesterday = DAY - timedelta(days=1)
    prior = bar(yesterday)
    for changes in (
        dict(source_name=audit.SOURCE), dict(is_suspended=True), dict(is_suspect=True),
        dict(quality_status="raw"), dict(adjust_type="qfq"), dict(selected_raw_id=0),
    ):
        with pytest.raises(ValueError):
            audit.reconcile(bar(**changes), prior, ROW)
    for changes in (dict(volume="NaN"), dict(amount="0"), dict(low="11"), dict(adjustflag="2")):
        with pytest.raises(ValueError):
            audit.reconcile(bar(), prior, ROW | changes)
    days = {DAY: {KEY}}
    inputs = NS(quotes={KEY: bar(selected_raw_id=12), (SYMBOL, yesterday): prior})
    report, gaps = audit.compare(days, [yesterday, DAY], inputs, {})
    assert gaps == [KEY] and report["missing"] == 1 and not report["counts"]
    report, gaps = audit.compare(days, [yesterday, DAY], inputs, {KEY: ROW})
    assert not gaps and report["counts"] == {"matched": 1}
    assert report["both_raw_ids"] == report["matched_with_both_ids"] == 0
    prior.trade_date -= timedelta(days=1)
    with pytest.raises(ValueError, match="adjacent"):
        audit.compare(days, [yesterday, DAY], inputs, {KEY: ROW})


@pytest.fixture
def source():
    with duckdb.connect() as db:
        db.execute("""
            CREATE SCHEMA raw;
            CREATE TABLE raw.import_batch(
                id BIGINT, source_name VARCHAR, dataset VARCHAR, request_params JSON,
                row_count INT, accepted_count INT, rejected_count INT,
                status VARCHAR, finished_at TIMESTAMPTZ, source_type VARCHAR
            );
            CREATE TABLE raw.vendor_snapshot(
                id BIGINT, batch_id BIGINT, source_name VARCHAR, dataset VARCHAR,
                snapshot_date DATE, raw_payload JSON, row_hash VARCHAR
            )
        """)
        fields = REQUEST.fields.split(",")
        raw = json.dumps(dict(
            request=REQUEST.parameters(), fields=fields, rows=[[ROW[k] for k in fields]],
            error_code="0", error_message="",
        ), separators=(",", ":"), sort_keys=True)
        digest = sha256(raw.encode()).hexdigest()
        meta = dict(
            **REQUEST.parameters(), response_sha256=digest, observed_at_utc=OBSERVED.isoformat(),
            research_scope="raw_only", pit_verified=False,
        )
        db.execute("""
            INSERT INTO raw.import_batch VALUES (10, ?, ?, ?, 1, 1, 0, 'success', ?, 'api')
        """, [audit.SOURCE, audit.DATASET, json.dumps(meta), OBSERVED])
        db.execute("""
            INSERT INTO raw.vendor_snapshot VALUES (11, 10, ?, ?, ?, ?, ?)
        """, [audit.SOURCE, audit.DATASET, DAY, raw, digest])
        yield db


def test_only_complete_single_day_receipts_observed_before_audit_are_usable(source):
    read = audit.targeted_rows
    rows, evidence = read(source, [KEY], AS_OF)
    assert rows == {KEY: ROW}
    assert (evidence[0]["batch_id"], evidence[0]["snapshot_id"]) == (10, 11)
    assert read(source, [KEY], OBSERVED) == ({}, [])
    assert read(source, [(SYMBOL, DAY - timedelta(days=1))], AS_OF) == ({}, [])
    with pytest.raises(ValueError):
        read(source, [KEY, KEY], AS_OF)
    with pytest.raises(ValueError):
        read(source, [KEY], AS_OF.replace(tzinfo=None))
    source.execute("UPDATE raw.import_batch SET status='failed'")
    assert read(source, [KEY], AS_OF) == ({}, [])


@pytest.mark.parametrize("sql,match", [
    ("INSERT INTO raw.vendor_snapshot SELECT * FROM raw.vendor_snapshot", "ambiguous"),
    ("UPDATE raw.import_batch SET row_count=2", "metadata"),
    ("UPDATE raw.import_batch SET source_type='file'", "metadata"),
    ("INSERT INTO raw.vendor_snapshot SELECT * REPLACE(snapshot_date-1 AS snapshot_date) "
     "FROM raw.vendor_snapshot", "metadata"),
    ("UPDATE raw.vendor_snapshot SET row_hash='tampered'", "hash"),
    ("UPDATE raw.import_batch SET request_params=json_merge_patch(request_params,"
     "'{\"pit_verified\":true}')", "metadata"),
])
def test_corrupted_or_ambiguous_supplement_is_not_a_match(source, sql, match):
    source.execute(sql)
    with pytest.raises(ValueError, match=match):
        audit.targeted_rows(source, [KEY], AS_OF)


def test_drift_in_archived_trades_stops_before_any_raw_queries():
    report = {"accounts": {"adjacent": {"trades_sha256": audit.TRADES}}}
    with pytest.raises(ValueError, match="trades changed"):
        audit.fill_days(report, [], None, None)


def test_failed_whole_day_is_absent_even_with_a_valid_looking_row(monkeypatch, tmp_path):
    db = NS(scalar=lambda *args: OBSERVED)
    engine = NS(connect=lambda: nullcontext(db), dispose=lambda: None)
    monkeypatch.setattr(audit, "create_engine", lambda *args, **kwargs: engine)
    monkeypatch.setattr(audit, "_receipts", lambda db, day, finished_before: [])
    monkeypatch.setattr(audit, "_daily_from_receipts", lambda *a: pytest.fail("rejected receipt"))
    assert audit.daily_rows(tmp_path, {DAY: {KEY}}, AS_OF) == ({}, {})
    with pytest.raises(ValueError, match="unique successful"):
        audit.daily_rows(tmp_path, {DAY - timedelta(days=1): set()}, AS_OF)
    payload = dict(fields=list(ROW), rows=[list(ROW.values())])
    meta = dict(observed_at_utc=OBSERVED.isoformat(), batch_id=1)
    monkeypatch.setattr(audit, "_receipts", lambda db, day, finished_before: [(None, payload)])
    monkeypatch.setattr(audit, "_daily_from_receipts", lambda d, receipts: (None, meta))
    with pytest.raises(ValueError, match="outside audit cutoff"):
        audit.daily_rows(tmp_path, {DAY: {KEY}}, OBSERVED)
    assert audit.daily_rows(tmp_path, {DAY: {KEY}}, AS_OF) == ({KEY: ROW}, {str(DAY): meta})


def test_daily_cutoff_precedes_uniqueness_and_payload_decoding(monkeypatch, tmp_path):
    from sqlalchemy import create_engine, text

    from app.data_sources.baostock_status import DAILY_DATASET, DAILY_ENDPOINT, DAILY_FIELDS
    from scripts.ingest import baostock_daily_status as daily

    engine = create_engine("duckdb:///:memory:")
    monkeypatch.setattr(
        audit, "create_engine", lambda *a, **kw: NS(connect=engine.connect, dispose=lambda: None),
    )
    request = dict(endpoint=DAILY_ENDPOINT, date=str(DAY))
    payload = dict(
        fields=DAILY_FIELDS, rows=[[ROW.get(k, "") for k in DAILY_FIELDS]], request=request,
        observed_at_utc=OBSERVED.isoformat(), error_code="0",
    )
    digest = daily.pub.digest(payload)
    metadata = dict(**request, response_sha256=digest, observed_at_utc=OBSERVED.isoformat())
    try:
        with engine.begin() as db:
            db.execute(text("""
                CREATE SCHEMA raw;
                CREATE TABLE raw.import_batch(
                    id BIGINT, source_name VARCHAR, dataset VARCHAR, request_params JSON,
                    row_count INT, accepted_count INT, rejected_count INT, source_type VARCHAR,
                    status VARCHAR, finished_at TIMESTAMPTZ
                );
                CREATE TABLE raw.vendor_snapshot(
                    id BIGINT, batch_id BIGINT, source_name VARCHAR, dataset VARCHAR,
                    snapshot_date DATE, raw_payload JSON, row_hash VARCHAR
                )
            """))
            for i, finished in enumerate((OBSERVED, AS_OF, AS_OF+timedelta(days=1)), 1):
                params = dict(
                    id=i, source=audit.SOURCE, dataset=DAILY_DATASET, at=finished,
                    day=DAY, payload=json.dumps(payload if i < 3 else {}), digest=digest,
                    metadata=json.dumps(metadata),
                )
                db.execute(text("""
                    INSERT INTO raw.import_batch VALUES
                    (:id,:source,:dataset,:metadata,1,1,0,'api','success',:at)
                """), params)
                db.execute(text("""
                    INSERT INTO raw.vendor_snapshot VALUES
                    (:id,:id,:source,:dataset,:day,:payload,:digest)
                """), params)
            with pytest.raises(ValueError, match="timezone-aware"):
                list(daily._receipts(db, DAY, finished_before=AS_OF.replace(tzinfo=None)))
            # Existing ingestion still sees every row and detects the later malformed payload.
            with pytest.raises(ValueError, match="integrity"):
                daily._daily(db, DAY)
        assert audit.daily_rows(tmp_path, {DAY: {KEY}}, OBSERVED) == ({}, {})
        rows, metadata = audit.daily_rows(tmp_path, {DAY: {KEY}}, AS_OF)
        assert rows[KEY]["code"] == ROW["code"] and metadata[str(DAY)]["batch_id"] == 1
        with pytest.raises(ValueError, match="unique successful"):
            audit.daily_rows(tmp_path, {DAY: {KEY}}, AS_OF+timedelta(seconds=1))
    finally:
        engine.dispose()
