from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import duckdb
import pytest

from app.backtest import AShareCostFeeModel, DailyEventBacktestEngine, TargetWeightSignal
from app.backtest.stock_scenario import (
    ExDateEvent,
    StockExecutionStress,
    StockReplayScenario,
    UnsettledStockAction,
)
from app.portfolio import PortfolioConstraints
from app.strategies import FactorScoreSpec, MultiFactorStrategy
from scripts.research import (
    compare_stock_factor_portfolios as portfolios,
    replay_dynamic_stock_pool as replay,
    stock_replay_batches as batches,
)
from scripts.research.compare_stock_risk_filters import evaluate
from scripts.research.continuous_stock_replay import (
    FEE_RATES,
    StockWindow,
    continuous_signal_paths,
    continuous_signals,
    continuous_summary,
    validate_signal_paths,
    validate_windows,
)
from scripts.research.dynamic_stock_universe import (
    VERSION,
    SelectionPath,
    append_decisions,
    decisions,
)
from scripts.research.frozen_stock_market import FrozenStockMarket

DAYS = [date(2023, 1, 9) + timedelta(days=i) for i in range(5)]
SPECS = [FactorScoreSpec("ret_1d", VERSION)]


def test_execution_proof_requires_the_actual_symbol_and_day_together():
    def point(symbol, day):
        return SimpleNamespace(symbol=symbol, trade_date=day)

    with duckdb.connect() as con:
        con.execute("""
            CREATE TABLE panel(symbol VARCHAR, trade_date DATE);
            INSERT INTO panel VALUES ('A', ?), ('B', ?)
        """, DAYS[:2])
        result = SimpleNamespace(positions=[], trades=[point("B", DAYS[1]), point("A", DAYS[0])])
        replay.verify_execution(con, result, {}, {})
        result.trades.append(point("B", DAYS[0]))
        with pytest.raises(ValueError, match="eligible trusted"):
            replay.verify_execution(con, result, {}, {})


def windows():
    config = dict(
        factor_specs=["ret_1d"],
        top_n=1,
        lot_size=100,
        rebalance_interval=20,
        fee_model_version="a_share_cost_v1",
        **dict.fromkeys(FEE_RATES, "0"),
        portfolio_constraints={
            "max_symbol_weight": "1",
            "max_industry_weight": "1",
            "cash_reserve_rate": "0",
        },
    )
    return [
        StockWindow(
            config.copy(),
            days,
            [days[0]],
            SPECS,
            [TargetWeightSignal(days[0], symbol, Decimal(1))],
        )
        for days, symbol in [(DAYS[:2], "A"), (DAYS[2:], "B")]
    ]


def bar(day, symbol, price="10", suspended=False):
    return SimpleNamespace(
        trade_date=day,
        symbol=symbol,
        open=Decimal(price),
        close=Decimal(price),
        adjust_type="none",
        security_type="stock",
        is_suspended=suspended,
        limit_up=Decimal(price) * Decimal("1.1"),
        limit_down=Decimal(price) * Decimal("0.9"),
    )


def test_buffer_tie_at_rank_40_missing_coverage_and_future_data():
    with duckdb.connect() as con:
        # 40 and 41 tie. Stock 42 has the best first factor but no second factor.
        con.execute(
            """
            CREATE TABLE panel AS SELECT ?::DATE trade_date, printf('S%02d', i) symbol,
                (CASE WHEN i=42 THEN 100 ELSE -least(i,40) END)::DECIMAL(24,10) ret_1d,
                (CASE WHEN i<42 THEN 1 END)::DECIMAL(24,10) ma_gap_5
            FROM range(1,43) t(i) ORDER BY i DESC
        """,
            [DAYS[0]],
        )
        specs = [*SPECS, FactorScoreSpec("ma_gap_5", VERSION)]
        previous = {"S40", "S41", "S42"}
        args = (con, specs, DAYS[:1], 20)
        baseline, _ = decisions(*args, previous_symbols=previous)
        buffered, sizes = decisions(*args, previous_symbols=previous, rank_buffer=True)
        assert sizes == [41]
        assert [s.symbol for s in baseline if s.target_weight][-1] == "S20"
        assert [s.symbol for s in buffered if s.target_weight] == [
            *(f"S{i:02d}" for i in range(1, 20)),
            "S40",
        ]
        assert {s.symbol for s in buffered if not s.target_weight} == {"S41", "S42"}
        assert sum(s.target_weight for s in buffered) == 1
        con.execute("INSERT INTO panel VALUES (?, 'S41', 999, 999)", [DAYS[1]])
        assert decisions(*args, previous_symbols=previous, rank_buffer=True)[0] == buffered


