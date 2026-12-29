"""Read-only adapter tests on a disposable in-memory exchange calendar."""

import json
from datetime import date, timedelta
from decimal import Decimal

import duckdb
import pytest

from scripts.ingest.eastmoney import valuation_share_evidence as archive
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
                     50.0::DECIMAL(24,4) volume, 500.0 amount, 2.0 turnover_rate,
                     'trusted' quality_status, false is_suspect, false is_suspended,
                     'supplier' source_name, row_number() OVER (ORDER BY trade_date) selected_raw_id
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
    db.execute("UPDATE market.daily_bar SET selected_raw_id=1001 WHERE trade_date=?", [DAY])
    assert report(db)["results"][0]["inputs_sha256"] != baseline["inputs_sha256"]
    db.execute("UPDATE market.trading_calendar SET is_open=false WHERE trade_date=?", [DAY])
    with pytest.raises(stock.InputIssue, match="missing_session"):
        report(db)


def test_missing_optional_pointer_and_conflicting_identifiers_are_distinct(db):
    db.execute("UPDATE market.daily_bar SET selected_raw_id=NULL WHERE trade_date=?", [DAY])
    row, = report(db)["results"]
    assert row["missing_raw_id_dates"] == [DAY] and row["status"] == "ok"
    db.execute("UPDATE market.daily_bar SET selected_raw_id=-1 WHERE trade_date=?", [DAY])
    row, = report(db)["results"]
    assert row["gaps"]["invalid_or_reused_raw_id"] == [DAY] and row["status"] == "blocked"
    db.execute("UPDATE market.daily_bar SET selected_raw_id=17 WHERE trade_date=?", [DAY])
    row, = report(db)["results"]
    assert len(row["gaps"]["invalid_or_reused_raw_id"]) == 2


