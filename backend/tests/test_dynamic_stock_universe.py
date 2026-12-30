from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import duckdb
import pytest

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal
from app.backtest.stock_scenario import ExDateEvent, StockReplayScenario
from app.factors.rank_ic import rank_information_coefficient
from app.portfolio import PortfolioConstraints
from app.services.training_factor_selector import (
    InsufficientTrainingFactors,
    build_training_selection_policy,
)
from app.strategies import FactorScoreSpec
from scripts.research import dynamic_stock_universe as universe
from scripts.research.dynamic_stock_universe import (
    VERSION,
    build_history,
    daily_ics,
    decisions,
    select_window,
)
from scripts.research.replay_dynamic_stock_pool import frozen_marks, verify_execution

START = date(2022, 1, 1)
DAYS = [START + timedelta(days=i) for i in range(75)]


def _history_inputs(con, count):
    con.execute(
        """
        CREATE SCHEMA market;
        CREATE TABLE sessions AS
            SELECT DATE '2022-01-01' + i::INTEGER AS trade_date, i+1 AS seq
            FROM range(?) t(i)
    """,
        [count],
    )
    con.execute("""
        CREATE TABLE security AS
            SELECT symbol, security_type, listed::DATE list_date, ended::DATE delist_date,
                   false AS is_active
            FROM (VALUES
                ('A','stock','2022-01-01',NULL),
                ('B','stock','2022-01-01','2022-03-12'),
                ('C','stock','2022-01-01',NULL),
                ('D','stock','2022-01-01',NULL),
                ('E','stock','2022-03-06',NULL),
                ('I','index','2022-01-01',NULL),
                ('U','stock',NULL,NULL)
            ) t(symbol,security_type,listed,ended);
        CREATE TABLE market.daily_bar AS
            SELECT symbol,trade_date,'stock' AS security_type,'trusted' AS quality_status,
                   'none' AS adjust_type, false AS is_suspended, false AS is_suspect,
                   10 AS open, (10 + (seq % 4) * (ascii(symbol)-64) * 0.1)::DECIMAL(12,4)
                   AS close, 100 + seq AS volume, 200 + seq AS amount
            FROM sessions CROSS JOIN security WHERE NOT (symbol='C' AND seq=67);
        CREATE TABLE actions AS SELECT 'A' AS symbol, DATE '2022-03-08' AS ex_date,
            1::DECIMAL(18,6) AS cash_dividend, 0 AS bonus_share_ratio,
            NULL AS transfer_share_ratio, 0 AS rights_issue_ratio, 0 AS rights_issue_price,
            NULL AS split_ratio, 'cash_dividend' AS action_type
            WHERE EXISTS (SELECT 1 FROM sessions WHERE trade_date='2022-03-08')
    """)


def _ordered_panel(*, reverse, threads):
    with duckdb.connect(config={"threads": threads}) as con:
        _history_inputs(con, 61)
        # Nearly cancelling daily returns amplify any change in market summation order.
        order = "DESC" if reverse else "ASC"
        con.execute(f"""
            CREATE OR REPLACE TABLE security AS
                SELECT (100+i)::VARCHAR symbol, 'stock' security_type,
                       DATE '2010-01-01' list_date, NULL::DATE delist_date FROM range(33) r(i);
            CREATE OR REPLACE TABLE market.daily_bar AS
                SELECT symbol, trade_date, security_type, 'trusted' quality_status,
                       'none' adjust_type, false is_suspended, false is_suspect, 10 AS open,
                       (CASE WHEN seq<61 THEN 10 WHEN symbol<'116' THEN 11.25
                             WHEN symbol>'116' THEN 8.75 ELSE 10.02 END)::DECIMAL(14,4) AS close,
                       100 volume, 1000 amount
                FROM sessions CROSS JOIN security ORDER BY symbol {order}, trade_date {order}
        """)
        build_history(con, break_ambiguous_actions=True, ordered_market=True)
        return con.execute("""
            SELECT symbol, beta_60, residual_volatility_60 FROM panel
            WHERE seq=61 ORDER BY symbol
        """).fetchall()


