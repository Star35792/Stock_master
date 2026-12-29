"""Pure return arithmetic and an in-memory winning-layer fixture. No market connection."""

import json
from contextlib import nullcontext
from datetime import date, timedelta
from decimal import Decimal as D, localcontext
from fractions import Fraction as F
from pathlib import Path
from types import SimpleNamespace

import duckdb
import pytest

from scripts.research import stock_candle_snapshot as candles, stock_session_returns as sessions
from scripts.research.stock_candles import Candle
from scripts.research.stock_path_indicators import Distribution, Observation

END = date(2026, 12, 25)
DAYS = sorted(d for i in range(85) if (d := END-timedelta(days=i)).weekday() < 5)
A, B = "000001.SZ", "600000.SH"
LAYERS = [Path(tag) / "market" / "daily_bar" for tag in ("delta", "base")]


def candle(i, opening="100", close="100", actions=(), blocked=None):
    return Candle(
        Observation(DAYS[i], D(close), D(100), D(10000), distributions=actions, blocked=blocked),
        D(opening), max(D(opening), D(close)), min(D(opening), D(close)),
    )


def test_exact_adjustment_at_open_and_multiplicative_close_identity():
    cash = Distribution("cash_dividend", cash=D(10), source="source")
    rights = Distribution("rights_issue", rights=D(".1"), price=D(10), source="source")
    rows = [candle(0), candle(1, "90", "99", (cash,)), candle(2, "100", "95", (rights,))]
    with localcontext() as ctx:
        ctx.prec = 3
        moves, gaps = sessions.decompose(rows)
    assert not gaps
    assert moves[0] == (DAYS[0], None, 0)
    assert moves[1] == (DAYS[1], 0, F(1, 10))
    assert moves[2] == (DAYS[2], F(1, 10), F(-1, 20))
    assert moves[2].close_return == F(9, 200)  # 1.10 * .95 - 1, not .10 - .05


def test_ex_date_only_breaks_the_bridge_and_no_jump_across_a_suspension():
    rows = [candle(i) for i in range(6)]
    rows[1] = candle(1, "60", "66", (Distribution("split", split=D(2), source="s"),))
    rows[3] = candle(3, blocked="suspended")
    moves, gaps = sessions.decompose(rows)
    assert gaps == {"ambiguous_distribution": [DAYS[1]], "suspended": [DAYS[3]]}
    assert moves[1].overnight is None and moves[1].daytime == F(1, 10)
    assert moves[2].overnight == F(100, 66)-1
    assert moves[3].daytime is None and moves[3].overnight is None
    assert moves[4].overnight is None and moves[4].daytime == 0
    assert moves[5].overnight == 0


@pytest.mark.parametrize("rows", [
    [], [candle(0), candle(0)], [candle(1), candle(0)], [candle(0)] * 62,
    [Candle(Observation(date(2026, 12, 26)))],
])
def test_non_calendar_inputs_rejected(rows):
    with pytest.raises(ValueError, match="invalid_calendar"):
        sessions.decompose(rows)


def two_series():
    x = [sessions.Move(d, F(i % 5, 100), F(i % 7, 100)) for i, d in enumerate(DAYS)]
    y = [sessions.Move(d, F((i-1) % 7, 50), F(-(i % 5), 50)) for i, d in enumerate(DAYS)]
    return {A: x, B: y}


def test_distinct_directed_pairs_one_lag_and_same_day_have_exact_ties():
    series = two_series()
    pair = sessions._pair(A, B, series)
    assert pair["overnight_to_daytime"] == dict(
        available_pairs=60, missing_target_dates=[], blocker=None, pearson="-1", spearman="-1",
    )
    assert pair["prior_daytime_to_overnight"] == dict(
        available_pairs=60, missing_target_dates=[], blocker=None, pearson="1", spearman="1",
    )
    reverse = sessions._pair(B, A, series)
    assert reverse["overnight_to_daytime"]["pearson"] != "-1"
    assert reverse["prior_daytime_to_overnight"]["spearman"] != "1"
    series[A][-1] = sessions.Move(END, None, F(-20))
    changed = sessions._pair(A, B, series)
    assert changed["prior_daytime_to_overnight"] == pair["prior_daytime_to_overnight"]
    assert changed["overnight_to_daytime"]["missing_target_dates"] == [END]