def test_shared_frames_keep_each_selection_history_across_refits(monkeypatch):
    rankings = ["ABC", "BAC", "CBA", "BCA", "ABC"]
    periods = windows()
    with duckdb.connect() as con:
        con.execute("CREATE TABLE panel (trade_date DATE, symbol VARCHAR, ret_1d DECIMAL(24,10))")
        con.executemany("INSERT INTO panel VALUES (?, ?, ?)", [
            (day, symbol, -rank)
            for day, order in zip(DAYS, rankings, strict=True)
            for rank, symbol in enumerate(order)
        ])
        for window in periods:
            window.config["rebalance_interval"] = 1
            window.dates[:] = window.days
            window.reset_signals[:] = decisions(con, SPECS, window.dates, 1)[0]
        validate_windows(periods, DAYS)
        spy = Mock(wraps=con)
        paths = continuous_signal_paths(spy, periods)
        assert spy.execute.call_count == len(DAYS)
        for buffer, expected in [(False, "ABCBA"), (True, "AACCA")]:
            assert paths[buffer] == continuous_signals(con, periods, rank_buffer=buffer)
            assert [s.symbol for s in paths[buffer] if s.target_weight] == list(expected)
        # Both paths buy C at the refit, but they must exit different prior targets.
        assert paths[False][3] == TargetWeightSignal(DAYS[2], "B", Decimal(0))
        assert paths[True][2] == TargetWeightSignal(DAYS[2], "A", Decimal(0))

        # The combined CLI path also computes the reset targets on that same ranking.
        rank = Mock(wraps=MultiFactorStrategy._percentile_ranks)
        monkeypatch.setattr(MultiFactorStrategy, "_percentile_ranks", staticmethod(rank))
        carried = {buffer: SelectionPath(buffer) for buffer in (False, True)}
        spy.reset_mock()
        for window in periods:
            reset = SelectionPath()
            sizes = append_decisions(spy, SPECS, window.dates, 1, [reset, *carried.values()])
            assert sizes == [3] * len(window.dates)
            assert reset.signals == window.reset_signals
        assert rank.call_count == spy.execute.call_count == len(DAYS)
        assert validate_signal_paths(periods, carried) == paths
        first = carried[True].signals[0]
        carried[True].signals[0] = replace(first, symbol="B")
        with pytest.raises(ValueError, match="first continuous selection"):
            validate_signal_paths(periods, carried)
        carried[True].signals[0] = first
        carried[True].signals.pop(2)
        with pytest.raises(ValueError, match="incomplete target transition"):
            validate_signal_paths(periods, carried)


def test_refit_keeps_targets_separate_and_carries_positions_until_sell_can_fill():
    periods = windows()
    validate_windows(periods, DAYS)
    with duckdb.connect() as con:
        con.execute(
            """
            CREATE TABLE panel AS SELECT trade_date, symbol, ret_1d::DECIMAL(24,10) ret_1d
            FROM (VALUES
                (?, 'A', 2), (?, 'B', 1), (?, 'A', 1), (?, 'B', 2)
            ) p(trade_date, symbol, ret_1d)
        """,
            [DAYS[0], DAYS[0], DAYS[2], DAYS[2]],
        )
        signals = continuous_signals(con, periods, rank_buffer=False)
        kept = continuous_signals(con, periods, rank_buffer=True)
        assert [s.symbol for s in kept] == ["A", "A"]
        assert signals == [
            TargetWeightSignal(DAYS[0], "A", Decimal(1)),
            TargetWeightSignal(DAYS[2], "A", Decimal(0)),
            TargetWeightSignal(DAYS[2], "B", Decimal(1)),
        ]
        con.execute("UPDATE panel SET ret_1d=3 WHERE symbol='A' AND trade_date=?", [DAYS[2]])
        with pytest.raises(ValueError, match="differs from reset"):
            continuous_signals(con, periods, rank_buffer=False)

    engine = DailyEventBacktestEngine(
        initial_cash=Decimal(10000),
        commission_rate=Decimal(),
        slippage_bps=Decimal(),
        portfolio_constraints=PortfolioConstraints(
            max_symbol_weight=Decimal(1),
            max_industry_weight=Decimal(1),
            cash_reserve_rate=Decimal(),
        ),
    )
    scenario = StockReplayScenario(
        {DAYS[2]: {"A": ExDateEvent(Decimal(1), Decimal(), "cash_dividend")}},
        {day: {} for day in DAYS},
        use_plan_quantities=True,
    )
    result = engine.run(
        bars=[bar(d, "A", "11" if d >= DAYS[2] else "10", d == DAYS[3]) for d in DAYS]
        + [bar(d, "B") for d in DAYS],
        signals=signals,
        execution_calendar={"A": DAYS, "B": DAYS},
        stock_scenario=scenario,
    )
    assert [(t.trade_date, t.symbol, t.quantity) for t in result.trades] == [
        (DAYS[1], "A", 1000),
        (DAYS[3], "B", 100),
        (DAYS[4], "A", 1000),
    ]
    assert result.trades[-1].signal_date == DAYS[2]
    assert result.execution_events[0].status == "retry_scheduled"
    report = continuous_summary(result, periods)
    assert report["periods"][1]["start_day_pnl"] == 2000
    assert report["periods"][1]["net_return"] == Decimal("0.2")
    assert report["traded_notional"] == 22000
    assert replay.combined([result]).turnover_rate == Decimal(22000) / 11200
    with pytest.raises(ValueError, match="calendar mismatch"):
        continuous_summary(result, periods[:1])


@pytest.mark.parametrize("key", list(windows()[0].config))
def test_continuous_rejects_contract_drift(key):
    periods = windows()
    periods[1].config[key] = "different"
    with pytest.raises(ValueError, match="inconsistent"):
        validate_windows(periods, DAYS)