def test_ordered_market_average_is_reproducible_and_opt_in():
    fields = ["beta_60", "residual_volatility_60"]
    clause = "avg(ret ORDER BY symbol)"
    assert clause in universe._metrics_sql(fields, continuous=True, ordered_market=True)
    assert clause not in universe._metrics_sql(fields, continuous=True)
    assert clause not in universe._metrics_sql(fields)
    sample = _ordered_panel(reverse=False, threads=2)
    assert len(sample) == 33 and all(None not in row for row in sample)
    assert sample == _ordered_panel(reverse=True, threads=1)
    assert sample == _ordered_panel(reverse=True, threads=2)


def history(con, count, *, invalid_rights=False, zero_volume=False):
    _history_inputs(con, count)
    if invalid_rights:
        con.execute("UPDATE actions SET action_type='rights_issue', cash_dividend=0")
    if zero_volume:
        con.execute(
            "UPDATE market.daily_bar SET volume=0 WHERE symbol='A' AND trade_date=?",
            [DAYS[19]],
        )
    build_history(con)


def test_future_action_gap_and_delisting_cannot_change_earlier_decisions():
    samples = []
    for length in [66, 75]:
        with duckdb.connect() as con:
            history(con, length)
            specs = [FactorScoreSpec("momentum_60", VERSION)]
            signals, sizes = decisions(con, specs, [DAYS[65]], 4)
            assert sizes == [4]
            assert {s.symbol for s in signals} == set("ABCD")
            samples.append(
                con.execute(
                    "FROM panel WHERE trade_date<=? ORDER BY symbol,trade_date", [DAYS[65]]
                ).fetchall()
            )
            if length == 75:
                assert (
                    con.execute("SELECT max(trade_date) FROM panel WHERE symbol='B'").fetchone()[0]
                    == DAYS[69]
                )
                assert (
                    con.execute("SELECT min(trade_date) FROM panel WHERE symbol='E'").fetchone()[0]
                    == DAYS[64]
                )
                assert con.execute(
                    "SELECT ret_1d,momentum_5 FROM panel WHERE symbol='C' AND seq=68"
                ).fetchone() == (None, None)
                assert (
                    con.execute(
                        "SELECT min(seq) FROM panel WHERE symbol='E' AND momentum_5 IS NOT NULL"
                    ).fetchone()[0]
                    == 70
                )
                assert con.execute(
                    "SELECT close FROM panel WHERE symbol='A' AND seq=67"
                ).fetchone()[0] > Decimal("11")
    assert samples[0] == samples[1]


def test_incomplete_rights_break_history_on_ex_date_only():
    with duckdb.connect() as con:
        history(con, 75, invalid_rights=True)
        assert con.execute("""
            SELECT seq,ret_1d IS NULL FROM panel WHERE symbol='A'
            AND seq BETWEEN 66 AND 68 ORDER BY seq
        """).fetchall() == [(66, False), (68, True)]


def test_conflicting_actions_break_only_the_ex_session_and_require_new_history():
    with duckdb.connect() as con:
        _history_inputs(con, 75)
        con.execute("INSERT INTO actions SELECT * REPLACE (0.16 AS cash_dividend) FROM actions")
        build_history(con, break_ambiguous_actions=True)
        assert con.execute("FROM adjustments").fetchall() == []
        assert con.execute("""
            SELECT seq,ret_1d IS NULL,momentum_5 IS NULL FROM panel
            WHERE symbol='A' AND seq IN (66,67,68,72,73) ORDER BY seq
        """).fetchall() == [(66, False, False), (68, True, True), (72, False, True),
                           (73, False, False)]


def test_adjustments_preserve_symbol_dates_exponents_and_unrounded_running_product():
    with duckdb.connect() as con:
        _history_inputs(con, 75)
        con.execute("""
            INSERT INTO actions BY NAME
            SELECT * REPLACE (DATE '2022-03-09' AS ex_date, 0.02 AS cash_dividend) FROM actions
            UNION ALL
            SELECT * REPLACE ('B' AS symbol, DATE '2022-03-06' AS ex_date, 9 AS cash_dividend)
            FROM actions
        """)
        build_history(con)
        # A's second multiplier would end in 615 if the first were rounded
        # before compounding. B's 10.0000 / 1.000000 has a positive exponent.
        assert con.execute("FROM adjustments ORDER BY symbol, effective").fetchall() == [
            ("A", DAYS[66], Decimal("1.10869565217391")),
            ("A", DAYS[67], Decimal("1.11085264760616")),
            ("B", DAYS[64], Decimal("10")),
        ]


