"""In-memory release layers and independent analytic checks for the index diagnostic."""

import json
from contextlib import nullcontext
from datetime import date, timedelta
from decimal import Decimal, Inexact, localcontext
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from scripts.research import index_range_strength as rs

DAY = date(2025, 12, 31)
DAYS = sorted(d for i in range(900) if (d := DAY - timedelta(days=i)).weekday() < 5)[-618:]
INDEX = "000300.SH"
LAYERS = [Path(tag) / "market" / "daily_bar" for tag in ("new", "base")]


@pytest.fixture
def db():
    with duckdb.connect(":memory:", config=rs.LIMITS) as db:
        db.execute("CREATE SCHEMA market")
        db.execute("""
            CREATE TABLE market.security AS SELECT '000300.SH' AS symbol, 'index' AS security_type,
              'SH' AS exchange, 'CNY' AS currency,
              NULL::DATE AS list_date, NULL::DATE AS delist_date;
            CREATE TABLE market.security_status_event(
                symbol VARCHAR, trade_date DATE, status VARCHAR, source_name VARCHAR,
                effective_from DATE, effective_to DATE
            );
        """)
        db.execute("""
            CREATE TABLE market.trading_calendar AS
            SELECT d AS trade_date, venue AS exchange, true AS is_open
            FROM unnest(?) AS t(d) CROSS JOIN unnest(['SH','SZ']) AS v(venue)
        """, [DAYS])
        db.execute("""
            CREATE TABLE bars AS
            WITH x AS (
                SELECT i, day, (1000+i)::DECIMAL(18,4) AS p
                FROM unnest(?) WITH ORDINALITY AS u(day, i)
            )
            SELECT 'base' AS layer, '000300.SH' AS symbol, day AS trade_date,
                   'index' AS security_type, 'none' AS adjust_type,
                   p AS open, (2*p+5+if(i IN (1,618),57,0))::DECIMAL(18,4) AS high,
                   p AS low, (p+1)::DECIMAL(18,4) AS close, 'trusted' AS quality_status,
                   false AS is_suspect, false AS is_suspended, 'feed' AS source_name,
                   i AS selected_raw_id
            FROM x
        """, [DAYS])
        # Only replace the table function. The production selection, predicates,
        # and release precedence run unchanged without writing any test Parquet.
        db.execute("""
            CREATE MACRO read_parquet(path, hive_partitioning:=true, union_by_name:=true)
            AS TABLE SELECT * EXCLUDE(layer) FROM bars WHERE layer=split_part(path,'/',1)
        """)
        yield db


def _observe_many(db, names):
    refs = rs._reference(db, names, DAY)
    prices = rs._prices(db, LAYERS, refs)
    return rs._results(refs, prices, rs._scope(False, "new"))


def _observe(db):
    return _observe_many(db, [INDEX])[0]


def test_exact_ols_and_sample_standardization_exclude_current_slope(db):
    # x=1..18 has sum of squared deviations 484.5. A +57 endpoint residual
    # changes slope by exactly +/-1. Historical slopes are 1 then 599 twos.
    with localcontext(prec=6) as ctx:
        ctx.traps[Inexact] = True
        result = _observe(db)
        assert ctx.traps[Inexact]
    assert result["status"] == "ok" and result["z_blocker"] is None
    assert result["gaps"] == {} and result["consecutive_prior_slopes"] == 600
    assert Decimal(result["slope"]) == 3
    expected = Decimal(601) / Decimal(600).sqrt()
    r2 = Decimal(27) / 43
    assert abs(Decimal(result["r_squared"]) - r2) < Decimal("1e-23")
    assert abs(Decimal(result["z"]) - expected) < Decimal("1e-22")
    assert abs(Decimal(result["z_times_r_squared"]) - expected*r2) < Decimal("1e-22")