def test_target_dates_incomplete_and_constant_correlations_not_zero():
    series = two_series()
    series[A][-2] = sessions.Move(DAYS[-2], F(0), None)
    pair = sessions._pair(A, B, series)
    assert pair["prior_daytime_to_overnight"] == dict(
        available_pairs=59, missing_target_dates=[END], blocker="incomplete_pairs",
        pearson=None, spearman=None,
    )
    assert pair["overnight_to_daytime"]["available_pairs"] == 60
    for x, y in (([0]*60, range(60)), (range(60), [1]*60)):
        result = sessions._relation(DAYS[1:], x, y)
        assert result["blocker"] == "constant_series"
        assert result["pearson"] is result["spearman"] is None


def test_rank_and_precision_are_independent_of_the_process_context():
    x = [F(1), F(1), F(10**30+1, 10**30), F(-1)]
    assert sessions._ranks(x) == [5, 5, 8, 2]
    with localcontext() as ctx:
        ctx.prec = 4
        assert sessions._pearson([0, 1, 2], [0, 2, 1]) == "0.5"
        assert sessions._compound([F(1, 100)] * 60) == "0.816696698564090264988957"
    assert sessions._compound([F(1, 100)] * 59) is None


@pytest.fixture
def db():
    with duckdb.connect(":memory:", config=candles.LIMITS) as conn:
        conn.execute("""
            CREATE SCHEMA market;
            CREATE TABLE market.security AS SELECT symbol, 'stock' security_type,
                right(symbol, 2) exchange, DATE '2000-01-01' list_date, NULL::DATE delist_date
                FROM (VALUES ('600000.SH'), ('000001.SZ')) s(symbol);
            CREATE TABLE market.trading_calendar AS
                WITH d AS (SELECT d::DATE trade_date FROM
                    generate_series('2026-09-20'::DATE,'2026-12-28'::DATE,INTERVAL 1 DAY) s(d)
                    WHERE isodow(d)<=5)
                SELECT exchange, trade_date, true is_open, false is_half_day,
                    lag(trade_date) OVER w previous_trade_date, lead(trade_date) OVER w
                    next_trade_date FROM d CROSS JOIN (VALUES ('SH'), ('SZ')) t(exchange)
                    WINDOW w AS (PARTITION BY exchange ORDER BY trade_date);
            CREATE TABLE market.corporate_action (
                symbol VARCHAR, ex_date DATE, action_type VARCHAR, cash_dividend DECIMAL,
                bonus_share_ratio DECIMAL, transfer_share_ratio DECIMAL,
                rights_issue_ratio DECIMAL, rights_issue_price DECIMAL, split_ratio DECIMAL,
                source_name VARCHAR, record_date DATE);
            CREATE TABLE market.security_status_event (
                symbol VARCHAR, trade_date DATE, status VARCHAR, source_name VARCHAR,
                batch_id INT, effective_from DATE, effective_to DATE);
            CREATE TABLE bars AS
                WITH d AS (SELECT symbol, trade_date, row_number() OVER (
                    ORDER BY symbol, trade_date) id FROM market.security
                    JOIN market.trading_calendar USING (exchange))
                SELECT 'base' layer, symbol, 'stock' security_type, trade_date, 'none' adjust_type,
                    (99+id%5)::DECIMAL(18,4) AS open, 110.0 high, 90.0 low,
                    (100+id%7)::DECIMAL(18,4) AS close, 100.0 volume, 10000.0 amount,
                    'trusted' quality_status, false is_suspect, false is_suspended,
                    'data' source_name, id selected_raw_id FROM d;
            CREATE MACRO read_parquet(path, hive_partitioning:=true, union_by_name:=true)
                AS TABLE SELECT * EXCLUDE(layer) FROM bars WHERE layer=split_part(path,'/',1);
        """)
        yield conn


def report(db, names=(A, B)):
    ref = sessions.market.reference(db, END, list(names), history=sessions.HISTORY)
    candles.check_full_days(db, ref)
    return sessions.snapshot(db, ref, LAYERS, "delta")


