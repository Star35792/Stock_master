import json
from datetime import date, datetime, time
from decimal import Decimal as D
from hashlib import sha256
from types import SimpleNamespace

import duckdb
import pytest

from scripts.research import audit_stock_touch_windows as audit
from scripts.research.audit_stock_historical_bands import inferred_band
from scripts.research.audit_stock_touch_windows import (
    DATASET,
    SAMPLE_DATE,
    SAMPLE_ID,
    SHANGHAI,
    SYMBOL,
    MinuteBar,
    Request,
    _expected_endpoints,
    detect,
    read_sample,
)


def _at(hour, minute):
    return datetime.combine(SAMPLE_DATE, time(hour, minute), SHANGHAI)


def _bar(hour, minute, low):
    return MinuteBar(_at(hour, minute), D("6.80"), D("6.85"), D(low), D("6.80"), D(200))


def test_touch_before_activation_straddling_expiry_and_inside_are_distinct():
    bars = [_bar(10, 50, "6.74"), _bar(10, 55, "6.75"), _bar(11, 5, "6.75"),
            _bar(11, 15, "6.74"), _bar(11, 20, "6.74")]
    window = {"activate": _at(10, 52), "expire": _at(11, 12)}
    equal = detect(bars, **window, allow_equal=True)
    strict = detect(bars, **window, allow_equal=False)
    assert equal == {
        "before": [bars[0]], "inside": [bars[2]], "boundary": [bars[1], bars[3]],
        "after": [bars[4]],
    }
    assert strict == {
        "before": [bars[0]], "inside": [], "boundary": [bars[3]], "after": [bars[4]],
    }


def test_open_and_close_buckets_cannot_confirm_continuous_touches():
    bars = [_bar(9, 35, "6.70"), _bar(15, 0, "6.70")]
    result = detect(bars, activate=_at(9, 30), expire=_at(14, 57), allow_equal=True)
    assert result["inside"] == []
    assert result["boundary"] == bars


def test_activation_at_label_is_ambiguous_until_strictly_after_label():
    bar = _bar(13, 10, "6.75")
    at_label = detect([bar], activate=_at(13, 10), expire=_at(14, 57), allow_equal=True)
    after_label = detect([bar], activate=_at(13, 11), expire=_at(14, 57), allow_equal=True)
    assert at_label["boundary"] == [bar] and at_label["before"] == []
    assert after_label["before"] == [bar] and after_label["boundary"] == []


def test_expiry_at_bucket_start_or_end_is_not_an_in_window_confirmation():
    bar = _bar(11, 15, "6.74")
    for expire in (_at(11, 10), _at(11, 15)):
        result = detect([bar], activate=_at(11, 0), expire=expire, allow_equal=False)
        assert result["boundary"] == [bar] and result["inside"] == []


def test_sell_uses_high_and_does_not_count_an_equal_high_as_traded_through():
    bar = _bar(10, 0, "6.70")
    window = {"activate": _at(9, 30), "expire": _at(14, 57), "side": "sell"}
    assert detect([bar], **window, limit=D("6.84"), allow_equal=False)["inside"] == [bar]
    assert detect([bar], **window, limit=D("6.85"), allow_equal=False)["inside"] == []
    assert detect([bar], **window, limit=D("6.85"), allow_equal=True)["inside"] == [bar]