def test_short_available_tail_never_gets_padded_or_standardized(db):
    db.execute("DELETE FROM bars WHERE selected_raw_id <= 378")
    result = _observe(db)
    assert result["status"] == "partial"
    assert result["consecutive_prices"] == 240 and result["consecutive_prior_slopes"] == 222
    assert result["gaps"] == {"missing_bar": DAYS[:378]}
    assert result["additional_sessions_for_price_coverage"] == 378
    assert result["prior_slope_shortfall"] == 378
    assert result["current_window_start"] == DAYS[-18]
    assert result["prior_sample_through"] == DAYS[-2]
    assert result["slope"] == "3" and result["r_squared"]
    assert result["z"] is result["z_times_r_squared"] is None
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date<?", [DAYS[-18]])
    short = _observe(db)
    assert short["calendar_sessions_missing"] == 600 and short["consecutive_prior_slopes"] == 0
    assert short["slope"] == "3" and short["gaps"] == {}


@pytest.mark.parametrize("removed,tail,prior,status", [
    (1, 617, 599, "partial"), (500, 118, 100, "partial"),
    (600, 18, 0, "partial"), (601, 17, 0, "blocked"), (618, 0, 600, "blocked"),
])
def test_gaps_break_only_windows_that_depend_on_the_missing_day(db, removed, tail, prior, status):
    db.execute("DELETE FROM bars WHERE selected_raw_id=?", [removed])
    result = _observe(db)
    assert result["gaps"] == {"missing_bar": [DAYS[removed-1]]}
    assert result["status"] == status and result["consecutive_prices"] == tail
    assert result["consecutive_prior_slopes"] == prior
    assert result["z"] is result["z_times_r_squared"] is None


@pytest.mark.parametrize("change,problem", [
    ("quality_status='manual_fixed'", "untrusted_index_bar"),
    ("is_suspect=true", "untrusted_index_bar"),
    ("is_suspended=true", "suspended"),
    ("is_suspended=NULL", "unknown_trade_status"),
    ("security_type='etf'", "untrusted_index_bar"),
    ("security_type='stock'", "untrusted_index_bar"),
    ("source_name=' '", "untraceable_bar"),
    ("selected_raw_id=NULL", "untraceable_bar"),
    ("high=close-1", "inconsistent_ohlc"),
    ("open=high+1", "inconsistent_ohlc"),
    ("low=0", "invalid_price"),
    ("close=NULL", "invalid_price"),
    ("adjust_type='qfq'", "missing_bar"),
])
def test_invalid_observations_are_never_filtered_out_to_stitch_a_longer_window(db, change, problem):
    db.execute(f"UPDATE bars SET {change} WHERE trade_date=?", [DAY])
    row = _observe(db)
    assert row["gaps"] == {problem: [DAY]}
    assert row["status"] == "blocked" and row["slope"] is row["r_squared"] is row["z"] is None


def test_mistyped_source_name_never_escapes_structured_rejection(db):
    db.execute("ALTER TABLE bars ALTER COLUMN source_name SET DATA TYPE BIGINT USING 42")
    row = _observe(db)
    assert row["status"] == "blocked" and len(row["gaps"]["untraceable_bar"]) == 618


def test_degenerate_regression_and_prior_variance_are_separate(db):
    db.execute("UPDATE bars SET high=high-57 WHERE selected_raw_id=1")
    flat = _observe(db)
    assert flat["z_blocker"] == "constant_prior_slopes" and flat["slope"] == "3"
    assert flat["z"] is flat["z_times_r_squared"] is None
    db.execute("UPDATE bars SET high=5000 WHERE selected_raw_id<=18")
    past = _observe(db)
    assert past["gaps"] == {"constant_high": [DAYS[17]]}
    assert past["consecutive_prior_slopes"] == 599 and past["slope"] == "3"
    db.execute("UPDATE bars SET low=1 WHERE selected_raw_id>600")
    current = _observe(db)
    assert current["gaps"]["constant_low"] == [DAY]
    assert current["slope"] is current["r_squared"] is None


def test_negative_slope_and_large_decimal_intercept_are_not_lost_to_rounding(db):
    db.execute("""
        UPDATE bars SET low=90000000000000.0000+selected_raw_id*0.0001,
          high=90000000000001.0000-selected_raw_id*0.0001,
          open=90000000000000.1000, close=90000000000000.2000
    """)
    row = _observe(db)
    assert row["slope"] == "-1" and row["r_squared"] == "1"
    assert row["z_blocker"] == "constant_prior_slopes"


