"""Exercise price-layer selection and the reference slice without a live database."""

import json
from contextlib import nullcontext
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from scripts.research import stock_candle_snapshot as candles, stock_path_snapshot as stock

DAY = date(2025, 6, 25)
SYMBOL = "600000.SH"
LAYERS = [Path(tag) / "market" / "daily_bar" for tag in ("new", "base")]


@pytest.fixture
def db():
    with duckdb.connect(":memory:", config=candles.LIMITS) as con:
        con.execute("""
            CREATE SCHEMA market;
            CREATE TABLE market.security AS
              SELECT '600000.SH' symbol,'stock' security_type,'SH' exchange,
                     DATE '2000-01-01' list_date, NULL::DATE delist_date;
            CREATE TABLE market.trading_calendar AS
              SELECT 'SH' exchange, DATE '2025-06-25' - i::INT trade_date, true is_open
              FROM range(-1,26) t(i);
            CREATE TABLE market.corporate_action (
              symbol VARCHAR, ex_date DATE, action_type VARCHAR, cash_dividend DECIMAL,
              bonus_share_ratio DECIMAL, transfer_share_ratio DECIMAL,
              rights_issue_ratio DECIMAL, rights_issue_price DECIMAL, split_ratio DECIMAL,
              source_name VARCHAR, record_date DATE);
            CREATE TABLE market.security_status_event (
              symbol VARCHAR, trade_date DATE, status VARCHAR, source_name VARCHAR,
              batch_id INT, effective_from DATE, effective_to DATE);
            CREATE TABLE bars AS
              WITH t AS (
                SELECT trade_date, row_number() OVER (ORDER BY trade_date) i
                FROM market.trading_calendar
              )
              SELECT 'base' layer, symbol, security_type, trade_date,'none' adjust_type,
                     (99+i)::DECIMAL(18,4) AS open, (103+i)::DECIMAL(18,4) high,
                     (98+i)::DECIMAL(18,4) low, (100+i)::DECIMAL(18,4) AS close,
                     50.0::DECIMAL(24,4) volume, 5000.0 amount,
                     'trusted' quality_status, false is_suspect, false is_suspended,
                     'feed' source_name, i selected_raw_id
              FROM market.security CROSS JOIN t;
            CREATE MACRO read_parquet(path, hive_partitioning:=true, union_by_name:=true)
            AS TABLE SELECT * EXCLUDE(layer) FROM bars WHERE layer=split_part(path,'/',1);
        """)
        yield con


def report(db, symbols=None):
    ref = stock.reference(db, DAY, symbols or [SYMBOL], history=candles.HISTORY)
    return candles.snapshot(db, ref, LAYERS, "new")


def test_only_settled_trusted_prices_and_no_valuation_needed(db):
    original = report(db)
    assert original["status"] == "ok" and original["start"] == DAY - timedelta(days=24)
    assert original["research_only"] and not original["execution_eligible"]
    assert original["calendar_shortfall"] == 0 and original["layers"] == ["new", "base"]
    result, = original["results"]
    assert result["today"]["upper"] == 3 and result["today"]["lower"] == 1
    assert result["normalized_shadows"]["lower"]["mean_20"] == "1"
    db.execute("""
        UPDATE bars SET high=500.0 WHERE trade_date IN ('2025-05-31', '2025-06-26');
        INSERT INTO bars SELECT * REPLACE ('qfq' AS adjust_type) FROM bars;
        INSERT INTO market.security_status_event VALUES
          ('600000.SH','2025-06-26','suspended','s',7,'2025-06-24','2025-06-26');
    """)
    assert report(db) == original
    db.execute("UPDATE bars SET high=high+1 WHERE trade_date=?", [DAY])
    assert report(db)["results"][0]["inputs_sha256"] != result["inputs_sha256"]


