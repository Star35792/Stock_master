from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import duckdb
import pytest

from app.backtest import AShareCostFeeModel, DailyEventBacktestEngine, TargetWeightSignal
from app.backtest.stock_scenario import ExDateEvent, StockReplayScenario
from app.portfolio import PortfolioConstraints
from app.strategies import FactorScoreSpec
from scripts.research import replay_dynamic_stock_pool as replay
from scripts.research.continuous_stock_replay import (
    FEE_RATES,
    StockWindow,
    continuous_signals,
    continuous_summary,
    validate_windows,
)
from scripts.research.dynamic_stock_universe import VERSION, decisions

DAYS = [date(2023, 1, 9) + timedelta(days=i) for i in range(5)]
SPECS = [FactorScoreSpec("ret_1d", VERSION)]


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

    def market_inputs(con, signals, days):
        symbols = sorted({s.symbol for s in signals})
        bars = [bar(d, s) for s in symbols for d in days]
        return bars, {s: days for s in symbols}, {}, {}, {d: {} for d in days}

    monkeypatch.setattr(replay, "market_inputs", market_inputs)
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