def test_same_layer_duplicate_or_bad_delta_never_falls_back_to_parent(db):
    original = _observe(db)
    db.execute("""
        INSERT INTO bars SELECT * REPLACE ('new' AS layer, high-57 AS high)
        FROM bars WHERE selected_raw_id=618
    """)
    corrected = _observe(db)
    assert corrected["slope"] == "2" and corrected["accepted_layers"] == {"base": 617, "new": 1}
    assert corrected["inputs_sha256"] != original["inputs_sha256"]
    db.execute("UPDATE bars SET quality_status='suspect' WHERE layer='new'")
    assert _observe(db)["gaps"] == {"untrusted_index_bar": [DAY]}
    db.execute("INSERT INTO bars SELECT * FROM bars WHERE layer='new'")
    dup = _observe(db)
    assert dup["gaps"] == {"duplicate_bar": [DAY]} and dup["slope"] is None


def test_duplicate_raw_receipt_blocks_both_visible_days(db):
    db.execute("UPDATE bars SET selected_raw_id=618 WHERE selected_raw_id=1")
    assert _observe(db)["gaps"] == {"untraceable_bar": [DAYS[0], DAY]}


def test_cross_index_pointer_reuse_changes_both_digests_and_blocks_both_price_windows(db):
    other = "000001.SH"
    db.execute("""
        INSERT INTO market.security SELECT * REPLACE ('000001.SH' AS symbol) FROM market.security;
        INSERT INTO bars SELECT * REPLACE ('000001.SH' AS symbol, high+1 AS high) FROM bars
    """)
    alone = [_observe_many(db, [name])[0] for name in (INDEX, other)]
    both = _observe_many(db, [INDEX, other])
    for single, repeated in zip(alone, both, strict=True):
        assert single["status"] == "ok" and single["reused_raw_ids_sha256"] is None
        assert repeated["status"] == "blocked" and repeated["slope"] is None
        assert repeated["gaps"]["untraceable_bar"] == DAYS
        assert repeated["reused_raw_id_count"] == 618 and repeated["reused_raw_ids_sha256"]
        assert repeated["inputs_sha256"] != single["inputs_sha256"]
    # The shadowed parent's duplicate IDs must not invalidate the corrected layer.
    db.execute("""
        INSERT INTO bars SELECT * REPLACE ('new' AS layer, selected_raw_id+1000 AS selected_raw_id)
        FROM bars WHERE symbol='000001.SH'
    """)
    repaired = _observe_many(db, [INDEX, other])
    assert repaired[0] == alone[0] and repaired[1]["status"] == "ok"
    assert repaired[1]["reused_raw_ids_sha256"] is None


def test_off_calendar_observation_is_a_barrier_not_part_of_an_18_day_fit(db):
    weekend = next(d + timedelta(days=1) for d in DAYS[-12:] if d.weekday() == 4)
    db.execute("""
        INSERT INTO bars SELECT * REPLACE (? AS trade_date, 919 AS selected_raw_id) FROM bars
        WHERE selected_raw_id=618
    """, [weekend])
    row = _observe(db)
    assert row["gaps"] == {"off_calendar_bar": [weekend]}
    assert row["current_window_price_shortfall"] > 0 and row["slope"] is None


def test_missing_other_venue_calendar_does_not_destroy_sse_only_observations(db):
    db.execute("""
        DELETE FROM market.trading_calendar WHERE exchange='SZ';
        UPDATE market.security SET symbol='000001.SH';
        UPDATE bars SET symbol='000001.SH'
    """)
    sh, sz = _observe_many(db, ["000001.SH", "399001.SZ"])
    assert sh["status"] == "ok" and sz["reason"] == "not_an_open_session"