def test_continuous_rejects_overlap_gaps_and_off_schedule_decisions():
    first, second = windows()
    for days in (DAYS[1:], DAYS[3:]):
        with pytest.raises(ValueError, match="consecutive"):
            validate_windows([first, replace(second, days=days)], DAYS)
    with pytest.raises(ValueError, match="schedule"):
        validate_windows([first, replace(second, dates=[DAYS[3]])], DAYS)


def test_plan_quantity_avoids_false_lot_sales_without_changing_legacy_replay():
    days = DAYS[:3]
    symbols = [f"S{i}" for i in range(20)]
    industries = {d: {s: s for s in symbols} for d in days}
    engine = DailyEventBacktestEngine(
        initial_cash=Decimal(1000000),
        fee_model=AShareCostFeeModel(),
        portfolio_constraints=PortfolioConstraints(),
    )
    inputs = dict(
        signals=[TargetWeightSignal(d, s, Decimal("0.05")) for d in days[:2] for s in symbols],
        bars=[bar(d, s, "5.01") for d in days for s in symbols],
        execution_calendar={s: days for s in symbols},
    )
    legacy = engine.run(**inputs, stock_scenario=StockReplayScenario({}, industries))
    assert [t.quantity for t in legacy.trades if t.side == "sell"] == [100] * 20
    scenario = StockReplayScenario({}, industries, use_plan_quantities=True)
    actual = engine.run(**inputs, stock_scenario=scenario)
    assert actual.trades == legacy.trades[:20]
    assert [t.quantity for t in actual.trades] == [9400] * 20
    assert actual.final_equity == actual.equity_curve[1].total_equity
    with pytest.raises(ValueError, match="require portfolio constraints"):
        DailyEventBacktestEngine(initial_cash=Decimal(10000)).run(**inputs, stock_scenario=scenario)


def test_comparison_separates_sizing_and_tax_and_counts_costs_once(monkeypatch):
    periods = windows()
    for window in periods:
        window.config.update(commission_rate="0.001", slippage_bps="2")

    def market_inputs(con, signals, days, *, audit_slippage_bps=None):
        assert audit_slippage_bps is None
        symbols = sorted({s.symbol for s in signals})
        quotes = {(s, d): bar(d, s) for s in symbols for d in days}
        return replay.ReplayInputs(
            quotes, {s: days for s in symbols}, {}, {}, {d: {} for d in days}
        )

    def market_groups(con, groups, days, *, audit_slippage_bps, exclude_suspended=False):
        assert exclude_suspended is True  # continuous paths use the PIT suspension calendar
        return [
            market_inputs(con, signals, days, audit_slippage_bps=audit_slippage_bps)
            for signals in groups
        ]

    monkeypatch.setattr(replay, "_market_groups", market_groups)
    with duckdb.connect() as con:
        con.execute(
            """
            CREATE TABLE panel AS SELECT trade_date, symbol,
                (CASE WHEN (trade_date < ? AND symbol='A')
                        OR (trade_date >= ? AND symbol='B') THEN 2 ELSE 1 END)::DECIMAL(24,10)
                AS ret_1d
            FROM (SELECT unnest(?) trade_date) CROSS JOIN (VALUES ('A'), ('B')) t(symbol)
        """,
            [DAYS[2], DAYS[2], DAYS],
        )
        con.execute("""
            CREATE TABLE security AS SELECT symbol, min(trade_date) list_date,
            NULL::DATE delist_date FROM panel GROUP BY symbol
        """)
        first = periods[0]
        control = replay.replay(
            con,
            first.config,
            first.reset_signals,
            market_inputs(con, first.reset_signals, first.days),
        )
        reports = replay.compare_continuous(con, periods, DAYS, control)
        legacy, plain, taxed, kept, kept_taxed = reports
        assert legacy["sizing"] == "legacy_weight"
        assert {row["sizing"] for row in reports[1:]} == {"plan_quantity"}
        assert [row["dividend_tax"] for row in reports[1:]] == [0, Decimal("0.2")] * 2
        assert plain["signals_sha256"] == legacy["signals_sha256"] == taxed["signals_sha256"]
        assert kept["signals_sha256"] == kept_taxed["signals_sha256"]
        assert plain["changed"] == 0 and kept["changed"] == 1
        for row in reports:
            # Constant quotes. The only losses should be explicit fees and adverse fills.
            costs = row["explicit_fees"] + row["slippage"]
            assert costs > 0 and row["total"] == -costs / replay.CAPITAL
        assert plain["traded_notional"] > kept["traded_notional"]
        assert plain["two_sided_turnover"] > kept["two_sided_turnover"]


