"""The minute audit may reconcile raw receipts, but it may not consume them as factors."""

import json
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from scripts.ingest import baostock_minute_inventory as archive
from scripts.research import intraday_coverage as coverage, stock_path_snapshot as market
from scripts.research.intraday_volume_impact import interval_ends

SYMBOL = "601997.SH"
DAY = date(2025, 5, 30)
DAYS = sorted(d for i in range(14) if (d := DAY - timedelta(days=i)).weekday() < 5)
TWENTY = sorted(d for i in range(28) if (d := DAY - timedelta(days=i)).weekday() < 5)
LAYERS = [Path("pinned/market/daily_bar")]


@pytest.fixture
def db(request):
    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            CREATE SCHEMA raw;
            CREATE TABLE raw.import_batch (
                id BIGINT, source_name VARCHAR, source_type VARCHAR, dataset VARCHAR,
                status VARCHAR, row_count BIGINT, accepted_count BIGINT, rejected_count BIGINT,
                error_message VARCHAR, file_path VARCHAR, started_at TIMESTAMPTZ,
                finished_at TIMESTAMPTZ, request_params JSON
            );
            CREATE TABLE raw.vendor_snapshot (
                id BIGINT, batch_id BIGINT, dataset VARCHAR, source_name VARCHAR,
                snapshot_date DATE, raw_payload JSON, row_hash VARCHAR
            );
            CREATE SCHEMA market;
            CREATE TABLE market.security AS
              SELECT '601997.SH' symbol,'stock' security_type,'SH' exchange,
                     DATE '2020-01-01' list_date, NULL::DATE delist_date;
            CREATE TABLE market.corporate_action (
              symbol VARCHAR, ex_date DATE, action_type VARCHAR, cash_dividend DECIMAL,
              bonus_share_ratio DECIMAL, transfer_share_ratio DECIMAL,
              rights_issue_ratio DECIMAL, rights_issue_price DECIMAL, split_ratio DECIMAL,
              source_name VARCHAR, record_date DATE);
            CREATE TABLE market.security_status_event (
              symbol VARCHAR, trade_date DATE, status VARCHAR, source_name VARCHAR,
              batch_id INT, effective_from DATE, effective_to DATE);
        """)
        conn.execute("""
            CREATE TABLE market.trading_calendar AS
              SELECT 'SH' exchange, d AS trade_date, true is_open, false is_half_day,
                     lag(d) OVER (ORDER BY d) AS previous_trade_date,
                     lead(d) OVER (ORDER BY d) AS next_trade_date FROM unnest(?) t(d)
        """, [getattr(request, "param", DAYS)])
        conn.execute("""
            CREATE TABLE bars AS
              SELECT symbol, security_type, trade_date, 'none' adjust_type, 9.00 AS open,
                     11.00 high, 8.00 low, 10.00 AS close, 4800.00 volume, 48000.00 amount,
                     'trusted' quality_status, false is_suspect, false is_suspended,
                     'trusted-feed' source_name, row_number() OVER () selected_raw_id
              FROM market.security CROSS JOIN market.trading_calendar;
            CREATE MACRO read_parquet(path, hive_partitioning:=true, union_by_name:=true)
              AS TABLE SELECT * FROM bars
        """)
        yield conn


def add(db, d=DAY, *, batch=1, fault=None, symbol=SYMBOL):
    req = archive.Request(symbol, d, d, "5")
    params = req.parameters()
    rows = [
        [str(d), end.strftime("%Y%m%d%H%M%S000"), req.vendor_code, "9.0000", "11", "8",
         "10.00", "100", "1000", "3"]
        for end in interval_ends(d)
    ]
    if fault == "order":
        rows[22], rows[23] = rows[23], rows[22]
    elif fault == "lunch":
        rows[24][1] = d.strftime("%Y%m%d120500000")
    elif fault == "duplicate":
        rows[7] = rows[6]
    elif fault == "truncated":
        rows.pop()
    elif fault == "code":
        rows[0][2] = "sz.000001"
    elif fault == "adjusted":
        rows[0][-1] = "2"
    elif fault == "impossible":
        rows[0][8] = "800"
        for row in rows[1:5]:
            row[8] = "1050"
    elif isinstance(fault, tuple):
        rows[0][fault[0]] = fault[1]
    data = dict(request=params, fields=req.fields.split(","), rows=rows, error_code="0",
                error_message="")
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"))
    digest = sha256(raw.encode()).hexdigest()
    stamp = datetime(d.year, d.month, d.day, 8, tzinfo=UTC)
    settings = dict(params, observed_at_utc=stamp.isoformat(), response_sha256=digest,
                    research_scope="raw_only", pit_verified=False)
    db.execute("""
        INSERT INTO raw.import_batch VALUES
         (?, ?, 'api', ?, 'success', 48, 48, 0, NULL, NULL, ?, ?, ?)
    """, [batch, archive.SOURCE, archive.DATASET, stamp, stamp, json.dumps(settings)])
    db.execute("INSERT INTO raw.vendor_snapshot VALUES (?,?,?,?,?,?,?)",
               [100+batch, batch, archive.DATASET, archive.SOURCE, d, raw, digest])


def report(db):
    ref = market.reference(db, DAY, [SYMBOL], history=10)
    data = archive.inspect(db, ref.symbols, coverage._calendar(db, ref))
    return coverage.review(db, ref, LAYERS, data, "pinned")


def test_complete_alignment_still_never_infers_a_factor_or_market_publication(db):
    for i, d in enumerate(DAYS, 1):
        add(db, d, batch=i)
    result = report(db)
    assert result["status"] == "matched" and result["evidence_only"]
    assert result["research_only"] and not result["execution_eligible"]
    assert not result["minute_data_published"] and not result["pit_verified"]
    stock, = result["results"]
    assert stock["matched_dates"] == DAYS and not stock["reconcile_dates"]
    assert not stock["missing_archive"] and stock["sessions"][0]["receipt"]["batch_id"] == 1
    encoded = json.dumps(result, default=str)
    for forbidden in ("raw_payload", "high_impact", '"1000"', "request_params", "observed_at_utc"):
        assert forbidden not in encoded
    add(db, DAY + timedelta(days=3), batch=21)
    add(db, symbol="600000.SH", batch=22)
    assert report(db) == result


def test_coverage_and_conflicts_are_separate_even_on_the_same_day(db):
    assert report(db)["results"][0]["missing_archive"] == DAYS
    add(db)
    db.execute("UPDATE bars SET low=7.99, amount=47999.99 WHERE trade_date=?", [DAY])
    row, = report(db)["results"]
    assert row["missing_archive"] == DAYS[:-1] and row["reconcile_dates"] == [DAY]
    assert row["sessions"][-1]["mismatches"] == ["low", "amount"] and not row["matched_dates"]
    db.execute("DELETE FROM bars WHERE trade_date=?", [DAY])
    db.execute("""
        INSERT INTO market.corporate_action VALUES
          ('601997.SH','2025-05-29','split',NULL,NULL,NULL,NULL,NULL,2,'s',NULL)
    """)
    row, = report(db)["results"]
    assert row["scale_break_dates"] == [DAY - timedelta(days=1)]
    assert row["daily_gap_dates"] == [DAY] and row["sessions"][-1]["mismatches"] is None
    assert row["status"] == "reconcile" and not row["matched_dates"]


@pytest.mark.parametrize("fault", [
    "order", "lunch", "duplicate", "truncated", "code", "adjusted", "impossible",
    (4, "7"), (3, "NaN"), (4, "11.005"), (7, "0"), (7, "100.5"),
    (8, "700.01"), (8, "1000.005"), (8, "2000"), (8, "9e15"),
])
def test_invalid_minute_is_never_treated_as_a_missing_receipt(db, fault):
    add(db, fault=fault)
    row, = report(db)["results"]
    assert row["reconcile_dates"] == [DAY] and DAY not in row["missing_archive"]
    assert row["sessions"][-1]["receipt"]["status"] == "reconcile"


@pytest.mark.parametrize("corrupt", [
    "DELETE FROM raw.vendor_snapshot", "DELETE FROM raw.import_batch",
    "UPDATE raw.import_batch SET status='running'", "UPDATE raw.import_batch SET status='failed'",
    "UPDATE raw.import_batch SET rejected_count=1", "UPDATE raw.vendor_snapshot SET row_hash='bad'",
    "UPDATE raw.vendor_snapshot SET id=-10",
    "UPDATE raw.vendor_snapshot SET snapshot_date=snapshot_date+1",
    "UPDATE raw.import_batch SET started_at=started_at-INTERVAL 1 HOUR",
    "UPDATE raw.import_batch SET finished_at=now()+INTERVAL 2 DAY",
    "UPDATE raw.import_batch SET request_params=json_merge_patch(request_params, "
    """'{"pit_verified":true}')""",
])
def test_incomplete_or_unverifiable_receipt_does_not_trigger_recollection(db, corrupt):
    add(db)
    db.execute(corrupt)
    row, = report(db)["results"]
    assert row["reconcile_dates"] == [DAY] and row["missing_archive"] == DAYS[:-1]
    assert not row["matched_dates"]


@pytest.mark.parametrize("field", ["symbol", "frequency", "end_date"])
@pytest.mark.parametrize("orphan", ["request", "snapshot"])
def test_partial_identity_does_not_imply_absence_or_restore_success(db, field, orphan):
    add(db)
    if orphan == "request":
        db.execute("DELETE FROM raw.vendor_snapshot")
        db.execute("""
            UPDATE raw.import_batch SET status='failed',
                   request_params=json_merge_patch(request_params, ?)
        """, [json.dumps({field: None})])
    else:
        db.execute("DELETE FROM raw.import_batch")
        db.execute("UPDATE raw.vendor_snapshot SET raw_payload=json_merge_patch(raw_payload, ?)",
                   [json.dumps({"request": {field: None}})])
    row, = report(db)["results"]
    assert row["reconcile_dates"] == [DAY] and DAY not in row["missing_archive"]
    add(db, batch=2)
    again, = report(db)["results"]
    assert again["sessions"][-1]["receipt"]["reason"] == "multiple_receipts"
    assert not again["matched_dates"]


def test_orphan_snapshot_without_header_is_identified_by_the_minute_rows(db):
    add(db)
    db.execute("DELETE FROM raw.import_batch")
    db.execute("""UPDATE raw.vendor_snapshot
               SET raw_payload=json_merge_patch(raw_payload, '{"request":null}')""")
    row, = report(db)["results"]
    assert row["reconcile_dates"] == [DAY] and not row["matched_dates"]
    db.execute("""UPDATE raw.vendor_snapshot
               SET raw_payload=json_merge_patch(raw_payload, '{"fields":null}')""")
    assert report(db)["results"][0]["reconcile_dates"] == [DAY]


def test_wrong_extra_snapshot_and_negative_batch_are_not_valid_receipts(db):
    add(db, batch=-1)
    assert report(db)["results"][0]["reconcile_dates"] == [DAY]
    db.execute("UPDATE raw.import_batch SET id=1")
    db.execute("UPDATE raw.vendor_snapshot SET batch_id=1")
    db.execute("""
        INSERT INTO raw.vendor_snapshot SELECT * REPLACE (98 AS id, 'other' AS dataset)
        FROM raw.vendor_snapshot
    """)
    assert report(db)["results"][0]["reconcile_dates"] == [DAY]


def test_wrong_date_and_symbol_reconcile_only_the_actual_pairs(db):
    add(db)
    prior = DAYS[-2]
    request = archive.Request("600000.SH", prior, prior, "5")
    db.execute("UPDATE raw.vendor_snapshot SET snapshot_date=?, raw_payload=json_merge_patch("
               "raw_payload, ?)", [prior, json.dumps({"request": request.parameters()})])
    rows = archive.inspect(db, [SYMBOL, "600000.SH"], {d: interval_ends(d) for d in DAYS})
    for key in ((SYMBOL, DAY), ("600000.SH", prior)):
        assert rows[key][0]["status"] == "reconcile"
    for key in ((SYMBOL, prior), ("600000.SH", DAY)):
        assert rows[key][0]["status"] == "missing_archive"


def test_noncanonical_observation_is_never_echoed(db):
    add(db)
    db.execute("UPDATE raw.import_batch SET request_params=json_merge_patch(request_params, ?)",
               [json.dumps({"observed_at_utc": "2025-05-30T08:00:00.000000007+00:00"})])
    row, = report(db)["results"]
    assert row["reconcile_dates"] == [DAY] and "observed" not in row["sessions"][-1]["receipt"]


@pytest.mark.parametrize("change", [
    "is_half_day=true", "previous_trade_date=trade_date-2", "next_trade_date=trade_date+2",
    "trade_date=DATE '2025-05-24'",
])
def test_invalid_full_day_links_and_weekends_are_rejected(db, change):
    db.execute(f"UPDATE market.trading_calendar SET {change} WHERE trade_date='2025-05-22'")
    with pytest.raises(market.InputIssue, match="full_day_calendar"):
        report(db)


@pytest.mark.parametrize(("day", "change"), [
    (DAYS[0], "previous_trade_date=trade_date-1"), (DAY, "next_trade_date=trade_date"),
])
def test_bad_outer_calendar_link_does_not_look_like_a_complete_day(db, day, change):
    db.execute(f"UPDATE market.trading_calendar SET {change} WHERE trade_date=?", [day])
    with pytest.raises(market.InputIssue, match="full_day_calendar"):
        report(db)


def test_mixed_daily_sources_are_explicit_even_if_individual_dates_match(db):
    for i, day in enumerate(DAYS, 1):
        add(db, day, batch=i)
    db.execute("UPDATE bars SET source_name='second' WHERE trade_date=?", [DAY])
    row, = report(db)["results"]
    assert row["mixed_daily_sources"] and row["status"] == "reconcile"
    assert row["matched_dates"] == DAYS


def test_multiple_revisions_and_missing_calendar_are_not_silently_resolved(db):
    add(db)
    add(db, batch=2)
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date=?", [DAYS[0]])
    result = report(db)
    stock, = result["results"]
    assert result["calendar_shortfall"] == 1 and len(stock["sessions"]) == 9
    assert stock["sessions"][-1]["receipt"]["reason"] == "multiple_receipts"
    assert stock["missing_archive"] == DAYS[1:-1]


def _memory_cli(db, monkeypatch):
    calls = []

    def connect(path, **kwargs):
        calls.append((path, kwargs))
        return nullcontext(db)

    monkeypatch.setattr(coverage, "WarmLayerStore", object)
    monkeypatch.setattr(coverage, "checked_release", lambda *args: "pinned")
    monkeypatch.setattr(coverage, "daily_bar_layers", lambda *args: LAYERS)
    monkeypatch.setattr(coverage, "duckdb", SimpleNamespace(connect=connect, Error=duckdb.Error))
    return calls


def test_cli_only_reads_evidence_and_does_not_misreport_lock_contention(db, monkeypatch, capsys):
    calls = _memory_cli(db, monkeypatch)
    args = ["--as-of", str(DAY), "--symbol", SYMBOL]
    assert coverage.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "incomplete" and result["frequency"] == "5"
    assert len(calls) == 2 and calls[0][1]["read_only"] and calls[1][0] == ":memory:"

    def busy(*args, **kwargs):
        raise duckdb.IOException("private path")

    monkeypatch.setattr(coverage.duckdb, "connect", busy)
    assert coverage.main(args) == 1
    output = capsys.readouterr().out
    assert "private path" not in output and "missing_archive" not in output
    assert json.loads(output)["status"] == "blocked"


@pytest.mark.parametrize("db", [TWENTY], indirect=True)
def test_twenty_day_cli_checks_all_receipts_but_never_calculates_a_factor(db, monkeypatch, capsys):
    calls = _memory_cli(db, monkeypatch)
    args = ["--as-of", str(DAY), "--symbol", SYMBOL, "--release-tag", "pinned"]

    def invoke(*extra):
        assert coverage.main([*args, *extra]) == 0
        return json.loads(capsys.readouterr().out)

    for batch, d in enumerate(DAYS, 11):
        add(db, d, batch=batch)
    old = invoke()
    assert old == invoke("--sessions", "10")
    assert old["required_sessions"] == 10 and old["status"] == "matched"
    longer = invoke("--sessions", "20")
    assert longer["required_sessions"] == 20 and longer["calendar_shortfall"] == 0
    assert longer["status"] == "incomplete"
    incomplete, = longer["results"]
    assert incomplete["matched_dates"] == list(map(str, DAYS))
    assert incomplete["missing_archive"] == list(map(str, TWENTY[:10]))
    for batch, d in enumerate(TWENTY[:10], 1):
        add(db, d, batch=batch)
    full = invoke("--sessions", "20")
    assert full["status"] == "matched" and full["evidence_only"] and full["research_only"]
    assert not full["minute_data_published"] and not full["execution_eligible"]
    assert not full["pit_verified"] and full["intervals_per_day"] == 48
    assert full["collection_entry"] == "scripts.ingest.collect_baostock_execution_evidence"
    assert full["frequency"] == "5" and full["release"] == "pinned"
    stock, = full["results"]
    assert stock["matched_dates"] == list(map(str, TWENTY)) and len(stock["sessions"]) == 20
    assert not stock["missing_archive"] and not stock["reconcile_dates"]
    assert stock["inputs_sha256"] != incomplete["inputs_sha256"]
    assert invoke() == old  # Earlier receipts are outside the unchanged ten-session request.
    assert len(calls) == 10 and all(opts["read_only"] for _, opts in calls[::2])
    for key in ("pearson", "slope_per_session", "high_impact", "raw_payload", "request_params"):
        assert key not in json.dumps(full)


@pytest.mark.parametrize("db", [TWENTY], indirect=True)
def test_noise_coverage_only_reconciles_the_last_fifteen_days(db, monkeypatch, capsys):
    calls = _memory_cli(db, monkeypatch)
    for batch, d in enumerate(DAYS, 11):
        add(db, d, batch=batch)
    args = ["--as-of", str(DAY), "--symbol", SYMBOL, "--sessions", "15"]
    assert coverage.main(args) == 0
    short = json.loads(capsys.readouterr().out)
    assert short["status"] == "incomplete" and short["required_sessions"] == 15
    assert short["results"][0]["missing_archive"] == list(map(str, TWENTY[5:10]))
    for batch, d in enumerate(TWENTY[5:10], 6):
        add(db, d, batch=batch)
    assert coverage.main(args) == 0
    text = capsys.readouterr().out
    full = json.loads(text)
    assert full["status"] == "matched" and full["evidence_only"]
    assert not full["minute_data_published"] and not full["execution_eligible"]
    assert full["results"][0]["matched_dates"] == list(map(str, TWENTY[-15:]))
    assert len(calls) == 4 and all(opts["read_only"] for _, opts in calls[::2])
    for key in ("lower_cny", "position", "mean_absolute_move", "raw_payload", "request_params"):
        assert key not in text


def test_twenty_day_short_calendar_never_counts_unknown_days_as_missing_archives(db, monkeypatch):
    _memory_cli(db, monkeypatch)
    for batch, day in enumerate(DAYS, 1):
        add(db, day, batch=batch)
    short, = coverage.read(DAY, [SYMBOL])["results"]
    report20 = coverage.read(DAY, [SYMBOL], sessions=20)
    longer, = report20["results"]
    assert report20["calendar_shortfall"] == 10 and report20["status"] == "incomplete"
    assert longer["matched_dates"] == DAYS and not longer["missing_archive"]
    assert short["inputs_sha256"] != longer["inputs_sha256"]


def test_inventory_accepts_twenty_days_and_rejects_twenty_one_before_query(db):
    calendar = {d: interval_ends(d) for d in TWENTY}
    assert len(archive.inspect(db, [SYMBOL], calendar)) == 20
    extra = DAY + timedelta(days=3)
    calendar[extra] = interval_ends(extra)
    with pytest.raises(archive.Invalid, match="invalid_minute_scope"):
        archive.inspect(None, [SYMBOL], calendar)


@pytest.mark.parametrize("count", [0, 9, 11, 14, 16, 19, 21, True, 20.0])
def test_window_size_is_not_a_tunable_parameter(count):
    with pytest.raises(market.InputIssue, match="expected_ten_fifteen_or_twenty_sessions"):
        coverage.read(DAY, [SYMBOL], sessions=count)
    with pytest.raises(SystemExit) as error:
        coverage.main(["--as-of", str(DAY), "--symbol", SYMBOL, "--sessions", str(count)])
    assert error.value.code == 2


def test_twenty_day_locked_database_reports_scope_and_preserves_the_collection_pointer(
    db, monkeypatch, capsys,
):
    _memory_cli(db, monkeypatch)

    def busy(*args, **kwargs):
        raise duckdb.IOException("private path")

    monkeypatch.setattr(coverage.duckdb, "connect", busy)
    assert coverage.main(["--as-of", str(DAY), "--symbol", SYMBOL, "--sessions", "20"]) == 1
    text = capsys.readouterr().out
    payload = json.loads(text)
    assert payload["status"] == "blocked" and payload["required_sessions"] == 20
    assert payload["collection_entry"] == coverage.SCOPE["collection_entry"]
    assert not payload["results"] and "private path" not in text and "missing_archive" not in text
