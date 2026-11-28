import json
from base64 import b64encode
from datetime import datetime
from hashlib import sha256

import duckdb
import pytest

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
                request_params JSON, finished_at TIMESTAMPTZ
            );
            CREATE TABLE market.trading_calendar (exchange VARCHAR, trade_date DATE, is_open BOOL);
        """)
        connection.executemany("INSERT INTO market.trading_calendar VALUES ('SH', ?, TRUE)",
                               [(day,) for day in FROZEN_SESSIONS])
        yield connection


def _quote(db, snapshot, body_time, *, lower="6.14", upper="7.50"):
    fields = [""] * 49
    fields[1:5] = ["Fixture", "600015", "6.82", "6.82"]
    fields[6], fields[30], fields[47], fields[48] = "12", body_time, upper, lower
    content = ('v_sh600015="' + "~".join(fields) + '";').encode()
    payload = json.dumps({
        "symbols": ["600015.SH"], "response_base64": b64encode(content).decode(),
        "body_sha256": sha256(content).hexdigest(),
    }, sort_keys=True)
    db.execute(
        "INSERT INTO raw.vendor_snapshot VALUES (?, ?, ?, 'tencent', ?, ?, ?)",
        [snapshot, snapshot, DATASET, DAY, payload, sha256(payload.encode()).hexdigest()],
    )


def _batch(db, batch_id, snapshot, observed, finished, *, strict=False, status="success"):
    meta = json.dumps({
        "snapshot_id": snapshot, "source_batch_id": snapshot,
        "observed_at_utc": observed.isoformat(), "trade_date": DAY.isoformat(),
        "require_before_auction": strict,
    })
    db.execute("INSERT INTO raw.import_batch VALUES (?, ?, 'tencent', ?, ?, ?)",
               [batch_id, DATASET, status, meta, finished])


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