@pytest.mark.parametrize(("field", "reason"), [
    ("security_type='index'", "wrong_security_type"),
    ("quality_status='rejected'", "untrusted_bar"),
    ("is_suspect=true", "untrusted_bar"),
    ("low=NULL", "untrusted_bar"),
    ("amount=0", "no_trades"),
    ("is_suspended=true", "status_conflict"),
    ("selected_raw_id=-1", "invalid_or_reused_raw_id"),
])
def test_bad_replacement_does_not_revive_a_previous_valid_bar(db, field, reason):
    db.execute("""
        INSERT INTO bars SELECT * REPLACE ('new' AS layer) FROM bars WHERE trade_date=?
    """, [DAY])
    db.execute(f"UPDATE bars SET {field} WHERE layer='new'")
    row, = report(db)["results"]
    assert row["status"] == "blocked" and row["gaps"] == {reason: [DAY]}
    db.execute("INSERT INTO bars SELECT * FROM bars WHERE layer='new'")
    assert report(db)["results"][0]["gaps"] == {"duplicate_bar": [DAY]}


def test_numeric_source_column_cannot_bypass_structured_rejection(db):
    db.execute("ALTER TABLE bars ALTER COLUMN source_name SET DATA TYPE BIGINT USING 3")
    row, = report(db)["results"]
    assert row["status"] == "blocked" and len(row["gaps"]["untrusted_bar"]) == 25


def test_cross_stock_conflict_is_in_both_reports_and_digests(db):
    original = report(db)["results"][0]
    db.execute("""
        INSERT INTO market.security SELECT * REPLACE ('600001.SH' AS symbol) FROM market.security;
        INSERT INTO bars SELECT * REPLACE ('600001.SH' AS symbol, high+1 AS high)
        FROM bars WHERE trade_date='2025-06-25'
    """)
    a, b = report(db, [SYMBOL, "600001.SH"])["results"]
    assert a["inputs_sha256"] != original["inputs_sha256"]
    for row in (a, b):
        assert row["gaps"]["invalid_or_reused_raw_id"] == [DAY]
        assert row["today"] is None
    db.execute("UPDATE bars SET selected_raw_id=NULL WHERE symbol='600001.SH'")
    a, b = report(db, [SYMBOL, "600001.SH"])["results"]
    assert a == original and b["missing_raw_id_dates"] == [DAY]
    assert b["status"] == "partial" and b["comparable_prices"] == 1


def test_suspension_and_uncertain_action_affect_different_series(db):
    db.execute("""
        INSERT INTO market.corporate_action VALUES
          ('600000.SH','2025-06-21','split',NULL,NULL,NULL,NULL,NULL,2,'s',NULL)
    """)
    row, = report(db)["results"]
    assert row["amplitude_20"]["mean"] is not None and row["comparable_prices"] == 5
    db.execute("""
        INSERT INTO market.security_status_event VALUES
          ('600000.SH','2025-06-24','suspended','feed',5,NULL,NULL);
        DELETE FROM bars WHERE trade_date='2025-06-24'
    """)
    row, = report(db)["results"]
    assert row["gaps"]["suspended"] == [DAY - timedelta(days=1)]
    assert row["contiguous_prices"] == 1 and row["amplitude_20"]["mean"] is None
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date='2025-06-20'")
    with pytest.raises(stock.InputIssue, match="off_calendar_bar"):
        report(db)


def test_cli_never_reads_valuation_or_raw_and_fails_before_db_on_bad_input(db, monkeypatch, capsys):
    calls = []

    def connect(path, **kwargs):
        calls.append((path, kwargs))
        return nullcontext(db)

    monkeypatch.setattr(candles, "duckdb", SimpleNamespace(connect=connect, Error=duckdb.Error))
    monkeypatch.setattr(candles, "WarmLayerStore", object)
    monkeypatch.setattr(candles, "checked_release", lambda *args: "new")
    monkeypatch.setattr(candles, "daily_bar_layers", lambda store, tag: LAYERS)
    for day, symbol in [("2099-01-01", SYMBOL), (str(DAY), "510300.SH")]:
        assert candles.main(["--as-of", day, "--symbol", symbol]) == 1
        assert json.loads(capsys.readouterr().out)["status"] == "blocked"
        assert not calls
    assert candles.main(["--as-of", str(DAY), "--symbol", SYMBOL]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ok" and not data["pit_verified"]
    assert calls[0][1]["read_only"] and calls[1][0] == ":memory:" and len(calls) == 2
