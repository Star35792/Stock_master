import json
from base64 import b64encode
from contextlib import nullcontext
from datetime import datetime, timedelta
from hashlib import sha256

import duckdb
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database.session import initialize_database
from app.models import RawVendorSnapshot
from scripts.research import audit_stock_quote_cutoffs as cutoffs
from scripts.research.audit_stock_quote_cutoffs import (
    DATASET,
    FROZEN_SESSIONS,
    SHANGHAI,
    audit,
    markdown,
)

DAY = FROZEN_SESSIONS[0]


def _at(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime.combine(DAY, datetime.min.time(), SHANGHAI).replace(
        hour=hour, minute=minute, second=second,
    )


@pytest.fixture
def db():
    with duckdb.connect(":memory:") as connection:
        connection.execute("""
            CREATE SCHEMA raw;
            CREATE SCHEMA market;
            CREATE TABLE raw.vendor_snapshot (
                id INT, batch_id INT, dataset VARCHAR, source_name VARCHAR, snapshot_date DATE,
                raw_payload JSON, row_hash VARCHAR
            );
            CREATE TABLE raw.import_batch (
                id INT, dataset VARCHAR, source_name VARCHAR, status VARCHAR,
                request_params JSON, finished_at TIMESTAMPTZ, batch_no VARCHAR,
                source_type VARCHAR, started_at TIMESTAMPTZ
            );
            CREATE TABLE market.trading_calendar (exchange VARCHAR, trade_date DATE, is_open BOOL);
        """)
        connection.executemany("INSERT INTO market.trading_calendar VALUES ('SH', ?, TRUE)",
                               [(day,) for day in FROZEN_SESSIONS])
        yield connection


def _quote(db, snapshot, body_time, *, lower="6.14", upper="7.50", day=DAY):
    fields = [""] * 49
    fields[1:5] = ["Fixture", "600015", "6.82", "6.82"]
    fields[6], fields[30], fields[47], fields[48] = "12", body_time, upper, lower
    content = ('v_sh600015="' + "~".join(fields) + '";').encode()
    payload = json.dumps({
        "symbols": ["600015.SH"], "response_base64": b64encode(content).decode(),
        "body_sha256": sha256(content).hexdigest(),
    }, sort_keys=True)
    if isinstance(db, Session):
        db.add(RawVendorSnapshot(
            id=snapshot, batch_id=snapshot, dataset=DATASET, source_name="tencent",
            snapshot_date=day, raw_payload=json.loads(payload),
            row_hash=sha256(payload.encode()).hexdigest(),
        ))
        return
    db.execute(
        """INSERT INTO raw.vendor_snapshot
          (id, batch_id, dataset, source_name, snapshot_date, raw_payload, row_hash)
          VALUES (?, ?, ?, 'tencent', ?, ?, ?)""",
        [snapshot, snapshot, DATASET, day, payload, sha256(payload.encode()).hexdigest()],
    )


def _batch(db, batch_id, snapshot, observed, finished, *, strict=False, status="success"):
    meta = json.dumps({
        "snapshot_id": snapshot, "source_batch_id": snapshot,
        "observed_at_utc": observed.isoformat(), "trade_date": observed.date().isoformat(),
        "require_before_auction": strict,
    })
    db.execute("""
        INSERT INTO raw.import_batch
          (id, dataset, source_name, status, request_params, finished_at,
           batch_no, source_type, started_at)
        VALUES (?, ?, 'tencent', ?, ?, ?, ?, 'api', ?)
    """, [batch_id, DATASET, status, meta, finished, f"fixture-capture-{batch_id}", observed])


def test_receipt_after_auction_but_before_continuous_uses_successful_capture_batch(db):
    _quote(db, 1, "20261130091500")
    _batch(db, 1, 1, _at(9, 15), _at(9, 15, 1), strict=True, status="failed")
    _batch(db, 2, 1, _at(9, 16), _at(9, 17))
    pre, continuous, *_ = rows = audit(db, _at(9, 20))
    assert pre["receipt_status"] == "缺截止前同日收据"
    assert continuous["receipt_status"] == "账面时点符合"
    assert continuous["quote"]["capture_batch_id"] == 2
    assert continuous["limit_within_band"] is True
    assert not continuous["trade_status_verified"] and continuous["approved_shares"] == 0
    assert continuous["cash"] == 100_000 and continuous["orders"] == continuous["fills"] == 0
    assert "6.14/7.50 | 是 | 是" in markdown(rows, read_completed_at=_at(9, 29))
    assert "6.14/7.50 | — | 是" in markdown(rows, read_completed_at=_at(9, 30))


def test_cutoffs_reject_wrong_session_future_quote_boundary_and_broken_receipt(db):
    _quote(db, 1, "20261127161500")
    _batch(db, 1, 1, _at(9, 13), _at(9, 14))
    _quote(db, 2, "20261130092900")
    _batch(db, 2, 2, _at(9, 28), _at(9, 28, 1))
    _quote(db, 3, "20261130092900")
    _batch(db, 3, 3, _at(9, 29), _at(9, 30))
    _quote(db, 4, "20261130092900")
    _batch(db, 4, 4, _at(9, 29), _at(9, 29, 1), status="failed")
    assert [r["receipt_status"] for r in audit(db, _at(10, 0))[:2]] == [
        "缺截止前同日收据", "缺截止前同日收据",
    ]


def test_equal_decimal_bands_agree_but_valid_conflicting_receipt_blocks(db):
    _quote(db, 1, "20261130091000")
    _quote(db, 2, "20261130091200", lower="6.140")
    _quote(db, 3, "20261130091600", lower="6.15")
    for i, minute in enumerate((10, 12, 16), 1):
        _batch(db, i, i, _at(9, minute), _at(9, minute, 1), strict=minute < 15)
    pre, continuous, *_ = audit(db, _at(9, 20))
    assert pre["receipt_status"] == "账面时点符合"
    assert continuous["receipt_status"] == "截止前价带冲突"
    assert continuous["quote"] is None


def test_quote_payload_cover_required_hash(db):
    _quote(db, 1, "20261130091000")
    _batch(db, 1, 1, _at(9, 10), _at(9, 10, 1))
    db.execute("UPDATE raw.vendor_snapshot SET row_hash='different'")
    with pytest.raises(ValueError, match="payload hash mismatch"):
        audit(db, _at(9, 20))


def _witness(db, payload, deadline, *, finished=None):
    record = json.dumps(payload, sort_keys=True)
    db.execute("INSERT INTO raw.vendor_snapshot VALUES (42, 42, ?, ?, ?, ?, ?)",
               [cutoffs.WITNESS_DATASET, cutoffs.WITNESS_SOURCE, DAY, record,
                sha256(record.encode()).hexdigest()])
    db.execute("""
        INSERT INTO raw.import_batch(id, dataset, source_name, status, finished_at, batch_no)
        VALUES (42, ?, ?, 'success', ?, ?)
    """, [cutoffs.WITNESS_DATASET, cutoffs.WITNESS_SOURCE, finished or _at(9, 31),
          cutoffs._witness_batch_no(DAY, deadline)])


def test_read_proof_binds_the_exact_quote_and_respects_cutoff_and_later_conflict(db):
    _quote(db, 1, "20261130091000")
    _batch(db, 1, 1, _at(9, 10), _at(9, 11))
    _quote(db, 2, "20261130091200")
    _batch(db, 2, 2, _at(9, 12), _at(9, 13))
    before, _, *_ = audit(db, _at(9, 14))
    deadline = before["deadline"]
    witnessed = cutoffs._observations(db, DAY, _at(9, 14))[-1]
    assert cutoffs._witness_payload(witnessed, deadline, _at(9, 14), deadline) is None
    assert cutoffs._witness_payload(witnessed, deadline, _at(9, 13), _at(9, 14)) is None
    proof = cutoffs._witness_payload(witnessed, deadline, _at(9, 14), _at(9, 14, 59))
    _witness(db, proof, deadline)
    # The proof can be recorded after the deadline. It is invisible until it is written.
    assert audit(db, _at(9, 31))[0]["witness"] is None
    _quote(db, 3, "20261130091600", lower="6.15")
    _batch(db, 3, 3, _at(9, 16), _at(9, 16, 1))
    pre, continuous, *_ = rows = audit(db, _at(10, 0))
    assert pre["receipt_status"] == "截止前实读已留证"
    assert pre["quote"]["capture_batch_id"] == 2 and pre["witness"]["id"] == 42
    assert continuous["receipt_status"] == "截止前价带冲突"
    assert continuous["witness"] is None
    assert "42／2026-11-30 09:14:59" in markdown(rows, read_completed_at=_at(10, 0))
    assert pre["orders"] == pre["fills"] == pre["approved_shares"] == 0


@pytest.mark.parametrize("invalid", ["hash", "clock", "link", "capture_clock"])
def test_read_proof_fails_closed_on_tampering(db, invalid):
    _quote(db, 1, "20261130091000")
    _batch(db, 1, 1, _at(9, 10), _at(9, 11))
    row = audit(db, _at(9, 14))[0]
    deadline = row["deadline"]
    proof = cutoffs._witness_payload(row["quote"], deadline, _at(9, 14), _at(9, 14, 30))
    if invalid == "clock":
        proof["read_completed_at_utc"] = proof["cutoff_utc"]
    if invalid == "link":
        proof["capture_batch_id"] += 10
    _witness(db, proof, deadline)
    if invalid == "hash":
        db.execute("UPDATE raw.vendor_snapshot SET row_hash='different' WHERE id=42")
    if invalid == "capture_clock":
        db.execute("UPDATE raw.import_batch SET finished_at=? WHERE id=1", [_at(9, 12)])
    with pytest.raises(ValueError, match="read witness"):
        audit(db, _at(10, 0))


def test_read_refuses_a_local_wall_clock_move_backwards(db, monkeypatch):
    stamps = iter((_at(9, 14), _at(9, 13)))

    class Clock:
        @staticmethod
        def now(_zone):
            return next(stamps)

    monkeypatch.setattr(cutoffs, "datetime", Clock)
    monkeypatch.setattr(cutoffs, "audit", lambda *_: [])
    monkeypatch.setattr(cutoffs.duckdb, "connect", lambda *args, **kwargs: nullcontext(db))
    with pytest.raises(ValueError, match="wall clock moved backwards"):
        cutoffs._take_read(":memory:")


def test_real_witness_write_can_be_read_back_and_keeps_first_per_cutoff(tmp_path, monkeypatch):
    path = tmp_path / "evidence.duckdb"
    engine = create_engine(f"duckdb:///{path.as_posix()}")
    try:
        initialize_database(engine)
    finally:
        engine.dispose()
    day = datetime.now(SHANGHAI).date() - timedelta(days=1)
    monkeypatch.setattr(cutoffs, "FROZEN_SESSIONS", (day,))
    observed = datetime.combine(day, cutoffs.OPENING_AUCTION, SHANGHAI) - timedelta(minutes=5)
    started, completed = observed + timedelta(minutes=2), observed + timedelta(minutes=3)
    with duckdb.connect(str(path)) as db:
        db.execute("""
            INSERT INTO market.trading_calendar(exchange, trade_date, is_open)
            VALUES ('SH', ?, TRUE)
        """, [day])
        for identifier, stamp in ((200, observed), (201, observed + timedelta(seconds=30))):
            _batch(db, identifier, identifier, stamp, stamp + timedelta(seconds=1))
    try:
        with Session(engine) as session, session.begin():
            for identifier, stamp in ((200, observed), (201, observed + timedelta(seconds=30))):
                _quote(session, identifier, stamp.strftime("%Y%m%d%H%M%S"), day=day)
    finally:
        engine.dispose()
    with duckdb.connect(str(path), read_only=True) as db:
        rows = audit(db, started)
        first_quote, second_quote = cutoffs._observations(db, day, started)
    assert all(r["receipt_status"] == "账面时点符合" for r in rows)
    records = [(day, row["deadline"],
                cutoffs._witness_payload(first_quote, row["deadline"], started, completed))
               for row in rows]
    cutoffs._write_witnesses(path, records)
    first = rows[0]["deadline"]
    competing = cutoffs._witness_payload(second_quote, first, started, completed)
    cutoffs._write_witnesses(path, [(day, first, competing)])
    with duckdb.connect(str(path), read_only=True) as db:
        witnessed = audit(db, datetime.now(SHANGHAI))
        assert [row["receipt_status"] for row in witnessed] == ["截止前实读已留证"] * 2
        assert [row["quote"]["snapshot_id"] for row in witnessed] == [200] * 2
        assert db.execute("""
            SELECT DISTINCT request_params->>'pit_verified'
            FROM raw.import_batch WHERE dataset=?
        """, [cutoffs.WITNESS_DATASET]).fetchall() == [("false",)]