def test_cross_stock_receipt_reuse_is_bound_to_digest_and_cannot_be_a_share_candidate(db):
    db.execute("DELETE FROM research.valuation_history WHERE trade_date=?", [DAY])
    before, = report(db)["results"]
    db.execute("""
        INSERT INTO market.security SELECT * REPLACE ('600001.SH' AS symbol) FROM market.security;
        INSERT INTO market.daily_bar SELECT * REPLACE ('600001.SH' AS symbol)
          FROM market.daily_bar WHERE trade_date='2025-05-01';
    """)
    ref = stock.reference(db, DAY, [SYMBOL, "600001.SH"])
    result = stock.snapshot(db, ref, release="pinned", valuation=True, review_archived_shares=True)
    left, right = result["results"]
    assert before["inputs_sha256"] != left["inputs_sha256"]
    assert left["status"] == right["status"] == "blocked"
    assert result["archived_review"]["collection_hint"]["candidate_dates"] == []
    assert not result["archived_review"]["receipts"]
    assert report(db)["results"] == [before]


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
    with pytest.raises(stock.InputIssue, match="empty_release_tag"):
        stock.read(DAY, [SYMBOL], " ")
    assert stock.main(["--as-of", "2099-01-01", "--symbol", SYMBOL]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "session_not_settled"

    def read(day, symbols, release, *, review_archived_shares):
        assert not review_archived_shares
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
    monkeypatch.setattr(stock, "valuation_layers", lambda store, tag: ["available"])
    monkeypatch.setattr(stock, "daily_bar_layers", lambda store, tag: ["available"])
    monkeypatch.setattr(stock.duckdb, "connect", control)
    result = stock.read(DAY, [SYMBOL])
    assert result["status"] == "ok" and result["release"] == "r1"
    assert checks == [(None, "market", "daily_bar"), ("r1", "research", "valuation_history")]


def _review(db, monkeypatch, fetch):
    db.execute("UPDATE research.valuation_history SET source_name='eastmoney'")
    monkeypatch.setattr(archive, "_archive", fetch)
    published = report(db)
    ref = stock.reference(db, DAY, [SYMBOL])
    result = stock.snapshot(
        db, ref, release="pinned", valuation=True, review_archived_shares=True,
    )
    extra = result.pop("archived_review")
    assert result == published
    assert extra["research_only"] and not extra["pit_verified"]
    assert not extra["published"] and not extra["execution_eligible"]
    return extra


def _packet(d):
    entry = archive.Share(Decimal(10), Decimal(5000), "eastmoney", "2025-12-01")
    return (1, 2, {SYMBOL: entry}, "a"*64)


def test_supplement_is_separate_and_never_revives_native_or_published_results(db, monkeypatch):
    db.execute("DELETE FROM research.valuation_history WHERE trade_date=?", [DAY])
    db.execute("UPDATE market.daily_bar SET turnover_rate=NULL")
    calls = []

    def fetch(day):
        calls.append(day)
        return _packet(day)

    extra = _review(db, monkeypatch, fetch)
    assert calls == [DAY]
    row, = extra["results"]
    assert row["contiguous_sessions"] == 120
    assert row["reviewed_dates"] == [DAY] and not row["unresolved_dates"]
    assert row["turnover_proxy_std_60"] == row["turnover_proxy_convergence_120"] == 0
    assert not any("native" in key for key in row)
    original, = report(db)["results"]
    assert original["turnover_std_60"] == {"native_turnover": None, "turnover_proxy": None}
    assert original["gaps"]["missing_valuation"] == [DAY]


def test_one_other_stock_published_for_day_prevents_any_archive_overlay(db, monkeypatch):
    db.execute("UPDATE research.valuation_history SET symbol='600001.SH' WHERE trade_date=?", [DAY])
    extra = _review(db, monkeypatch, lambda _: pytest.fail("must not inspect published day"))
    assert extra["receipts"][0]["reason"] == "already_published_day"
    assert extra["results"][0]["unresolved_dates"] == [DAY]


def test_absent_evidence_conflict_and_busy_ledger_are_separate(db, monkeypatch):
    db.execute(
        "DELETE FROM research.valuation_history WHERE trade_date>=?", [DAY-timedelta(days=3)],
    )

    def fetch(d):
        if d == DAY - timedelta(days=3):
            return None
        if d == DAY - timedelta(days=2):
            raise archive.Rejected("incomplete_or_ambiguous_receipt")
        if d == DAY - timedelta(days=1):
            raise duckdb.IOException("do not expose this path")
        pytest.fail("do not keep retrying database locks")

    extra = _review(db, monkeypatch, fetch)
    assert extra["missing_archive"] == [DAY-timedelta(days=3)]
    assert extra["collection_hint"] == dict(
        module="scripts.ingest.eastmoney.collect_historical_valuations",
        date_argument="--trade-date", dataset=archive.DATASET, raw_only=True, executed=False,
        candidate_dates=extra["missing_archive"], recheck_tasks_and_release=True,
        before_shanghai_date=stock.datetime.now(stock.SHANGHAI).date(),
        requires_write_lock=True,
    )
    assert [r.get("reason") for r in extra["receipts"]] == [
        None, "incomplete_or_ambiguous_receipt", "archive_read_unavailable",
        "archive_read_unavailable",
    ]
    assert len(extra["results"][0]["unresolved_dates"]) == 4
    assert extra["results"][0]["turnover_proxy_std_60"] is None


def test_same_day_is_missing_but_never_suggested_to_the_historical_collector(db, monkeypatch):
    class Clock:
        @classmethod
        def now(cls, zone):
            assert zone == stock.SHANGHAI
            return cls()

        def date(self):
            return DAY

    monkeypatch.setattr(stock, "datetime", Clock)
    prior = DAY - timedelta(days=1)
    db.execute("DELETE FROM research.valuation_history WHERE trade_date>=?", [prior])
    extra = _review(db, monkeypatch, lambda d: None)
    assert extra["missing_archive"] == [prior, DAY]
    assert extra["collection_hint"]["candidate_dates"] == [prior]
    assert extra["collection_hint"]["before_shanghai_date"] == DAY


def test_candidate_requires_at_least_one_source_compatible_missing_stock(db, monkeypatch):
    db.execute("DELETE FROM research.valuation_history WHERE trade_date=?", [DAY])
    monkeypatch.setattr(archive, "_archive", lambda d: None)

    def check(names):
        return stock.snapshot(
            db, stock.reference(db, DAY, names), release="pinned", valuation=True,
            review_archived_shares=True,
        )["archived_review"]

    single = check([SYMBOL])
    assert single["missing_archive"] == [DAY]
    assert single["results"][0]["reason"] == "different_published_source"
    assert not single["collection_hint"]["candidate_dates"]
    db.execute("""
        INSERT INTO market.security SELECT * REPLACE ('600001.SH' AS symbol) FROM market.security;
        INSERT INTO market.daily_bar SELECT * REPLACE (
            '600001.SH' AS symbol, selected_raw_id+200 AS selected_raw_id) FROM market.daily_bar;
        INSERT INTO research.valuation_history SELECT * REPLACE (
            '600001.SH' AS symbol, 'eastmoney' AS source_name) FROM research.valuation_history
    """)
    mixed = check([SYMBOL, "600001.SH"])
    assert mixed["collection_hint"]["candidate_dates"] == [DAY]
    db.execute("UPDATE market.daily_bar SET selected_raw_id=0 WHERE trade_date=? "
               "AND symbol='600001.SH'", [DAY])
    blocked = check([SYMBOL, "600001.SH"])
    assert blocked["missing_archive"] == [DAY]
    assert not blocked["collection_hint"]["candidate_dates"]


def test_age_and_source_boundaries_are_visible(db, monkeypatch):
    db.execute("DELETE FROM research.valuation_history WHERE trade_date<=?", [DAY])
    extra = _review(db, monkeypatch, _packet)
    row, = extra["results"]
    assert len(extra["unreviewed_dates"]) == len(row["unresolved_dates"]) == 80
    assert row["contiguous_sessions"] == len(row["reviewed_dates"]) == 40
    assert len(extra["receipts"]) == 120
    db.execute("""
        INSERT INTO research.valuation_history VALUES
        ('600000.SH','2025-04-30',10.0,5000.0,'another_source','2026-01-01')
    """)
    result = stock.snapshot(
        db, stock.reference(db, DAY, [SYMBOL]), release="pinned", valuation=True,
        review_archived_shares=True,
    )
    assert result["archived_review"]["results"][0]["reason"] == "different_published_source"


def test_reconcile_bad_universe_and_overvolume_without_losing_another_valid_day(db, monkeypatch):
    start = DAY - timedelta(days=2)
    db.execute("DELETE FROM research.valuation_history WHERE trade_date>=?", [start])
    db.execute("""
        INSERT INTO market.daily_bar
        SELECT * REPLACE('600001.SH' AS symbol, 0 AS close)
        FROM market.daily_bar WHERE trade_date=?
    """, [start])
    db.execute("UPDATE market.daily_bar SET volume=6000 WHERE trade_date=?", [start+timedelta(1)])
    extra = _review(db, monkeypatch, _packet)
    row, = extra["results"]
    assert row["reviewed_dates"] == [DAY] and row["contiguous_sessions"] == 1
    assert row["issues"] == [
        dict(trade_date=start, reason="invalid_trusted_universe"),
        dict(trade_date=start+timedelta(1), reason="volume_above_matched_shares"),
    ]


def test_published_partial_days_do_not_consume_the_archive_review_budget(db, monkeypatch):
    eligible = DAY - timedelta(days=40)
    db.execute("DELETE FROM research.valuation_history WHERE trade_date=?", [eligible])
    db.execute("UPDATE research.valuation_history SET symbol='600001.SH' WHERE trade_date>?",
               [eligible])
    extra = _review(db, monkeypatch, _packet)
    assert extra["unreviewed_dates"] == []
    assert extra["results"][0]["reviewed_dates"] == [eligible]
    assert len(extra["results"][0]["unresolved_dates"]) == 40


@pytest.mark.parametrize("ancestor", [False, True])
def test_missing_declared_valuation_table_is_not_an_empty_release(tmp_path, monkeypatch, ancestor):
    class Store:
        base_release_tag = None

        def table_globs(self, *args):
            return [tmp_path / "older" / "research" / "valuation_history"] if ancestor else []

        def release_lineage(self, tag):
            return ["pinned", "older"] if ancestor else ["pinned"]

        def release_path(self, tag):
            return tmp_path if tag == "pinned" else tmp_path / "older"

    (tmp_path / "export_summary.json").write_text(json.dumps({
        "release_tag": "pinned", "all_ok": True,
        "tables": [{"schema": "research", "table": "valuation_history"}],
    }), encoding="utf-8")
    if ancestor:
        older = tmp_path / "older"
        path = older / "research" / "valuation_history"
        path.mkdir(parents=True)
        with duckdb.connect(":memory:") as con:
            con.execute("COPY (SELECT DATE '2025-04-30' AS trade_date) TO ? (FORMAT PARQUET)",
                        [str(path / "data_0.parquet")])
        (older / "export_summary.json").write_text(json.dumps({
            "release_tag": "older", "all_ok": True,
            "tables": [{"schema": "research", "table": "valuation_history", "mode": "snapshot",
                        "row_count": 1, "min_date": "2025-04-30", "max_date": "2025-04-30"}],
        }), encoding="utf-8")
    monkeypatch.setattr(stock, "WarmLayerStore", Store)
    monkeypatch.setattr(stock, "checked_release", lambda *args: "pinned")
    monkeypatch.setattr(stock, "daily_bar_layers", lambda store, tag: ["available"])
    with pytest.raises(stock.InputIssue, match="missing_declared_valuation"):
        stock.read(DAY, [SYMBOL], review_archived_shares=True)
    if ancestor:
        # An older declaration hidden behind a valid snapshot no longer counts.
        instance = Store()
        instance.release_lineage = lambda tag: ["older", "pinned"]
        stock._check_valuation_chain(instance, "older")
