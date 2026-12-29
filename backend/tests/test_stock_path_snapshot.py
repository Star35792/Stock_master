"""Read-only adapter tests on a disposable in-memory exchange calendar."""

import json
from datetime import date, timedelta

import duckdb
import pytest

from scripts.research import stock_path_snapshot as stock

SYMBOL = "600000.SH"
DAY = date(2025, 5, 1)


@pytest.fixture
def db():
    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            CREATE SCHEMA market;
            CREATE SCHEMA research;
            CREATE TABLE market.security AS
              SELECT '600000.SH' symbol,'stock' security_type,'SH' exchange,
                     DATE '2000-01-01' list_date, NULL::DATE delist_date;
            CREATE TABLE market.trading_calendar AS
              SELECT 'SH' exchange, DATE '2025-05-01' - i::INT trade_date, true is_open
              FROM range(-1,121) t(i);
            CREATE TABLE market.daily_bar AS
              SELECT symbol,security_type,trade_date,'none' adjust_type,
                     10.0 AS open, 10.0 high, 10.0 low, 10.0 AS close,
                     50.0 volume, 500.0 amount, 2.0 turnover_rate,
                     'trusted' quality_status, false is_suspect, false is_suspended,
                     'supplier' source_name, 1 selected_raw_id
              FROM market.security CROSS JOIN market.trading_calendar;
            CREATE TABLE market.corporate_action (
              symbol VARCHAR, ex_date DATE, action_type VARCHAR, cash_dividend DECIMAL,
              bonus_share_ratio DECIMAL, transfer_share_ratio DECIMAL,
              rights_issue_ratio DECIMAL, rights_issue_price DECIMAL, split_ratio DECIMAL,
              source_name VARCHAR, record_date DATE);
            CREATE TABLE market.security_status_event (
              symbol VARCHAR, trade_date DATE, status VARCHAR, source_name VARCHAR,
              batch_id INT, effective_from DATE, effective_to DATE);
            CREATE TABLE research.valuation_history AS
              SELECT symbol, trade_date, close, 5000.0 free_shares_a, 'mirror' source_name,
                     '2026-01-01' observed_at FROM market.daily_bar;
        """)
        yield conn


def report(db, *, valuation=True, symbols=None):
    ref = stock.reference(db, DAY, symbols or [SYMBOL])
    return stock.snapshot(db, ref, release="pinned", valuation=valuation)


def test_snapshot_exact_calendar_and_provenance_no_future_leak(db):
    original = report(db)
    assert original["research_only"] and not original["pit_verified"]
    assert original["status"] == "ok"
    assert original["start"] == DAY - timedelta(days=119)
    baseline, = original["results"]
    assert set(baseline["contiguous_sessions"].values()) == {120}
    assert baseline["momentum_60"]["flat"] == 60
    db.execute("""
        UPDATE market.daily_bar SET close=0
          WHERE trade_date NOT BETWEEN DATE '2025-01-02' AND DATE '2025-05-01';
        INSERT INTO market.daily_bar SELECT * REPLACE ('qfq' AS adjust_type)
          FROM market.daily_bar;
        INSERT INTO market.corporate_action VALUES
          ('600000.SH','2025-05-02','split',NULL,NULL,NULL,NULL,NULL,2,'s',NULL);
        INSERT INTO market.security_status_event VALUES
          ('600000.SH','2025-05-02','suspended','later',7,'2025-04-30','2025-05-03');
    """)
    assert report(db) == original
    db.execute("UPDATE market.daily_bar SET selected_raw_id=3 WHERE trade_date=?", [DAY])
    assert report(db)["results"][0]["inputs_sha256"] != baseline["inputs_sha256"]
    db.execute("UPDATE market.trading_calendar SET is_open=false WHERE trade_date=?", [DAY])
    with pytest.raises(stock.InputIssue, match="missing_session"):
        report(db)


def test_suspension_conflict_effective_range_then_no_stale_carry(db):
    db.execute("""
        INSERT INTO market.security_status_event VALUES
          ('600000.SH','2025-04-29','suspended','s',7,'2025-04-29','2025-04-30');
        DELETE FROM market.daily_bar WHERE trade_date >= DATE '2025-04-30';
    """)
    row, = report(db)["results"]
    assert row["status"] == "blocked"
    assert row["gaps"] == {
        "status_conflict": [DAY - timedelta(days=2)],
        "suspended": [DAY - timedelta(days=1)],
        "missing_bar": [DAY],
    }
    db.execute("""
        INSERT INTO market.security_status_event VALUES
          ('600000.SH','2025-04-30','normal','other',8,NULL,NULL)
    """)
    assert len(report(db)["results"][0]["gaps"]["status_conflict"]) == 2


def test_effective_actions_and_distinct_missing_share_reasons(db):
    db.execute("""
        INSERT INTO market.corporate_action VALUES
          ('600000.SH','2025-05-01','cash_dividend',1,NULL,NULL,NULL,NULL,NULL,'s','2025-04-30');
        UPDATE market.daily_bar SET close=9, low=9 WHERE trade_date='2025-05-01';
        UPDATE research.valuation_history SET source_name=' ' WHERE trade_date='2025-04-30';
        DELETE FROM research.valuation_history WHERE trade_date='2025-04-29';
    """)
    row, = report(db)["results"]
    assert row["momentum_60"]["flat"] == 60
    assert row["status"] == "partial"
    assert row["gaps"] == {
        "missing_valuation": [DAY - timedelta(days=2)],
        "missing_valuation_source": [DAY - timedelta(days=1)],
        "valuation_close_mismatch": [DAY],
    }
    assert row["turnover_std_60"] == {"native_turnover": 0, "turnover_proxy": None}
    db.execute("DROP TABLE research.valuation_history")
    row, = report(db, valuation=False)["results"]
    assert len(row["gaps"]["missing_valuation"]) == 120
    assert row["momentum_60"]["flat"] == 60


@pytest.mark.parametrize("change", [
    "volume=NULL", "amount=0", "volume=-1", "low=11", "is_suspended=NULL",
    "source_name=' '", "quality_status='manual_fixed'", "is_suspect=true", "is_suspended=true",
])
def test_unusable_last_bar_is_not_silently_accepted(db, change):
    db.execute(f"UPDATE market.daily_bar SET {change} WHERE trade_date=?", [DAY])
    assert report(db)["status"] == "blocked"


def test_lifetime_and_cross_symbol_isolation(db):
    result = report(db, symbols=["600001.SH", SYMBOL])
    assert result["status"] == "partial"
    good, absent = result["results"]
    assert good["status"] == "ok" and absent["status"] == "blocked"
    assert len(absent["gaps"]["unknown_lifetime"]) == 120
    db.execute("UPDATE market.security SET delist_date=?", [DAY])
    assert report(db)["results"][0]["gaps"] == {"outside_lifetime": [DAY]}


@pytest.mark.parametrize(("table", "reason"), [
    ("market.daily_bar", "duplicate_or_off_calendar_bar"),
    ("market.security", "ambiguous_security_lifetime"),
    ("research.valuation_history", "duplicate_valuation"),
])
def test_duplicate_inputs_fail_closed(db, table, reason):
    db.execute(f"INSERT INTO {table} SELECT * FROM {table}")
    with pytest.raises(stock.InputIssue, match=reason):
        report(db)


def test_cli_and_validation_never_fetch_or_write(db, monkeypatch, capsys):
    args = ["--as-of", str(DAY), "--symbol", SYMBOL.lower(), "--release-tag", "pinned"]
    for symbols in ([], [SYMBOL, SYMBOL.lower()], ["600000.SH;"], ["510300.SH"], ["x"] * 21):
        with pytest.raises(ValueError):
            stock.reference(db, DAY, symbols)
    with pytest.raises(stock.InputIssue, match="inconsistent_calendars"):
        stock.reference(db, DAY, ["000001.SZ"])
    assert stock.main(["--as-of", "2099-01-01", "--symbol", SYMBOL]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "session_not_settled"

    def read(day, symbols, release):
        assert day == DAY and symbols == [SYMBOL] and release == "pinned"
        return report(db)

    monkeypatch.setattr(stock, "read", read)
    assert stock.main(args) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["release"] == "pinned" and data["results"][0]["momentum_60"]["change_60"] == "0"
    db.execute("DELETE FROM market.daily_bar WHERE trade_date=?", [DAY])
    assert stock.main(args) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "blocked"


def test_reference_reader_closes_before_opening_the_same_pinned_warm_release(db, monkeypatch):
    warm = duckdb.connect(":memory:")
    warm.execute("CREATE SCHEMA market; CREATE SCHEMA research")
    for name in ("market.daily_bar", "research.valuation_history"):
        table = db.execute(f"SELECT sql FROM duckdb_tables() WHERE schema_name || '.' || "
                           f"table_name='{name}'").fetchone()[0]
        warm.execute(table)
        rows = db.execute(f"SELECT * FROM {name}").fetchall()
        warm.executemany(f"INSERT INTO {name} VALUES ({','.join('?' for _ in rows[0])})", rows)
        db.execute(f"DROP TABLE {name}")
    checks = []

    class Store:
        def table_globs(self, schema, table, tag):
            assert (schema, table, tag) == ("research", "valuation_history", "r1")
            return ["available"]

        def connect(self, *, release_tag, attach_control):
            assert release_tag == "r1" and not attach_control
            with pytest.raises(duckdb.ConnectionException):
                db.execute("SELECT 1")
            return warm

    def checked(store, tag, schema, table):
        checks.append((tag, schema, table))
        return "r1"

    def control(path, *, read_only, config):
        assert read_only and config["threads"] == 1 and config["max_temp_directory_size"] == "0B"
        return db

    monkeypatch.setattr(stock, "WarmLayerStore", Store)
    monkeypatch.setattr(stock, "checked_release", checked)
    monkeypatch.setattr(stock.duckdb, "connect", control)
    result = stock.read(DAY, [SYMBOL])
    assert result["status"] == "ok" and result["release"] == "r1"
    assert checks == [(None, "market", "daily_bar"), ("r1", "research", "valuation_history")]