def test_duplicate_ex_date_rejects_the_entire_adjustment_batch():
    with duckdb.connect() as con:
        _history_inputs(con, 75)
        con.execute("INSERT INTO actions SELECT * FROM actions")
        with pytest.raises(duckdb.ConstraintException):
            build_history(con)
        assert con.execute("FROM adjustments").fetchall() == []


def test_training_return_keeps_sub_float_differences_and_exact_ratio_ties(monkeypatch):
    monkeypatch.setattr(universe, "KNOWN_FACTORS", ("ret_1d",))
    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE panel AS
            SELECT symbol, seq, DATE '2022-01-01' + seq AS trade_date,
                   (CASE WHEN seq=0 THEN base ELSE target END)::DECIMAL(38,18) AS close,
                   score AS ret_1d
            FROM (VALUES ('A',10,9.999999999999999999,-1),
                         ('B',10,10.000000000000000000,0),
                         ('C',10,10.000000000000000001,1),
                         ('D',20,20.000000000000000002,1)) t(symbol,base,target,score)
            CROSS JOIN (VALUES (0),(1)) d(seq)
        """)
        assert daily_ics(con, DAYS[0], DAYS[1]) == {"ret_1d": {DAYS[0]: Decimal(1)}}


def test_rank_ic_uses_adjacent_sessions_and_excludes_last_label():
    with duckdb.connect() as con:
        history(con, 75)
        con.execute("UPDATE panel SET ret_1d=1 WHERE seq=66 AND symbol IN ('A','B')")
        con.execute("UPDATE panel SET close=20 WHERE seq IN (66,67) AND symbol IN ('B','D')")
        evidence = daily_ics(con, DAYS[0], DAYS[66])
        assert DAYS[66] not in evidence["ret_1d"]
        rows = con.execute("""
            SELECT a.symbol,a.ret_1d,a.close,b.close
            FROM panel a JOIN panel b USING(symbol) WHERE a.seq=66 AND b.seq=67
        """).fetchall()
        assert {r[0] for r in rows} == set("ABDE")
        expected = rank_information_coefficient(
            {s: x for s, x, _, _ in rows}, {s: b / a - 1 for s, _, a, b in rows}
        )
        assert abs(evidence["ret_1d"][DAYS[65]] - expected) < Decimal("1e-24")


def test_rank_ic_keeps_ties_and_return_ranks_local_to_each_factor_sample(monkeypatch):
    names = ("ret_1d", "ma_gap_5", "momentum_5", "volatility_5")
    monkeypatch.setattr(universe, "KNOWN_FACTORS", names)
    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE panel AS
            SELECT symbol, seq, DATE '2022-01-01' + seq AS trade_date,
                   (CASE WHEN seq=0 THEN 100 ELSE 100+gain END)::DECIMAL(14,4) AS close,
                   x AS ret_1d, y AS ma_gap_5, 1 AS momentum_5,
                   CASE WHEN symbol='A' THEN 1 END AS volatility_5
            FROM (VALUES ('A',1,1,1), ('B',2,1,NULL), ('C',2,2,2),
                         ('D',4,3,4), ('E',4,3,4), ('F',3,NULL,3)) t(symbol,gain,x,y)
            CROSS JOIN (VALUES (0),(1),(2)) d(seq)
        """)
        # Day 0 has different samples of five. Day 1 has constant returns.
        # First factor's twice-centered ranks are (-3,-3,0,3,3) and (-4,-1,-1,3,3).
        assert daily_ics(con, DAYS[0], DAYS[2]) == {
            "ret_1d": {DAYS[0]: Decimal(33) / 36},
            "ma_gap_5": {DAYS[0]: Decimal(1)},
            "momentum_5": {},
            "volatility_5": {},
        }


