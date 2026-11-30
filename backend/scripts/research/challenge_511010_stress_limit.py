"""Test a 511010 limit order sized by a strict, declared cash stress."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from statistics import median
from types import SimpleNamespace

import duckdb

from app.backtest.engine import BacktestResult
from app.repositories.research_read import WarmResearchReadRepository
from scripts.research.challenge_511010_allocation import (
    BOND,
    EXECUTION_CASES,
    HORIZONS,
    REVIEW_INTERVAL,
    Inputs,
    book_summary,
    inputs,
    measure,
    run_window,
)
from scripts.research.challenge_511010_risk_budget import CASH_FLOOR, STRESS_CASES

RISK_LIMIT = Decimal("0.30")
GROWTH = Decimal("1.10") ** 10
BOND_TARGET = {BOND: Decimal("0.20")}
BOOKS = {
    "fixed": (None, None),
    "cash_floor": (CASH_FLOOR, None),
    "stress_limit": (Decimal(1) - RISK_LIMIT, GROWTH),
}


def run_book(
    market: Inputs, start: int, end: int, book: str, bps: int, delay: int,
    *, next_open: date | None = None,
) -> BacktestResult:
    floor, growth = BOOKS[book]
    return run_window(
        market, start, end, BOND_TARGET, bps, delay, exit_cash_floor=floor,
        cash_stress_growth_factor=growth, next_open_after_history=next_open,
    )


def stress_check(result: BacktestResult, closes: dict[date, Decimal]) -> dict:
    """Independently audit the admitted order and the actual end-of-day held estate."""
    peak = result.initial_cash
    held_over_limit = []
    orders = []
    worst_held = Decimal(0)
    for point in result.equity_curve:
        peak = max(peak, point.total_equity)
        after_growth = point.market_value * GROWTH + point.dividend_receivable
        held_drop = 1 - point.cash / max(peak, point.cash + after_growth)
        worst_held = max(worst_held, held_drop)
        if held_drop >= RISK_LIMIT:
            held_over_limit.append(point.trade_date)
        for pending in result.closing_opening_orders[point.trade_date]:
            order = pending.order
            if order.quantity_delta > 0:
                net_cash = point.cash - order.reserved_cash
                new_value = order.quantity_delta * closes[point.trade_date]
                drop = 1 - net_cash / max(peak, net_cash + after_growth + new_value * GROWTH)
                orders.append((drop, point.trade_date))
    return {
        "approved_buy_orders": len(orders), "worst_approved_buy": max(orders, default=None),
        "held_stress_breach_dates": held_over_limit, "worst_held_stress": worst_held,
        "exit_trigger_count": len(result.cash_floor_exits),
        "rejected_buy_attempts": sum(row.side == "buy" for row in result.execution_events),
        "rejected_sell_attempts": sum(row.side == "sell" for row in result.execution_events),
    }


def verify_approved_orders(audit: dict) -> None:
    worst = audit["worst_approved_buy"]
    if worst is not None and worst[0] >= RISK_LIMIT:
        raise ValueError(f"a frozen buy reached the declared stress threshold on {worst[1]}")


def rolling(market: Inputs, closes: dict, bps: int, delay: int) -> dict:
    start, last = market.review_offset, len(market.days) - 1
    results = {horizon: [] for horizon in HORIZONS}
    for anchor in range(start, last - min(HORIZONS) + 1, REVIEW_INTERVAL):
        horizons = [horizon for horizon in HORIZONS if anchor + horizon <= last]
        for horizon in horizons:
            run = run_book(market, anchor, anchor + horizon, "stress_limit", bps, delay)
            audit = stress_check(run, closes)
            verify_approved_orders(audit)
            results[horizon].append((measure(run, horizon), audit))
    return {
        horizon: {
            "windows": len(rows), "never_held": sum(not metric.trades for metric, _ in rows),
            "losses": sum(metric.net_return < 0 for metric, _ in rows),
            "median_return": median(metric.net_return for metric, _ in rows),
            "max_drawdown": max(metric.max_drawdown for metric, _ in rows),
            "held_stress_breach_windows": sum(bool(audit["held_stress_breach_dates"])
                                              for _, audit in rows),
            "worst_held_stress": max(audit["worst_held_stress"] for _, audit in rows),
        }
        for horizon, rows in results.items()
    }


def audit_prefixes(market: Inputs) -> int:
    start, last = market.review_offset, len(market.days) - 1
    offsets = {day: index for index, day in enumerate(market.days)}
    cutoffs = {*range(start + 200, last - 20, 240), *(offsets[item.ex_date] for item in
               market.dividends if item.symbol == BOND and item.ex_date in offsets)}
    total = 0
    for end in sorted(index for index in cutoffs if start < index <= last - 20):
        anchor = max(start, start + ((end - start - 240) // REVIEW_INTERVAL) * REVIEW_INTERVAL)
        cutoff = market.days[end]
        prefix = run_book(market, anchor, end, "stress_limit", 50, 3)
        later = run_book(market, anchor, end + 20, "stress_limit", 50, 3)
        if (
            prefix.equity_curve != later.equity_curve[:len(prefix.equity_curve)]
            or prefix.positions != [row for row in later.positions if row.trade_date <= cutoff]
            or prefix.trades != [row for row in later.trades if row.trade_date <= cutoff]
            or prefix.execution_events != [row for row in later.execution_events
                                           if row.trade_date <= cutoff]
            or prefix.cash_floor_exits != tuple(row for row in later.cash_floor_exits
                                               if row.trigger_date <= cutoff)
            or prefix.research_dividends != tuple(row for row in later.research_dividends
                                                 if row.event.ex_date <= cutoff)
            or prefix.frozen_opening_orders != tuple(row for row in later.frozen_opening_orders
                                                    if row.signal_date <= cutoff)
            or prefix.closing_opening_orders != {day: rows for day, rows
                                                  in later.closing_opening_orders.items()
                                                  if day <= cutoff}
        ):
            raise ValueError(f"later data changed the stress-limited strategy through {cutoff}")
        total += 1
    return total


def blocked_exit_counterexample(initial_close: Decimal) -> dict:
    # Start with a fill at the known close. Then lose sell liquidity during the run-up;
    # during the drop, the open is on the lower price limit.
    days = [date(2027, 1, 4) + timedelta(days=offset) for offset in range(31)]
    closes = [initial_close]
    for change in [Decimal("1.10")] * 15 + [Decimal("0.90")] * 15:
        closes.append((closes[-1] * change).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP))
    bars = []
    for index, (day, close) in enumerate(zip(days, closes, strict=True)):
        previous = closes[index - 1] if index else close
        lower = (previous * Decimal("0.90")).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        upper = (previous * Decimal("1.10")).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        bars.append(SimpleNamespace(
            trade_date=day, symbol=BOND, security_type="etf", adjust_type="none",
            is_suspended=False,
            open=previous if index == 1 else close, close=close, limit_down=lower, limit_up=upper,
        ))
    market = Inputs(days, {BOND: bars}, [], 0, "synthetic")
    run = run_book(market, 0, len(days) - 1, "stress_limit", 15, 14)
    audit = stress_check(run, dict(zip(days, closes, strict=True)))
    verify_approved_orders(audit)
    if measure(run, len(days) - 1).max_drawdown <= RISK_LIMIT:
        raise ValueError("expected the blocked-exit counterexample to exceed the risk threshold")
    return {**asdict(measure(run, len(days) - 1)), **audit,
            "peak_equity": max(point.total_equity for point in run.equity_curve),
            "final_equity": run.final_equity, "peak_bond_price": max(closes),
            "final_bond_price": closes[-1]}


def replay(market: Inputs, next_open: date) -> dict:
    start, end = market.review_offset, len(market.days) - 1
    closes = {bar.trade_date: bar.close for bar in market.bars[BOND]}
    joined_closes = {(day, BOND): price for day, price in closes.items()}
    continuous = {}
    cohorts = {}
    for bps, delay in EXECUTION_CASES:
        label = f"{bps}bp_delay{delay}"
        continuous[label] = {}
        for book in BOOKS:
            run = run_book(market, start, end, book, bps, delay, next_open=next_open)
            audit = stress_check(run, closes)
            if book == "stress_limit":
                verify_approved_orders(audit)
            continuous[label][book] = {**book_summary(run, joined_closes, shocks=STRESS_CASES),
                                       **audit}
        cohorts[label] = rolling(market, closes, bps, delay)
    fresh = {}
    day = market.days[end]
    for bps in (15, 50):
        for book in BOOKS:
            run = run_book(market, end, end, book, bps, 0, next_open=next_open)
            if run.trades or len(run.equity_curve) != 1:
                raise ValueError("fresh order planning advanced beyond the observed close")
            audit = stress_check(run, closes)
            if book == "stress_limit":
                verify_approved_orders(audit)
            fresh[f"{book}_{bps}bp"] = {**audit, "orders": [asdict(item.order) for item in
                                                          run.closing_opening_orders[day]]}
    extra_session = run_window(
        market, end, end, BOND_TARGET, 15, 0, exit_cash_floor=1 - RISK_LIMIT,
        cash_stress_growth_factor=GROWTH * Decimal("1.10"), next_open_after_history=next_open,
    )
    fresh["stress_limit_with_one_extra_session"] = {
        "orders": [asdict(item.order) for item in extra_session.closing_opening_orders[day]],
    }
    return {"bond_snapshot_sha256": market.bond_sha256, "scheduled_open": next_open,
            "plan_close": day, "reference_close": closes[day], "continuous": continuous,
            "rolling": cohorts, "fresh": fresh, "prefix_checks": audit_prefixes(market),
            "blocked_exit_counterexample": blocked_exit_counterexample(closes[day])}


def main() -> None:
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        market = inputs(connection)
        cutoff = market.days[-1]
        next_days = WarmResearchReadRepository(connection).load_execution_calendar(
            symbols=[BOND], start_date=cutoff + timedelta(days=1),
            end_date=cutoff + timedelta(days=7),
        )[BOND]
    print(json.dumps(replay(market, next_days[0]), indent=2, default=str))


if __name__ == "__main__":
    main()