@pytest.fixture
def replay_market():
    """A refit replaces A with B. A pays a dividend and then cannot sell for one day."""
    periods = windows()
    for window, symbol in zip(periods, ("600001.SH", "600002.SH"), strict=True):
        window.config.update(commission_rate="0.001", slippage_bps="2")
        window.reset_signals[0] = replace(window.reset_signals[0], symbol=symbol)
    with duckdb.connect(":memory:") as con:
        con.execute("""
            ATTACH ':memory:' AS control;
            CREATE SCHEMA control.market;
            CREATE SCHEMA market;
            CREATE TABLE control.market.security_industry_history (
                symbol VARCHAR, effective_from DATE, effective_to DATE, industry VARCHAR
            );
        """)
        con.execute("""
            CREATE TABLE market.trading_calendar AS
            SELECT 'SH' exchange, unnest(?) trade_date, true is_open
        """, [DAYS])
        con.execute("""
            CREATE TABLE panel AS SELECT trade_date, symbol,
                (CASE WHEN (trade_date < ?) = (symbol='600001.SH')
                      THEN 2 ELSE 1 END)::DECIMAL(24,10) ret_1d
            FROM market.trading_calendar CROSS JOIN (VALUES ('600001.SH'), ('600002.SH')) t(symbol)
        """, [DAYS[2]])
        con.execute("""
            CREATE VIEW security AS SELECT symbol, min(trade_date) list_date,
                NULL::DATE delist_date FROM panel GROUP BY symbol;
            CREATE TABLE market.daily_bar AS SELECT symbol, trade_date,
                'stock' security_type, 'none' adjust_type, 10.00 AS open, 10.00 AS close,
                10.00 AS low, 10.00 AS high, 10.00 AS pre_close, 1000 volume, 10000 amount,
                NULL turnover_rate, NULL::DECIMAL(10,2) limit_up, NULL::DECIMAL(10,2) limit_down,
                false is_suspended, NULL::VARCHAR special_treatment_status, 'test' source_name,
                1 source_count, 100 quality_score, 'trusted' quality_status, false is_suspect,
                1 selected_raw_id FROM panel;
            CREATE TABLE market.corporate_action AS SELECT '600001.SH' symbol,
                DATE '2023-01-11' ex_date, 'cash_dividend' action_type, 0.10 cash_dividend,
                NULL bonus_share_ratio, NULL transfer_share_ratio, NULL rights_issue_ratio,
                NULL rights_issue_price, NULL split_ratio, NULL record_date, NULL payment_date,
                'fixture' source_name, NULL source_event_id, NULL note;
            CREATE TABLE control.market.security_status_event AS
                SELECT symbol, trade_date, 'baostock' source_name, 1 batch_id,
                    CASE WHEN trade_date <> '2023-01-12' THEN 'normal'
                         WHEN symbol='600001.SH' THEN 'suspended' ELSE 'st' END AS status
                FROM panel;
        """)
        first = periods[0]
        control = replay.replay(
            con, first.config, first.reset_signals,
            replay.market_inputs(con, first.reset_signals, first.days),
        )
        yield con, periods, control


def test_execution_value_pool_preserves_scale_sign_source_and_bounded_cardinality():
    pool = batches._ReplayValues(limit=8)
    amounts = ["1", "1.00", "1E+2", "100", "-0", "0", "0.00", "0E-6", "5", "6"]
    retained = [pool.price(Decimal(s)) for s in amounts]
    assert [v.as_tuple() for v in retained] == [Decimal(s).as_tuple() for s in amounts]
    assert pool.price(Decimal("1.00")) is retained[1]
    assert pool.price(Decimal("5")) is not retained[8]
    assert pool.price(None) is None and len(pool.prices) == 8
    assert batches._ReplayValues().price(Decimal("1.00")) is not retained[1]

    # Include distinct kinds, trailing zeros, signed zeros and both empty sides.
    a, b, c = Decimal("1"), Decimal("1.00"), Decimal("0")
    history = {"A": [(DAYS[0], "normal")], "B": [(DAYS[0], "normal")]}
    original = {
        1: ("own", a, c), 2: ("own", b, c), 3: ("own", a, Decimal("-0")),
        4: ("inferred", a, c), 5: ("missing", None, None), 6: ("own", b, c),
    }
    stored = SimpleNamespace(
        status={i: "normal" for i in original}, bands=original.copy(), status_history=history,
    )
    following = {**original, 5: ("own", Decimal("1.00"), Decimal(0))}
    other = SimpleNamespace(bands=following.copy())
    pool.policy(stored, other)
    assert repr(stored.bands) == repr(original)
    assert repr(other.bands) == repr(following)
    assert stored.bands[2] is stored.bands[6] is other.bands[5]
    assert stored.status_history["A"][0] is stored.status_history["B"][0]
    assert stored.bands[5] == ("missing", None, None)
    assert len(pool.bands) == 5
    assert len(pool.history) == len(pool.states) == 1


def test_batch_value_reuse_matches_unpooled_audit_and_execution(replay_market, monkeypatch):
    con, periods, _ = replay_market
    con.execute("""
        CREATE VIEW label_bars AS SELECT symbol,trade_date,amount FROM market.daily_bar;
        UPDATE market.daily_bar SET pre_close=NULL WHERE symbol='600002.SH';
    """)
    path = SelectionPath(signals=continuous_signals(con, periods, rank_buffer=False))

    def evaluate_once():
        return portfolios.evaluate(
            con, path, periods, scenarios=(*portfolios.COSTS, "stored"),
            batch_size=1, include_equity=True,
        )

    actual = evaluate_once()
    monkeypatch.setattr(batches._ReplayValues, "price", lambda self, v: v)
    monkeypatch.setattr(batches._ReplayValues, "policy", lambda self, a, b: None)
    expected = evaluate_once()
    assert actual == expected
    assert replay.digest(actual) == replay.digest(expected)


