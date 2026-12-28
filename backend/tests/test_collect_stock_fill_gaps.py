from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from app.models.raw import ImportBatch, RawVendorSnapshot
from scripts.ingest import collect_stock_fill_gaps as gaps

DAY = date(2025, 12, 31)
ONE = gaps.vendor.Request("000001.SZ", DAY, DAY, "d")
TWO = gaps.vendor.Request("000002.SZ", DAY, DAY, "d")
THREE = gaps.vendor.Request("000003.SZ", DAY, DAY, "d")


def captured(request, good=True):
    return gaps.vendor.Capture(
        request, datetime.now(UTC), request.fields.split(","),
        [[str(request.end), request.vendor_code, "9", "10", "8", "9", "9", "10", "90",
          "3", "1", "0"]] if good else [],
        "0" if good else "error", "" if good else "network",
    )


@pytest.fixture
def memory():
    engine = create_engine("duckdb:///:memory:")
    try:
        with engine.connect() as conn:
            with conn.begin():
                conn.execute(text("CREATE SCHEMA raw"))
                ImportBatch.__table__.create(conn)
                RawVendorSnapshot.__table__.create(conn)
            yield conn
    finally:
        engine.dispose()


def test_resumption_is_confined_to_original_keys_and_batched_by_day(monkeypatch):
    keys = [(f"{i:06d}.SZ", d) for d, n in gaps.audit.MISSING.items() for i in range(n)]
    monkeypatch.setattr(gaps.audit, "GAP_SHA256", gaps.audit.replay.digest(keys))
    report = dict(trades_sha256=gaps.audit.TRADES, missing_keys=keys[:], targeted=[])
    assert [len(g) for g in gaps.groups(report)] == [8, 8, 4, 8, 8, 8, 7]
    while report["missing_keys"]:
        symbol, day = report["missing_keys"].pop()
        report["targeted"].append(dict(symbol=symbol, day=day))
        groups = gaps.groups(report)
        assert sum(map(len, groups)) == len(report["missing_keys"])
        assert all(len({r.start for r in g}) == 1 for g in groups)
    assert not gaps.groups(report)
    report["missing_keys"].append(keys[0])
    with pytest.raises(ValueError, match="scope"):
        gaps.groups(report)


def test_real_raw_store_network_outside_transaction_and_no_duplicate_request(memory, monkeypatch):
    calls = []

    def fetch(sdk, request):
        assert not memory.in_transaction()
        calls.append(request)
        return captured(request)

    monkeypatch.setattr(gaps.vendor, "fetch", fetch)
    receipts = gaps.capture_group(memory, None, (ONE, TWO))
    assert len(receipts) == 2 and all(not x["unchanged"] for x in receipts)
    assert not memory.in_transaction()
    with pytest.raises(ValueError, match="overlapping"):
        gaps.capture_group(memory, None, (ONE,))
    assert calls == [ONE, TWO]
    with memory.begin():
        assert memory.scalar(text("SELECT count(*) FROM raw.vendor_snapshot")) == 2
        assert memory.scalar(text(
            "SELECT count(*) FROM raw.import_batch WHERE status='success'"
        )) == 2


def test_failed_response_kept_and_never_counted_as_coverage(memory, monkeypatch):
    calls = []

    def fetch(sdk, request):
        calls.append(request)
        return captured(request, request != TWO)

    monkeypatch.setattr(gaps.vendor, "fetch", fetch)
    receipts = gaps.capture_group(memory, None, (ONE, TWO, THREE))
    assert calls == [ONE, TWO]
    assert [x["valid_response"] for x in receipts] == [True, False]
    repeated = gaps.capture_group(memory, None, (TWO,))
    assert repeated[0]["unchanged"]
    assert repeated[0]["snapshot_id"] == receipts[1]["snapshot_id"]
    with memory.begin():
        assert memory.scalar(text("SELECT count(*) FROM raw.vendor_snapshot")) == 2
        assert memory.scalar(text(
            "SELECT count(*) FROM raw.import_batch WHERE status='failed'"
        )) == 1


def test_invalid_request_scope_and_overlapping_date_ranges_block_before_fetch(memory, monkeypatch):
    monkeypatch.setattr(gaps.vendor, "fetch", lambda *a: pytest.fail("unexpected fetch"))
    span = gaps.vendor.Request(ONE.symbol, DAY - timedelta(days=2), DAY + timedelta(days=2), "d")
    for requests in ((), (span,), (ONE, ONE), (ONE,)*9):
        with pytest.raises(ValueError, match="at most"):
            gaps.capture_group(memory, None, requests)
    with gaps.Session(bind=memory) as session, session.begin():
        gaps.vendor.store(session, captured(span))
    with pytest.raises(ValueError, match="overlapping"):
        gaps.capture_group(memory, None, (ONE,))


def test_db_failure_rolls_back_the_entire_bounded_group(memory, monkeypatch):
    original = gaps.vendor.store

    def store(session, capture):
        if capture.request == TWO:
            raise SQLAlchemyError("simulated store error")
        return original(session, capture)

    monkeypatch.setattr(gaps.vendor, "fetch", lambda sdk, request: captured(request))
    monkeypatch.setattr(gaps.vendor, "store", store)
    with pytest.raises(SQLAlchemyError, match="simulated"):
        gaps.capture_group(memory, None, (ONE, TWO))
    with memory.begin():
        assert memory.scalar(text("SELECT count(*) FROM raw.vendor_snapshot")) == 0
        assert memory.scalar(text("SELECT count(*) FROM raw.import_batch")) == 0


def test_successful_full_day_prevents_point_capture_before_the_first_call(memory, monkeypatch):
    monkeypatch.setattr(gaps.vendor, "fetch", lambda *a: pytest.fail("unexpected fetch"))
    with gaps.Session(bind=memory) as session, session.begin():
        gaps.vendor.store(session, captured(ONE))
        for table in ("import_batch", "vendor_snapshot"):
            session.execute(text(f"UPDATE raw.{table} SET dataset=:d"), {"d": gaps.DAILY_DATASET})
    with pytest.raises(ValueError, match="whole-day"):
        gaps.capture_group(memory, None, (TWO,))


def test_raw_readback_rehashes_content_and_does_not_trust_stored_digest(memory, monkeypatch):
    original = gaps.vendor.store

    def store(session, capture):
        record = original(session, capture)
        session.execute(text("UPDATE raw.vendor_snapshot SET raw_payload='{}'"))
        return record

    monkeypatch.setattr(gaps.vendor, "fetch", lambda sdk, request: captured(request))
    monkeypatch.setattr(gaps.vendor, "store", store)
    with pytest.raises(ValueError, match="readback"):
        gaps.capture_group(memory, None, (ONE,))