def test_reject_float_nonfinite_or_subtick_input():
    for value in (1.0, True, Decimal("NaN"), Decimal("Infinity"), Decimal("0.00001")):
        with pytest.raises(rs.InputIssue, match="invalid_price"):
            rs._ticks(value)
    with pytest.raises(rs.InputIssue, match="incomplete_window"):
        rs._fit([(1, 2)]*17)


def test_calendar_discontinuities_duplicate_and_non_session_evidence(db):
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date=? AND exchange='SZ'",
               [DAYS[0]])
    assert _observe(db)["gaps"] == {"calendar_conflict": [DAYS[0]]}
    db.execute("""
        INSERT INTO market.trading_calendar SELECT * FROM market.trading_calendar
        WHERE trade_date=? AND exchange='SH'
    """, [DAY])
    assert _observe(db)["gaps"]["calendar_conflict"][-1] == DAY
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date=?", [DAY])
    with pytest.raises(rs.InputIssue, match="not_an_open_session"):
        _observe(db)


def test_suspended_on_status_event_even_when_price_was_present(db):
    db.execute("""
        INSERT INTO market.security_status_event VALUES (?, ?, 'suspended', 'status', ?, ?)
    """, [INDEX, DAYS[-3], DAYS[-3], DAYS[-2]])
    assert _observe(db)["gaps"] == {"suspended": DAYS[-3:-1]}


def test_future_rows_adjusted_prices_and_other_securities_do_not_affect_evidence(db):
    before = _observe(db)
    db.execute("""
        INSERT INTO bars SELECT * REPLACE (trade_date+1 AS trade_date) FROM bars
        WHERE selected_raw_id=618;
        INSERT INTO bars SELECT * REPLACE ('hfq' AS adjust_type) FROM bars;
        INSERT INTO bars SELECT * REPLACE ('510300.SH' AS symbol, 'etf' AS security_type) FROM bars
    """)
    assert _observe(db) == before
    db.execute("UPDATE market.security SET security_type='etf'")
    assert _observe(db)["reason"] == "unconfirmed_index_identity"


@pytest.mark.parametrize("names", [
    [], ["000300"], [INDEX, INDEX], ["600519.SH"], ["000300.SZ"], ["510300.SH"],
    ["H00300"], ["H00300.SH"], ["000300.CSI"],
])
def test_only_reviewed_price_index_symbols_are_accepted(names):
    with pytest.raises(rs.InputIssue, match="distinct_broad_price_indices"):
        rs.read(DAY, names)


def test_no_external_access_before_settlement_or_invalid_release_tag():
    with pytest.raises(rs.InputIssue, match="session_not_settled"):
        rs.read(date.max, [INDEX])
    with pytest.raises(rs.InputIssue, match="empty_release_tag"):
        rs.read(DAY, [INDEX], " ")


def test_cli_reads_one_verified_release_and_never_attaches_control_prices(db, monkeypatch, capsys):
    calls = []

    def connect(path, **kwargs):
        calls.append((path, kwargs))
        return nullcontext(db)

    def checked(store, release, schema, table):
        assert release == "new" and (schema, table) == ("market", "daily_bar")
        return release

    def layers(schema, table, release):
        assert (schema, table, release) == ("market", "daily_bar", "new")
        return LAYERS

    monkeypatch.setattr(rs, "duckdb", SimpleNamespace(connect=connect, Error=duckdb.Error))
    monkeypatch.setattr(rs, "checked_release", checked)
    monkeypatch.setattr(rs, "WarmLayerStore", lambda: SimpleNamespace(table_globs=layers))
    monkeypatch.setattr(rs, "daily_bar_layers",
                        lambda store, tag: store.table_globs("market", "daily_bar", tag))
    args = ["--as-of", str(DAY), "--release-tag", "new"]
    assert rs.main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert calls[0][1]["read_only"] and calls[1][0] == ":memory:" and len(calls) == 2
    assert payload["research_only"] and payload["diagnostic_only"] and not payload["pit_verified"]
    assert payload["origin"] == "warm_release" and payload["release"] == "new"
    assert payload["layers"] == ["new", "base"] and payload["results"][0]["symbol"] == INDEX
    assert payload["required_sessions"] == 618 and payload["prior_excludes_current"]
    assert payload["sample_ddof"] == 1
    assert rs.main([*args, "--symbol", INDEX, "--symbol", "399001.SZ"]) == 0
    both = json.loads(capsys.readouterr().out)
    assert both["status"] == "partial" and len(both["results"]) == 2
    assert both["results"][1]["reason"] == "unconfirmed_index_identity"