@pytest.mark.parametrize("missing_reference", [True, False])
def test_symbol_batches_preserve_fills_actions_retries_and_continuous_nav(
    replay_market, missing_reference,
):
    con, periods, _ = replay_market
    con.execute("""
        CREATE VIEW label_bars AS SELECT symbol,trade_date,amount FROM market.daily_bar;
        INSERT INTO control.market.security_industry_history
        SELECT DISTINCT symbol, DATE '2020-01-01', NULL, 'industry' FROM panel;
    """)
    if missing_reference:
        con.execute("UPDATE market.daily_bar SET pre_close=NULL")
        con.execute("DELETE FROM market.daily_bar WHERE symbol='600002.SH' AND trade_date=?",
                    [DAYS[0]])
    path = SelectionPath(signals=continuous_signals(con, periods, rank_buffer=False))

    def run(batch):
        results = portfolios.evaluate(
            con, path, periods, scenarios=(*portfolios.COSTS, "stored"),
            batch_size=batch, include_equity=True,
        )
        for item in results.values():
            evidence = item["status_audit"]
            if batch:
                assert evidence["layout"] == "symbol_batches_v1"
                assert len(evidence["batches"]) == (2 if batch == 1 else 1)
            item["status_audit"] = {
                key: evidence.get(key) for key in (
                    "states", "bands", "source_rows", "security_days", "blocked_attempts",
                    "adjacent_references", "fill_bands", "fill_band_origins",
                )
            }
        return results

    control = run(None)
    assert run(1) == run(2) == control
    assert len(control["adjacent"]["daily_equity"]) == len(DAYS)
    assert "daily_equity" not in control["double"]
    if missing_reference:
        assert control["stored"]["blocked"] == "no fills"
    with pytest.raises(ValueError, match="batch inputs"):
        run(0)
    with pytest.raises(ValueError, match="standard execution"):
        portfolios.evaluate(con, path, periods, batch_size=1, checked_conflicts={})


@pytest.mark.parametrize("missing_reference", [False, True])
def test_budget_groups_share_only_price_inputs(replay_market, monkeypatch, missing_reference):
    con, periods, _ = replay_market
    con.execute("CREATE VIEW label_bars AS SELECT symbol,trade_date,amount FROM market.daily_bar")
    if missing_reference:
        con.execute("UPDATE market.daily_bar SET pre_close=NULL")
    path = SelectionPath(signals=continuous_signals(con, periods, rank_buffer=False))
    smaller = SelectionPath(signals=[
        replace(s, target_weight=s.target_weight * Decimal(".30")) for s in path.signals
    ])
    options = dict(
        batch_size=1, scenarios=(*portfolios.COSTS, "stored"), markets=None, include_equity=True,
        measure_execution=lambda r: dict(fills=len(r.trades)),
    )
    paths = {"original": path, "smaller": smaller}
    expected = {
        k: portfolios.evaluate(con, p, periods, **options) for k, p in paths.items()
    }
    load = Mock(wraps=portfolios.batched_inputs)
    monkeypatch.setattr(portfolios, "batched_inputs", load)
    for signals in (
        path.signals[:-1],
        [replace(path.signals[0], target_weight=Decimal()), *path.signals[1:]],
        [replace(path.signals[0], symbol="999999.SZ"), *path.signals[1:]],
        [replace(path.signals[0], target_weight=Decimal("-0.1"))],
        [*path.signals, path.signals[-1]],
    ):
        with pytest.raises(ValueError, match="budget"):
            portfolios.evaluate_budgets(
                con, {**paths, "bad": SelectionPath(signals=signals)}, periods, **options,
            )
    load.assert_not_called()
    actual = portfolios.evaluate_budgets(con, paths, periods, **options)
    load.assert_called_once()
    assert actual == expected
    assert actual["original"]["adjacent"]["trades_sha256"] != (
        actual["smaller"]["adjacent"]["trades_sha256"]
    )
    if missing_reference:
        assert actual["smaller"]["stored"]["blocked"] == "no fills"
    reverse = portfolios.evaluate_budgets(con, dict(reversed(paths.items())), periods, **options)
    assert reverse == expected and load.call_count == 2
    actual["smaller"]["adjacent"]["status_audit"]["batches"].clear()
    assert actual["original"] == expected["original"]
    assert actual["smaller"]["stress"] == expected["smaller"]["stress"]


@pytest.mark.parametrize("suspended", [True, False])
def test_deferred_action_checks_fail_on_actual_exposure(replay_market, suspended):
    con, periods, _ = replay_market
    a = periods[0].reset_signals[0]
    if suspended:
        con.execute("UPDATE market.corporate_action SET ex_date=?", [DAYS[3]])
    else:
        con.execute("INSERT INTO market.corporate_action FROM market.corporate_action")
    day = DAYS[3] if suspended else DAYS[2]
    with pytest.raises(ValueError, match="ambiguous ex date"):
        replay.market_inputs(con, [a], DAYS, exclude_suspended=True)
    inputs = replay.market_inputs(
        con, [a], DAYS, exclude_suspended=True, defer_action_checks=True,
    )
    assert inputs.events[day][a.symbol].kind == "unsupported"
    with pytest.raises(ValueError, match="unsupported held action|missing ex-date quote"):
        replay.replay(con, periods[0].config, [a], inputs)
    if not suspended:
        con.execute("DELETE FROM panel WHERE symbol=? AND trade_date=?", [a.symbol, day])
        with pytest.raises(UnsettledStockAction, match="execution on unsupported"):
            replay.replay(con, periods[0].config, [replace(a, signal_date=DAYS[1])], inputs)
    late = replace(a, signal_date=day)
    assert replay.replay(con, periods[0].config, [late], inputs).trades[0].trade_date > day