def test_rank_ic_releases_only_its_temporary_pairs_on_error(monkeypatch):
    def fail_ranking(con):
        assert con.execute("SELECT count(*) FROM temp.pairs").fetchone()[0] > 0
        raise RuntimeError("interrupted ranking")

    with duckdb.connect() as con:
        history(con, 75)
        con.execute("CREATE TABLE pairs AS SELECT 42 AS original")
        with monkeypatch.context() as patch:
            patch.setattr(universe, "_rank_ics", fail_ranking)
            with pytest.raises(RuntimeError, match="interrupted ranking"):
                daily_ics(con, DAYS[0], DAYS[66])
        assert con.execute("FROM pairs").fetchall() == [(42,)]
        assert daily_ics(con, DAYS[0], DAYS[66])["ret_1d"]
        assert con.execute("FROM pairs").fetchall() == [(42,)]


def test_daily_ics_horizon_shifts_the_forward_target(monkeypatch):
    monkeypatch.setattr(universe, "KNOWN_FACTORS", ("ret_1d",))
    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE panel AS
            SELECT symbol, seq, DATE '2022-01-01' + seq AS trade_date,
                   (100 + gain * seq)::DECIMAL(38,18) AS close,
                   score AS ret_1d
            FROM (VALUES ('A',1,-1), ('B',2,0), ('C',3,1)) t(symbol,gain,score)
            CROSS JOIN (VALUES (0),(1),(2)) d(seq)
        """)
        evidence = daily_ics(con, DAYS[0], DAYS[2], horizon=2)
        # Only seq 0 can start a two-session pair; its target is seq 2.
        assert set(evidence["ret_1d"]) == {DAYS[0]}
        expected = rank_information_coefficient(
            {"A": Decimal(-1), "B": Decimal(0), "C": Decimal(1)},
            {s: Decimal(2 * g) / 100 for s, g in (("A", 1), ("B", 2), ("C", 3))},
        )
        assert evidence["ret_1d"][DAYS[0]] == expected
        with pytest.raises(ValueError, match="horizon must be >= 1"):
            daily_ics(con, DAYS[0], DAYS[2], horizon=0)


def test_select_window_v2_trims_horizon_tail_and_binds_policy():
    specs = [FactorScoreSpec("ret_1d", VERSION)]
    values = {d: Decimal("0.2") + Decimal(i % 2) / 10 for i, d in enumerate(DAYS)}
    evidence = {"ret_1d": values}
    policy = build_training_selection_policy(
        "training_ic_v2", ic_horizon=5, min_ic_observations=5, min_surviving_factors=1
    )
    chosen = select_window(specs, evidence, DAYS[:60], policy)
    assert chosen.policy.strategy_id == "training_ic_v2"
    assert chosen.stats[0].observations == 55
    # The last horizon dates are labels only, never pair starts.
    values[DAYS[55]] = Decimal("-1")
    assert select_window(specs, evidence, DAYS[:60], policy) == chosen


def test_overlapping_windows_do_not_share_the_final_forward_label():
    specs = [FactorScoreSpec(name, VERSION) for name in ("ret_1d", "beta_60", "ma_gap_5")]
    values = {d: Decimal("0.2") + Decimal(i % 2) / 10 for i, d in enumerate(DAYS)}
    evidence = {spec.factor_name: values for spec in specs}
    chosen = select_window(specs, evidence, DAYS[:60])
    values[DAYS[59]] = Decimal("-1")
    assert select_window(specs, evidence, DAYS[:60]) == chosen
    assert chosen.stats[0].observations == 59
    with pytest.raises(InsufficientTrainingFactors, match="fewer than 3"):
        select_window(specs[:2], evidence, DAYS[:60])


def bar(day, price="10"):
    return SimpleNamespace(
        trade_date=day,
        symbol="A",
        open=Decimal(price),
        close=Decimal(price),
        adjust_type="none",
        security_type="stock",
        is_suspended=False,
    )


def test_stock_scenario_prior_ownership_shares_at_open_and_cash_at_close():
    events = {DAYS[2]: {"A": ExDateEvent(Decimal("0.5"), Decimal("0.2"), "mixed")}}
    industries = {d: {"A": "historical"} for d in DAYS[:3]}
    scenario = StockReplayScenario(events, industries, Decimal("0.2"))
    signals = [
        TargetWeightSignal(DAYS[0], "A", Decimal("1")),
        TargetWeightSignal(DAYS[1], "A", Decimal("0")),
    ]
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal("10000"),
        commission_rate=Decimal(0),
        slippage_bps=Decimal(0),
        portfolio_constraints=PortfolioConstraints(
            max_symbol_weight=Decimal("1"),
            max_industry_weight=Decimal("0.5"),
            cash_reserve_rate=Decimal("0"),
        ),
    )
    inputs = dict(bars=[bar(d) for d in DAYS[:3]], execution_calendar={"A": DAYS[:3]})
    result = engine.run(**inputs, signals=signals, stock_scenario=scenario)
    assert [t.quantity for t in result.trades] == [500, 600]
    assert result.final_equity - result.trades[-1].cash_after == Decimal("200")
    assert engine.run(**inputs, signals=signals, stock_scenario=scenario) == result
    assert engine.run(**inputs, signals=signals).final_equity == Decimal("10000")
    buy_on_ex = engine.run(
        **inputs,
        signals=[TargetWeightSignal(DAYS[1], "A", Decimal(1))],
        stock_scenario=scenario,
    )
    assert buy_on_ex.final_equity == Decimal("10000")
    assert buy_on_ex.positions[-1].quantity == 500


def test_unsupported_actions_block_only_actual_prior_holdings():
    event = ExDateEvent(Decimal(0), Decimal(0), "rights_issue")
    scenario = StockReplayScenario({START: {"A": event}}, {})
    assert scenario.apply_at_open(START, {"B": 100}, {"A"}) == 0
    with pytest.raises(ValueError, match="unsupported held"):
        scenario.apply_at_open(START, {"A": 100}, {"A"})


def test_missing_quote_cannot_fill_or_become_a_future_price():
    bars = [bar(DAYS[0]), bar(DAYS[1]), bar(DAYS[4], "12")]
    cal = {"A": DAYS[:5]}
    marks = frozen_marks(bars, cal, set())
    assert [m.close for m in marks.values()] == [Decimal(10), Decimal(10)]
    engine = DailyEventBacktestEngine(initial_cash=Decimal("10000"))
    signals = [
        TargetWeightSignal(DAYS[0], "A", Decimal("0.5")),
        TargetWeightSignal(DAYS[1], "A", Decimal(0)),
    ]
    with pytest.raises(ValueError, match="missing trusted held"):
        engine.run(bars=bars, execution_calendar=cal, signals=signals)
    result = engine.run(bars=bars + list(marks.values()), execution_calendar=cal, signals=signals)
    assert [t.trade_date for t in result.trades] == [DAYS[1], DAYS[4]]
    assert not frozen_marks(bars, cal, {("A", DAYS[2])})
    assert len(frozen_marks(bars[:2], cal, set())) == 2


def test_post_trade_check_rejects_zero_volume_delisting_and_unsupported_fills():
    with duckdb.connect() as con:
        history(con, 75, zero_volume=True)
        fill = SimpleNamespace(symbol="A", trade_date=DAYS[19])
        result = SimpleNamespace(positions=[], trades=[fill])
        with pytest.raises(ValueError, match="eligible trusted"):
            verify_execution(con, result, {}, {})
        fill.trade_date = DAYS[20]
        event = ExDateEvent(Decimal(0), Decimal(0), "rights_issue")
        with pytest.raises(ValueError, match="unsupported ex date"):
            verify_execution(con, result, {}, {DAYS[20]: {"A": event}})
        result.trades = []
        result.positions = [SimpleNamespace(symbol="B", trade_date=DAYS[70])]
        with pytest.raises(ValueError, match="unsupported held mark"):
            verify_execution(con, result, {("B", DAYS[70]): object()}, {})