def test_as_of_release_scope_cross_market_order_and_digest(db):
    original = report(db)
    assert original["start"] == DAYS[0] and original["first_target"] == DAYS[1]
    assert original["status"] == "ok" and len(original["pairs"]) == 4
    assert original["research_only"] and not original["execution_eligible"]
    assert not original["pit_verified"] and original["layers"] == ["delta", "base"]
    assert all(r["compounded_60"]["close_to_close"] is not None for r in original["results"])
    db.execute("""
        UPDATE bars SET open=91 WHERE trade_date>'2026-12-25';
        INSERT INTO bars SELECT * REPLACE ('qfq' AS adjust_type) FROM bars;
        INSERT INTO market.security_status_event VALUES
            ('600000.SH','2026-12-28','suspended','s',3,'2026-12-23','2026-12-28')
    """)
    assert report(db, (B, A)) == original
    db.execute("UPDATE bars SET selected_raw_id=NULL WHERE symbol=? AND trade_date=?", [A, END])
    updated = report(db)
    assert updated["inputs_sha256"] != original["inputs_sha256"]
    assert updated["results"][0]["missing_raw_id_dates"] == [END]
    assert updated["pairs"] == original["pairs"]


def test_rejected_replacement_and_duplicate_id_never_fall_through(db):
    db.execute("""INSERT INTO bars SELECT * REPLACE ('delta' AS layer,true AS is_suspect)
                  FROM bars WHERE symbol=? AND trade_date=?""", [A, DAYS[-2]])
    partial = report(db)
    assert partial["status"] == "partial" and partial["results"][0]["missing_overnight_dates"] == [
        DAYS[-2], END,
    ]
    assert partial["results"][1]["gaps"] == {}
    assert partial["pairs"][-1]["overnight_to_daytime"]["blocker"] is None
    db.execute("UPDATE bars SET selected_raw_id=989 WHERE trade_date=?", [END])
    blocked = report(db)
    assert blocked["status"] == "blocked"
    for row in blocked["results"]:
        assert row["gaps"]["invalid_or_reused_raw_id"] == [END]
        assert row["current"]["daytime"] is None


@pytest.mark.parametrize("expr", [
    "previous_trade_date=trade_date-8", "next_trade_date=trade_date+8", "is_half_day=true",
    "is_open=false",
])
def test_cross_exchange_disagreement_or_skipped_day_blocks(db, expr):
    db.execute(f"UPDATE market.trading_calendar SET {expr} WHERE exchange='SZ' AND trade_date=?",
               [DAYS[-4]])
    with pytest.raises(ValueError, match="inconsistent"):
        report(db)


def test_short_calendar_exposes_shortfall_without_inventing_a_first_return(db):
    db.execute("DELETE FROM market.trading_calendar WHERE trade_date<?", [END])
    partial = report(db)
    assert partial["status"] == "partial" and partial["calendar_shortfall"] == 60
    assert partial["first_target"] is None
    assert partial["results"][0]["current"]["overnight"] is None
    assert partial["pairs"][0]["prior_daytime_to_overnight"]["available_pairs"] == 0


def test_read_only_cli_and_limits(db, monkeypatch, capsys):
    calls = []

    def connect(path, **kwargs):
        calls.append((path, kwargs))
        return nullcontext(db)

    monkeypatch.setattr(candles, "duckdb", SimpleNamespace(connect=connect))
    monkeypatch.setattr(candles, "WarmLayerStore", object)
    monkeypatch.setattr(candles, "checked_release", lambda *args: "delta")
    monkeypatch.setattr(candles, "daily_bar_layers", lambda *args: LAYERS)
    for args in [
        ["--as-of", "2099-06-11", "--symbol", A], ["--as-of", str(END), "--symbol", "510300.SH"],
        ["--as-of", str(END), "--symbol", A, "--release-tag", " "],
        ["--as-of", str(END), "--symbol", A, "--symbol", A],
        ["--as-of", str(END)] + ["--symbol", A] * 9,
    ]:
        assert sessions.main(args) == 1
        assert json.loads(capsys.readouterr().out)["status"] == "blocked"
    assert not calls
    assert sessions.main(["--as-of", str(END), "--symbol", B, "--symbol", A]) == 0
    assert json.loads(capsys.readouterr().out)["release"] == "delta"
    assert len(calls) == 2 and calls[0][1]["read_only"] and calls[1][0] == ":memory:"