def test_fractional_shares_block_only_the_account_that_actually_held_them(replay_market):
    con, periods, _ = replay_market
    a = periods[0].reset_signals[0]
    path = SelectionPath(signals=[a])
    con.execute("""
        ALTER TABLE market.corporate_action ALTER bonus_share_ratio TYPE DECIMAL(18,8);
        UPDATE market.corporate_action SET action_type='bonus_share',
            cash_dividend=0, bonus_share_ratio=0.00000001
    """)
    con.execute("""
        UPDATE control.market.security_status_event SET status='st'
        WHERE symbol=? AND trade_date=?
    """, [a.symbol, DAYS[1]])
    result = evaluate(con, periods, path, replay.selected(path.signals))
    assert set(result["base"]) == {"blocked", "signals_sha256"}
    assert "fractional distribution" in result["base"]["blocked"]
    for key in ("stored", "adjacent", "stress"):
        assert result[key]["no_fills"]
        assert result[key]["status_audit"]["baseline_restricted_fills"] is None
    con.execute("UPDATE control.market.security_status_event SET status='normal'")
    blocked = evaluate(con, periods, path, replay.selected(path.signals))
    assert all("blocked" in account and "total" not in account for account in blocked.values())


def test_continuous_status_audit_pairs_all_five_paths_and_shares_reads(replay_market):
    con, periods, control = replay_market
    spy = Mock(wraps=con)
    baseline = replay.compare_continuous(spy, periods, DAYS, control)
    # The execution calendar now reads the PIT status snapshot once, even without
    # a status audit; nothing else may hit that table on the baseline path.
    assert sum(
        "FROM control.market.security_status_event" in c.args[0]
        for c in spy.execute.call_args_list
    ) == 1
    spy.reset_mock()
    paired = replay.compare_continuous(
        spy, periods, DAYS, control, status_audit=True, first_audited_reset=control,
    )
    sql = [c.args[0] for c in spy.execute.call_args_list]
    assert sum("FROM panel WHERE trade_date" in q for q in sql) == 2
    assert sum("FROM market.daily_bar" in q for q in sql) == 1
    # One PIT calendar read plus one StatusAudit read per account group.
    assert sum("FROM control.market.security_status_event" in q for q in sql) == 3
    assert len(paired) == 5
    audits = []
    for original, report in zip(baseline, paired, strict=True):
        audit = report.pop("status_audit")
        audits.append(audit)
        assert report == original
        for field in ("group", "sizing", "dividend_tax", "signals_sha256", "days"):
            assert audit[field] == original[field]
        assert audit["research_only"] and not audit["pit_verified"]
        assert not audit["tradability_verified"] and not audit["survivorship_bias_resolved"]
        assert audit["baseline_equity_sha256"] == original["equity_sha256"]
        assert audit["total_delta"] == audit["total"] - original["total"]
        assert audit["drawdown_delta"] == audit["drawdown"] - original["drawdown"]
        assert audit["bands"]["inferred_ex_date"] == 1
        assert audit["periods"][1]["start_day_pnl"] == original["periods"][1]["start_day_pnl"]
    assert len({a["audit_sha256"] for a in audits}) == 5
    assert len({a["observations_sha256"] for a in audits}) == 2
    for audit in audits[:3]:
        # A PIT suspended session is removed from the execution calendar, so no
        # order is attempted there and the policy no longer needs to block it.
        assert audit["blocked_attempts"] == {"status:st_buy": 1}
        assert audit["baseline_restricted_fills"] == audit["blocked_attempts"]
        assert audit["trades"] == 2 and audit["terminal_market_value"] == 0
    assert audits[1]["total"] > audits[2]["total"]
    # Keeping A still generates a top-up order after the dividend, but the PIT
    # calendar rolls it to the next tradable session instead of blocking it.
    assert audits[3]["blocked_attempts"] == {}
    assert audits[3]["trades"] == 2 and baseline[3]["trades"] == 2
    assert audits[3]["terminal_market_value"] == Decimal("1008000")