def test_main_and_release_flags_are_mutually_exclusive_before_any_read():
    with pytest.raises(rs.InputIssue, match="choose_one_price_origin"):
        rs.read(DAY, [INDEX], "new", main_market=True)
    with pytest.raises(SystemExit) as error:
        rs.main(["--as-of", str(DAY), "--main-market", "--release-tag", "new"])
    assert error.value.code == 2


def test_main_market_one_read_only_transaction_without_warm_fallback(db, monkeypatch, capsys):
    db.execute("CREATE TABLE market.daily_bar AS SELECT * EXCLUDE(layer) FROM bars")
    baseline = _observe(db)
    queries = []

    def execute(sql, *params):
        queries.append(" ".join(sql.split()))
        return db.execute(sql, *params)

    def connect(path, **kwargs):
        assert path == str(rs.settings.metadata_db_path) and kwargs["read_only"]
        queries.append("CONNECT")
        return nullcontext(SimpleNamespace(execute=execute))

    monkeypatch.setattr(rs, "duckdb", SimpleNamespace(connect=connect, Error=duckdb.Error))
    monkeypatch.setattr(rs, "WarmLayerStore", lambda: pytest.fail("unexpected warm access"))
    assert rs.main(["--as-of", str(DAY), "--main-market"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert queries[:2] == ["CONNECT", "BEGIN TRANSACTION"] and queries[-1] == "COMMIT"
    assert queries.count("CONNECT") == 1 and sum("market.daily_bar" in q for q in queries) == 1
    assert not any("read_parquet" in q for q in queries)
    assert payload["origin"] == "main_market" and payload["release"] is None
    assert payload["layers"] == [] and not payload["pit_verified"]
    assert payload["research_only"] and payload["diagnostic_only"]
    assert not payload["execution_eligible"]
    row, = payload["results"]
    assert row["status"] == "ok" and row["z"] == baseline["z"]
    assert row["inputs_sha256"] != baseline["inputs_sha256"]
    assert not row["accepted_layers"]
    db.execute("INSERT INTO market.daily_bar SELECT * FROM market.daily_bar WHERE trade_date=?",
               [DAY])
    assert rs.read(DAY, [INDEX], main_market=True)["results"][0]["gaps"] == {"duplicate_bar": [DAY]}
    db.execute("DELETE FROM market.daily_bar WHERE trade_date=?", [DAY])
    missing, = rs.read(DAY, [INDEX], main_market=True)["results"]
    assert missing["slope"] is None and missing["gaps"] == {"missing_bar": [DAY]}


def test_warm_mode_never_splices_the_more_complete_main_table(db, monkeypatch):
    db.execute("""
        CREATE TABLE market.daily_bar AS SELECT * EXCLUDE(layer) FROM bars;
        DELETE FROM bars WHERE selected_raw_id<=378
    """)
    monkeypatch.setattr(rs, "duckdb", SimpleNamespace(
        connect=lambda *a, **k: nullcontext(db), Error=duckdb.Error,
    ))
    monkeypatch.setattr(rs, "checked_release", lambda *args: "new")
    monkeypatch.setattr(rs, "WarmLayerStore",
                        lambda: SimpleNamespace(table_globs=lambda *args: LAYERS))
    monkeypatch.setattr(rs, "daily_bar_layers", lambda store, tag: LAYERS)
    warm, = rs.read(DAY, [INDEX])["results"]
    main, = rs.read(DAY, [INDEX], main_market=True)["results"]
    assert warm["consecutive_prices"] == 240 and warm["z"] is None
    assert main["consecutive_prices"] == 618 and main["z"] is not None
    assert warm["slope"] == main["slope"] == "3"