def _seed(db, *, missing=False, wrong_daily=False):
    db.execute("""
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
        CREATE TABLE market.daily_bar (
            symbol VARCHAR, trade_date DATE, security_type VARCHAR, adjust_type VARCHAR,
            quality_status VARCHAR, source_count INT, is_suspect BOOL, is_suspended BOOL,
            open DECIMAL, high DECIMAL, low DECIMAL, close DECIMAL, volume DECIMAL,
            created_at TIMESTAMPTZ, updated_at TIMESTAMPTZ
        );
    """)
    request = Request(SYMBOL, SAMPLE_DATE, SAMPLE_DATE, "5")
    endpoints = _expected_endpoints(SAMPLE_DATE)
    rows = [[str(SAMPLE_DATE), end.strftime("%Y%m%d%H%M%S") + "000", request.vendor_code,
             "6.8", "6.85", "6.72", "6.8", "200", "1350", "3"]
            for end in (endpoints[:-1] if missing else endpoints)]
    payload = json.dumps({
        "request": request.parameters(), "rows": rows, "fields": request.fields.split(","),
        "error_code": "0",
    }, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    digest = sha256(payload.encode()).hexdigest()
    meta = json.dumps({"response_sha256": digest, "observed_at_utc": _at(16, 0).isoformat()})
    db.execute("INSERT INTO raw.vendor_snapshot VALUES (?, 7, ?, 'baostock', ?, ?, ?)",
               [SAMPLE_ID, DATASET, SAMPLE_DATE, payload, digest])
    db.execute("INSERT INTO raw.import_batch VALUES (7, ?, 'baostock', 'success', ?, ?)",
               [DATASET, meta, _at(16, 1)])
    db.execute("""
        INSERT INTO market.daily_bar VALUES
        (?, ?, 'stock', 'none', 'trusted', 2, FALSE, FALSE, 6.8, 6.85, 6.72, 6.8, ?, ?, ?)
    """, [SYMBOL, SAMPLE_DATE, 9_601 if wrong_daily else 9_600, _at(16, 0), _at(16, 0)])


@pytest.mark.parametrize(
    ("options", "cutoff", "error"),
    [
        ({}, _at(16, 2), None),
        ({}, _at(16, 1), "receipt unavailable"),
        ({"missing": True}, _at(16, 2), "minute labels"),
        ({"wrong_daily": True}, _at(16, 2), "matching dual-source"),
    ],
)
def test_read_sample_enforces_availability_calendar_and_daily_crosscheck(options, cutoff, error):
    with duckdb.connect(":memory:") as db:
        _seed(db, **options)
        if error:
            with pytest.raises(ValueError, match=error):
                read_sample(db, as_of=cutoff)
        else:
            batch, bars = read_sample(db, as_of=cutoff)
            assert batch == 7 and len(bars) == 48


def test_historical_diagnostic_displays_minute_conflict_and_activation_boundary(monkeypatch):
    monkeypatch.setattr(audit, "HISTORICAL_SYMBOL", SYMBOL)
    monkeypatch.setattr(audit, "HISTORICAL_ORDERS", ((SAMPLE_DATE, SAMPLE_ID, "buy", D("6.75")),))
    with duckdb.connect(":memory:") as db:
        _seed(db)
        db.execute("UPDATE market.daily_bar SET source_count=1, high=6.86")
        table = audit.historical_report(db, as_of=_at(16, 2))
        data_rows = table.splitlines()[2:]
        assert len(data_rows) == 2
        assert all("冲突，高" in row and row.endswith("| 0 |") for row in data_rows)
        assert "09:30 至 14:57 | 46，首个标签 09:40 | 09:35、15:00" in data_rows[0]
        assert "09:35 至 14:57 | 45，首个标签 09:45 | 09:35、09:40、15:00" in data_rows[1]


def test_short_window_keeps_source_conflicts_and_the_original_budget(monkeypatch):
    monkeypatch.setattr(audit, "SHORT_WINDOW_SAMPLES", (
        (SYMBOL, SAMPLE_DATE, SAMPLE_ID, ((SAMPLE_DATE, D("6.75")), (SAMPLE_DATE, D(51)))),
    ))
    with duckdb.connect(":memory:") as db:
        _seed(db)
        db.execute("ALTER TABLE market.daily_bar ADD amount DECIMAL(24,4) DEFAULT 64800")
        db.execute("UPDATE market.daily_bar SET high=6.86, low=6.71, amount=64801")
        table = audit.short_window_report(db, as_of=_at(16, 2))
    assert "高 6.860/6.85；低 6.710/6.72；成交额 64801.0000/64800" in table
    assert "6.75 | 09:30 至 14:57 | < | 46 | 09:40（6.72） | 09:35、15:00" in table
    assert "6.75 | 09:35 至 14:57 | ≤ | 45 | 09:45（6.72）" in table
    expensive = [line for line in table.splitlines() if "| 51.00 |" in line]
    assert len(expensive) == 4 and all(line.endswith("| 否 |") for line in expensive)
    assert "空仓、零委托、零成交" in table


def test_historical_band_uses_corroborated_prior_close_and_rejects_conflicts():
    values = {"open": "9.09", "high": "9.22", "low": "9.05", "close": "9.09",
              "volume": "200", "amount": "1818"}
    bar = SimpleNamespace(
        **{key: D(value) for key, value in values.items()},
        pre_close=D("9.15"), symbol="601998.SH", trade_date=date(2026, 10, 16),
        is_suspended=False, special_treatment_status="normal", security_type="stock",
        source_name="hithink_finance_dump",
    )
    raw = {**values, "preclose": "9.15", "tradestatus": "1", "isST": "0"}
    assert inferred_band(bar, raw, D("9.15")) == (D("10.07"), D("8.24"))
    for key, value in (("isST", "1"), ("tradestatus", "0"), ("preclose", "9.14"),
                       ("volume", "201"), ("amount", "1817")):
        with pytest.raises(ValueError, match="conflicts"):
            inferred_band(bar, {**raw, key: value}, D("9.15"))
    for status in ("ST", None):
        bar.special_treatment_status = status
        with pytest.raises(ValueError, match="conflicts"):
            inferred_band(bar, raw, D("9.15"))
    bar.special_treatment_status = "normal"
    with pytest.raises(ValueError, match="conflicts"):
        inferred_band(bar, raw, D("9.14"))
    bar.low = D("8.23")
    with pytest.raises(ValueError, match="outside the inferred band"):
        inferred_band(bar, {**raw, "low": "8.23"}, D("9.15"))