def test_grouped_market_inputs_match_isolated_reads_including_original_bands(replay_market):
    con, periods, _ = replay_market
    a, b = (window.reset_signals[0] for window in periods)
    con.execute("UPDATE market.daily_bar SET limit_up=11 WHERE trade_date=?", [DAYS[1]])
    con.execute("DELETE FROM market.daily_bar WHERE symbol=? AND trade_date=?", [b.symbol, DAYS[2]])
    con.execute("""
        INSERT INTO control.market.security_industry_history
        VALUES (?, ?, NULL, 'Finance'), (?, ?, NULL, 'Materials')
    """, [a.symbol, DAYS[0], b.symbol, DAYS[1]])
    signals = [[a, b], [a]]
    actual = replay._market_groups(con, signals, DAYS, audit_slippage_bps=Decimal(2))
    for group, inputs in zip(signals, actual, strict=True):
        expected = replay.market_inputs(con, group, DAYS, audit_slippage_bps=Decimal(2))
        assert replace(inputs, audit=None) == replace(expected, audit=None)
        assert inputs.audit.evidence == expected.audit.evidence
        assert inputs.audit.bands == expected.audit.bands
        assert inputs.audit.status == expected.audit.status
        assert inputs.audit.bands[a.symbol, DAYS[1]][0] == "invalid_stored"
    assert (b.symbol, DAYS[2]) in actual[0].marks
    assert (b.symbol, DAYS[2]) not in actual[1].marks


def test_no_history_blocks_all_continuous_buys_without_changing_baseline(replay_market):
    con, periods, control = replay_market
    con.execute("DELETE FROM control.market.security_status_event")
    results = replay.compare_continuous(con, periods, DAYS, control, status_audit=True)
    for report in results:
        assert report["trades"] > 0
        audit = report["status_audit"]
        assert audit["trades"] == 0 and audit["total"] == 0
        assert audit["states"] == {"unknown": audit["security_days"]}
        assert audit["blocked_attempts"]["status:unknown"] > 0
    with pytest.raises(ValueError, match="first audited reset"):
        replay.compare_continuous(
            con, periods, DAYS, control, status_audit=True, first_audited_reset=control,
        )


def test_audit_sees_stored_bands_before_fallback_and_ex_date_overrides(replay_market):
    con, periods, _ = replay_market
    con.execute("UPDATE market.daily_bar SET limit_down=9 WHERE trade_date=?", [DAYS[1]])
    con.execute(
        "UPDATE market.daily_bar SET limit_down=8,limit_up=12 WHERE trade_date=?", [DAYS[2]]
    )
    signals = periods[0].reset_signals
    baseline = replay.market_inputs(con, signals, DAYS)
    inputs = replay.market_inputs(con, signals, DAYS, audit_slippage_bps=Decimal(0))
    assert baseline.quotes == inputs.quotes
    assert inputs.audit.bands["600001.SH", DAYS[1]] == ("invalid_stored", None, None)
    assert inputs.quotes["600001.SH", DAYS[1]].limit_up == 11
    assert inputs.audit.bands["600001.SH", DAYS[2]] == ("stored_unverified", 12, 8)
    assert inputs.quotes["600001.SH", DAYS[2]].limit_up == Decimal("10.89")
    with pytest.raises(ValueError, match="requires signals"):
        replay.market_inputs(con, [], DAYS)


def test_only_unique_priced_rights_with_real_quote_allow_predeclared_abstention(replay_market):
    con, periods, _ = replay_market
    signal = periods[0].reset_signals[0]
    con.execute("""
        ALTER TABLE market.corporate_action ALTER rights_issue_ratio TYPE DECIMAL(20,8);
        ALTER TABLE market.corporate_action ALTER rights_issue_price TYPE DECIMAL(20,6);
        UPDATE market.corporate_action SET action_type='rights_issue',
            cash_dividend=0, rights_issue_ratio=0.15, rights_issue_price=14.43;
        UPDATE market.daily_bar SET limit_up=11, limit_down=9
    """)

    def inputs():
        return replay.market_inputs(
            con, [signal], DAYS, audit_slippage_bps=Decimal("2"),
            exclude_suspended=True, defer_action_checks=True,
        )

    def attempt(frozen):
        policy = StockExecutionStress("floor", True, True)
        result = replay.replay(
            con, periods[0].config, [signal], frozen, use_plan_quantities=True,
            tradability_policy=frozen.audit, stress=policy,
        )
        return result, policy

    base = inputs()
    assert base.events[DAYS[2]][signal.symbol].kind == "unsupported"
    assert base.events[DAYS[2]][signal.symbol].rights_terms == (Decimal("0.15"), Decimal("14.43"))
    with pytest.raises(UnsettledStockAction, match="unsupported held"):
        replay.replay(con, periods[0].config, [signal], base)
    result, policy = attempt(base)
    assert len(result.trades) == 1 and policy.adjustments[0]["added"] == 0
    for config, audit, stress in (
        (periods[0].config, base.audit, policy),
        (periods[0].config, object(), StockExecutionStress()),
        (dict(periods[0].config, slippage_bps="10"), base.audit, StockExecutionStress()),
    ):
        with pytest.raises(ValueError, match="fresh, audited"):
            replay.replay(
                con, config, [signal], base, use_plan_quantities=True,
                tradability_policy=audit, stress=stress,
            )
    assert result.trades[0].quantity == result.positions[-1].quantity
    con.execute("INSERT INTO market.corporate_action FROM market.corporate_action")
    ambiguous = inputs()
    assert ambiguous.events[DAYS[2]][signal.symbol].rights_terms is None
    with pytest.raises(UnsettledStockAction, match="unsupported held"):
        attempt(ambiguous)


