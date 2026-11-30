"""Compare cash reserves for the fixed 510300 research comparison."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date
from decimal import Decimal

import duckdb

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal, build_fee_model
from app.backtest.engine import EquitySnapshot, ResearchOpeningOrderPolicy
from app.backtest.performance import BacktestPerformanceAnalyzer
from app.repositories.research_read import WarmResearchReadRepository
from app.services.backtest_snapshot import _build_market_snapshot
from scripts.research.challenge_etf_trend import (
    EARLY_PHASE,
    EARLY_START,
    END,
    ETF_TICK,
    INITIAL_CASH,
    RESERVE_WEIGHT,
    REVIEW_INTERVAL,
    SYMBOL,
    WINDOW,
    etf_dividends,
    shock_drawdown,
    with_etf_limits,
)

SOURCE_SHA = "0da947c6fbbb8854f44134d1b1306b608d61052543249893b8c92384cedd8b84"
RETAINED_FRACTION = Decimal("0.70")
UP_STEP = Decimal("1.10")
UP_SESSIONS = (0, 4, 10, 11, 14)
PHASES = (EARLY_PHASE, 0, 5, 10, 15)
EXECUTION_CASES = ((2, 0), (15, 0), (15, 1), (15, 3))


def retained_fraction_for_rise(rise_sessions: int) -> Decimal:
    """Required cash fraction before a bounded gain followed by loss of noncash value."""
    retained_after_rise = RETAINED_FRACTION * UP_STEP ** rise_sessions
    return retained_after_rise / (Decimal(1) - RETAINED_FRACTION + retained_after_rise)


def cash_only_drawdown(
    curve: list[EquitySnapshot], *, rise_sessions: int,
    reserved_cash: dict[date, Decimal] | None = None,
) -> tuple[Decimal, date | None, int]:
    """Preserve the historic peak and account for a hypothetical intervening ETF gain."""
    gain = UP_STEP ** rise_sessions - Decimal(1)
    peak = INITIAL_CASH
    maximum_drawdown = Decimal(0)
    anchor = None
    breaches = 0
    reserved_by_date = reserved_cash or {}
    for point in curve:
        peak = max(peak, point.total_equity)
        upper_peak = max(peak, point.total_equity + point.market_value * gain)
        available_cash = point.cash - reserved_by_date.get(point.trade_date, Decimal(0))
        drawdown = Decimal(1) - available_cash / upper_peak
        if drawdown > maximum_drawdown:
            maximum_drawdown = drawdown
            anchor = point.trade_date
        if drawdown > Decimal(1) - RETAINED_FRACTION:
            breaches += 1
    return maximum_drawdown, anchor, breaches


def replay(connection: duckdb.DuckDBPyConnection) -> dict:
    repository = WarmResearchReadRepository(connection)
    keys = {"symbols": [SYMBOL], "start_date": EARLY_START, "end_date": END}
    bars = repository.list_daily_bars(**keys, adjust_type="none", enrich_price_limits=False)
    calendar = repository.load_execution_calendar(**keys)
    actions = repository.list_corporate_actions(**keys)
    snapshot = _build_market_snapshot(
        **keys, bars=bars, corporate_actions=actions, execution_calendar=calendar,
    )
    if snapshot["sha256"] != SOURCE_SHA or [bar.trade_date for bar in bars] != calendar[SYMBOL]:
        raise ValueError("cash-reserve comparison requires the complete reviewed market history")
    dividends = etf_dividends(actions, expected_count=14)
    amounts = {item.ex_date: item.cash_per_share for item in dividends}
    prepared = with_etf_limits(bars, amounts)
    experiments = {
        "fixed_25": (RESERVE_WEIGHT, None, False),
        "fixed_20": (Decimal("0.20"), None, False),
        "fixed_15": (Decimal("0.15"), None, False),
        "fixed_10": (Decimal("0.10"), None, False),
        "cash_floor_70": (RESERVE_WEIGHT, RETAINED_FRACTION, False),
        "fixed_20_with_cash_floor": (Decimal("0.20"), RETAINED_FRACTION, False),
        "cash_floor_four_day_buffer": (RESERVE_WEIGHT, retained_fraction_for_rise(4), False),
        "cash_floor_eight_day_buffer": (RESERVE_WEIGHT, retained_fraction_for_rise(8), False),
        "cash_floor_fourteen_day_buffer": (RESERVE_WEIGHT, retained_fraction_for_rise(14), False),
        "cash_floor_exit_four_day": (RESERVE_WEIGHT, retained_fraction_for_rise(8), True),
        "cash_floor_exit_ten_day": (RESERVE_WEIGHT, retained_fraction_for_rise(14), True),
    }
    analyzer = BacktestPerformanceAnalyzer()
    results = []
    for phase in PHASES:
        review_days = calendar[SYMBOL][WINDOW - 1 + phase::REVIEW_INTERVAL]
        scheduled_reviews = set(review_days)
        for case, (weight, floor_fraction, exit_at_floor) in experiments.items():
            signals = [TargetWeightSignal(day, SYMBOL, weight) for day in review_days]
            for bps, delay in EXECUTION_CASES:
                policy = ResearchOpeningOrderPolicy(
                    require_price_limits=True, price_tick=ETF_TICK,
                    cash_floor_peak_fraction=floor_fraction, exit_below_cash_floor=exit_at_floor,
                    sell_open_delay=delay,
                )
                fee = build_fee_model(
                    fee_model_version="a_share_cost_v1", slippage_bps=Decimal(bps),
                    sell_stamp_duty_rate=Decimal(0), transfer_fee_rate=Decimal(0),
                    exchange_fee_rate=Decimal(0),
                )
                engine = DailyEventBacktestEngine(initial_cash=INITIAL_CASH, fee_model=fee)
                result = engine.run(
                    bars=prepared, signals=signals, execution_calendar=calendar,
                    research_cash_dividends=dividends, research_opening_orders=policy,
                )
                curve = [
                    point for point in result.equity_curve if point.trade_date >= review_days[0]
                ]
                metrics = analyzer.analyze_equity(
                    initial_cash=INITIAL_CASH, equities=[point.total_equity for point in curve],
                )
                reserved = {
                    order.signal_date: order.reserved_cash for order in result.frozen_opening_orders
                }
                etf_weights = [point.market_value / point.total_equity for point in curve]
                completed_sell_signals = {
                    trade.signal_date for trade in result.trades if trade.side == "sell"
                }
                results.append({
                    "case": case, "phase": phase, "slippage_bps": bps, "blocked_open_sales": delay,
                    "etf_target_weight": weight, "buy_cash_floor_fraction": floor_fraction,
                    "exit_below_cash_floor": exit_at_floor,
                    "return": metrics.total_return, "annualized_return": metrics.annualized_return,
                    "historical_maximum_drawdown": -metrics.maximum_drawdown,
                    "maximum_etf_weight": max(etf_weights),
                    "mean_etf_weight": sum(etf_weights, Decimal(0)) / len(etf_weights),
                    "final_equity": result.final_equity, "trade_count": len(result.trades),
                    "buy_count": sum(trade.side == "buy" for trade in result.trades),
                    "off_schedule_cash_floor_exits": sum(
                        event.trigger_date not in scheduled_reviews
                        for event in result.cash_floor_exits
                    ),
                    "cash_floor_exits": [asdict(event) for event in result.cash_floor_exits],
                    "unfilled_cash_floor_exits": [
                        event.trigger_date for event in result.cash_floor_exits
                        if event.sell_signal_date not in completed_sell_signals
                    ],
                    "trade_notional": sum(
                        trade.fill_price * trade.quantity for trade in result.trades
                    ),
                    "fees_and_modeled_slippage": sum(
                        trade.commission
                        + abs(trade.fill_price - trade.reference_price) * trade.quantity
                        for trade in result.trades
                    ),
                    "blocked_sell_attempts": sum(
                        event.side == "sell" for event in result.execution_events
                    ),
                    "etf_loss_preserving_receivables": -shock_drawdown(curve, None)[
                        "maximum_drawdown"
                    ],
                    "cash_after_buy_reservations": cash_only_drawdown(
                        curve, rise_sessions=0, reserved_cash=reserved,
                    ),
                    "cash_only_stress": {
                        days: cash_only_drawdown(curve, rise_sessions=days) for days in UP_SESSIONS
                    },
                })
    return {"market_snapshot": snapshot, "initial_cash": INITIAL_CASH, "scenarios": results}


def main() -> None:
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        report = replay(connection)
    print(json.dumps(report, default=str, indent=2))


if __name__ == "__main__":
    main()