@pytest.mark.parametrize("case", ["normal", "gap", "incomplete", "conflict", "halt", "sell_retry"])
def test_frozen_grid_has_exact_daily_execution_and_status_parity(replay_market, case):
    con, periods, _ = replay_market
    con.execute("""
        CREATE VIEW label_bars AS SELECT symbol,trade_date,amount FROM market.daily_bar;
        UPDATE market.daily_bar SET pre_close = NULL WHERE symbol='600002.SH';
        INSERT INTO control.market.security_industry_history
        SELECT DISTINCT symbol, DATE '2020-01-01', NULL, 'old' FROM panel;
    """)
    if case == "gap":
        con.execute("""
            DELETE FROM market.daily_bar
            WHERE symbol='600002.SH' AND trade_date='2023-01-11'
        """)
    if case == "incomplete":
        con.execute("""
            UPDATE control.market.security_status_event SET batch_id=NULL
            WHERE symbol='600001.SH' AND trade_date='2023-01-10'
        """)
    if case == "conflict":
        con.execute("""
            UPDATE market.daily_bar SET special_treatment_status='st'
            WHERE symbol='600001.SH' AND trade_date='2023-01-10'
        """)
    if case == "sell_retry":
        con.execute("""
            UPDATE control.market.security_status_event SET status='normal';
            UPDATE market.daily_bar SET open=9 WHERE trade_date='2023-01-12'
        """)
    signals = continuous_signals(con, periods, rank_buffer=False)
    book = FrozenStockMarket.load(con, [s.symbol for s in signals], DAYS, Decimal(2), size=1)
    assert book.evidence["packed_bytes"] == 2 * len(DAYS) * 33
    assert replay.digest(book.evidence) == book.fingerprint
    if case == "halt":
        # This account has a real quote during its only member's suspension.
        signals = signals[:1]
    reference, policy = batches.batched_inputs(con, signals, DAYS, Decimal(2), 1)
    indexed, adjacent = book.inputs(signals, DAYS, Decimal(2))
    assert indexed.industries == reference.industries
    assert indexed.quotes == reference.quotes
    assert dict(indexed.audit.status) == reference.audit.status
    assert dict(indexed.audit.bands) == reference.audit.bands
    assert dict(adjacent.bands) == policy.bands
    assert indexed.marks.keys() == reference.marks.keys()
    assert indexed.events == reference.events
    assert indexed.suspended_days == reference.suspended_days

    def evaluate(inputs, audit):
        stress = StockExecutionStress("floor", True, True)
        result = replay.replay(
            con, periods[0].config, signals, inputs,
            use_plan_quantities=True, tradability_policy=audit, stress=stress,
        )
        assert [p.trade_date for p in result.equity_curve] == DAYS
        report = audit.report(inputs.quotes, None, result)
        checks = {k: report[k] for k in ("blocked_attempts", "fill_bands", "fill_band_origins")}
        return (
            result, replay.digest(result), stress.adjustments, checks,
            audit.unknown_targets(result), audit.conflict_activity(result),
            portfolios.capacity(con, result.trades),
        )

    for ordinary, fast in [(reference.audit, indexed.audit), (policy, adjacent)]:
        actual = evaluate(indexed, fast)
        assert evaluate(reference, ordinary) == actual
        if case == "incomplete":
            assert actual[4]["causes"].get("incomplete_lineage")
        if case == "conflict":
            assert actual[5]["calendar_keys"] == 1
        if case == "sell_retry":
            assert any(e.status == "retry_scheduled" for e in actual[0].execution_events)


def test_frozen_grid_rejects_mismatched_evidence_and_uncovered_dates(replay_market):
    con, periods, _ = replay_market
    signals = periods[0].reset_signals
    member = signals[0].symbol
    config = periods[0].config

    def load():
        return FrozenStockMarket.load(con, [member], DAYS, Decimal(2))

    book = load()
    inputs, adjacent = book.inputs(signals, DAYS, Decimal(2))
    con.execute("UPDATE market.daily_bar SET close=10.01 WHERE trade_date=?", [DAYS[1]])
    updated = load()
    assert book.fingerprint != updated.fingerprint
    _, detached = updated.inputs(signals, DAYS, Decimal(2))
    with pytest.raises(ValueError, match="detached"):
        replay.replay(
            con, config, signals, inputs, use_plan_quantities=True, tradability_policy=detached,
        )
    with pytest.raises(ValueError, match="own calendar, audit"):
        replay.engine(config).run(
            bars=inputs.grid, signals=signals, execution_calendar=inputs.calendar,
            stock_scenario=StockReplayScenario(
                inputs.events, inputs.industries, Decimal(0), use_plan_quantities=True,
            ),
        )
    with pytest.raises(ValueError, match="does not cover"):
        book.inputs(signals, DAYS[:-1], Decimal(2))
    with pytest.raises(ValueError, match="does not cover"):
        book.inputs(periods[1].reset_signals, DAYS, Decimal(2))
    with pytest.raises(ValueError, match="session mismatch"):
        replace(inputs.grid, days=(*DAYS, DAYS[-1] + timedelta(days=1)))
    with pytest.raises(ValueError, match="sealed"):
        adjacent.with_tiered_status(inputs.quotes, inputs.events, DAYS)
    with pytest.raises(TypeError):
        inputs.quotes[member, DAYS[1]] = None
    with pytest.raises(TypeError):
        book.series[member].values[0] = 0
