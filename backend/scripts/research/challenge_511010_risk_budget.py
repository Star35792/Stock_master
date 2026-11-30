"""Challenge lower gross ETF exposure and a cash-buffered single-bond candidate."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import Decimal
from statistics import median

import duckdb

from app.backtest.engine import BacktestResult
from app.repositories.research_read import WarmResearchReadRepository
from scripts.research.challenge_511010_allocation import (
    BOND,
    EQUITY,
    EXECUTION_CASES,
    HORIZONS,
    REVIEW_INTERVAL,
    SHOCKS,
    WEIGHTS,
    Inputs,
    JointShock,
    book_summary,
    inputs,
    measure,
    portfolio_risk,
    run_window,
)
from scripts.research.challenge_etf_cash_floor import retained_fraction_for_rise

DURATION = Decimal("4.34")
RATE_MOVE = Decimal("0.02")
ETF_DISCOUNT = Decimal("0.03")
RATE_AND_DISCOUNT_LOSS = 1 - (1 - DURATION * RATE_MOVE) * (1 - ETF_DISCOUNT)
CASH_FLOOR = retained_fraction_for_rise(8)
RISK_WINDOWS = {
    "june_2013": (date(2013, 6, 1), date(2013, 6, 30)),
    "late_2016": (date(2016, 10, 21), date(2016, 12, 31)),
    "late_2022": (date(2022, 11, 1), date(2022, 12, 31)),
}
STRESS_CASES = {
    **SHOCKS,
    "rates_200bp_discount_3": JointShock(Decimal(0), RATE_AND_DISCOUNT_LOSS),
    "equity_55_rates_200bp_discount_3": JointShock(Decimal("0.55"), RATE_AND_DISCOUNT_LOSS),
    "equity_and_bond_rise_at_separate_rates_then_zero": JointShock(
        Decimal(1), Decimal(1), Decimal("1.10") ** 10, Decimal("1.01") ** 10,
        loses_receivables=True,
    ),
    **{
        f"both_rise_{sessions}_sessions_then_zero": JointShock(
            Decimal(1), Decimal(1), Decimal("1.10") ** sessions, Decimal("1.10") ** sessions,
            loses_receivables=True,
        )
        for sessions in (4, 8, 10, 11, 14)
    },
}


@dataclass(frozen=True)
class Book:
    weights: dict[str, Decimal]
    cash_floor: Decimal | None = None


BOOKS = {
    name: Book(WEIGHTS[name]) for name in ("cash", "equity_10", "bond_40", "equity_10_bond_20")
} | {
    "bond_20": Book({BOND: Decimal("0.20")}),
    "bond_20_cash_floor": Book({BOND: Decimal("0.20")}, CASH_FLOOR),
    "equity_5_bond_20": Book({EQUITY: Decimal("0.05"), BOND: Decimal("0.20")}),
}
LOWER_EXPOSURE = ("bond_20", "bond_20_cash_floor", "equity_5_bond_20")


def replay_book(
    market: Inputs, start: int, end: int, book: Book, bps: int, delay: int,
    *, next_open: date | None = None,
) -> BacktestResult:
    return run_window(
        market, start, end, book.weights, bps, delay, exit_cash_floor=book.cash_floor,
        next_open_after_history=next_open,
    )


def window_risk(result: BacktestResult, start: date, end: date) -> dict:
    previous = result.initial_cash
    peak = result.initial_cash
    local_peak = result.initial_cash
    starting_equity = None
    last_equity = None
    local_drop = Decimal(0)
    inherited_drop = Decimal(0)
    for point in result.equity_curve:
        if point.trade_date > end:
            break
        equity = point.total_equity
        peak = max(peak, equity)
        if point.trade_date < start:
            previous = equity
            continue
        if starting_equity is None:
            starting_equity = local_peak = previous
        local_peak = max(local_peak, equity)
        local_drop = max(local_drop, 1 - equity / local_peak)
        inherited_drop = max(inherited_drop, 1 - equity / peak)
        last_equity = equity
    if starting_equity is None or last_equity is None:
        raise ValueError("no observed close in the rate window")
    return {"period_return": last_equity / starting_equity - 1, "window_drawdown": local_drop,
            "drawdown_from_inception_peak": inherited_drop}


def collect_window_statistics(market: Inputs, bps: int, delay: int) -> dict:
    start, last = market.review_offset, len(market.days) - 1
    rows = {name: {horizon: [] for horizon in HORIZONS} for name in BOOKS}
    for anchor in range(start, last - min(HORIZONS) + 1, REVIEW_INTERVAL):
        horizons = [horizon for horizon in HORIZONS if anchor + horizon <= last]
        for name, book in BOOKS.items():
            result = replay_book(market, anchor, anchor + max(horizons), book, bps, delay)
            for horizon in horizons:
                rows[name][horizon].append(measure(result, horizon))
    return {
        name: {horizon: {
            "windows": len(series), "losses": sum(item.net_return < 0 for item in series),
            "median_return": median(item.net_return for item in series),
            "worst_return": asdict(min(series, key=lambda item: item.net_return)),
            "worst_drawdown": asdict(max(series, key=lambda item: item.max_drawdown)),
        } for horizon, series in book.items()}
        for name, book in rows.items()
    }


def prefix_checks(market: Inputs) -> int:
    checks = 0
    first, last = market.review_offset, len(market.days) - 1
    offsets = {day: index for index, day in enumerate(market.days)}
    cutoffs = {*range(first + 200, last - 20, 240),
               *(offsets[item.ex_date] for item in market.dividends if item.ex_date in offsets)}
    for cutoff in sorted(day for day in cutoffs if first < day <= last - 20):
        anchor = max(first, first + ((cutoff - first - 200) // REVIEW_INTERVAL) * REVIEW_INTERVAL)
        through = market.days[cutoff]
        for name in LOWER_EXPOSURE:
            book = BOOKS[name]
            prefix = replay_book(market, anchor, cutoff, book, 50, 3)
            full = replay_book(market, anchor, cutoff + 20, book, 50, 3)
            if (
                prefix.equity_curve != full.equity_curve[:len(prefix.equity_curve)]
                or prefix.positions != [row for row in full.positions if row.trade_date <= through]
                or prefix.trades != [row for row in full.trades if row.trade_date <= through]
                or prefix.execution_events != [row for row in full.execution_events
                                               if row.trade_date <= through]
                or prefix.research_dividends != tuple(row for row in full.research_dividends
                                                      if row.event.ex_date <= through)
                or prefix.cash_floor_exits != tuple(row for row in full.cash_floor_exits
                                                   if row.trigger_date <= through)
                or prefix.frozen_opening_orders != tuple(row for row in full.frozen_opening_orders
                                                         if row.signal_date <= through)
                or prefix.closing_opening_orders != {day: orders for day, orders
                                                      in full.closing_opening_orders.items()
                                                      if day <= through}
            ):
                raise ValueError(f"future data changed {name} through {through}")
            checks += 1
    return checks


def replay(market: Inputs, next_open: date) -> dict:
    start, end = market.review_offset, len(market.days) - 1
    closes = {(bar.trade_date, symbol): bar.close for symbol, daily in market.bars.items()
              for bar in daily}
    continuous = {}
    rolling = {}
    for bps, delay in EXECUTION_CASES:
        label = f"{bps}bp_delay{delay}"
        continuous[label] = {}
        for name, book in BOOKS.items():
            run = replay_book(market, start, end, book, bps, delay, next_open=next_open)
            continuous[label][name] = {
                **book_summary(run, closes, shocks=STRESS_CASES),
                "risk_exit_triggers": [item.trigger_date for item in run.cash_floor_exits],
                "rate_windows": {label: window_risk(run, *dates)
                                 for label, dates in RISK_WINDOWS.items()},
            }
        rolling[label] = collect_window_statistics(market, bps, delay)

    fresh = {}
    for name in LOWER_EXPOSURE:
        book = BOOKS[name]
        run = replay_book(market, end, end, book, 15, 0, next_open=next_open)
        if run.trades or len(run.equity_curve) != 1:
            raise ValueError("fresh order planning must stop at the last observed close")
        day = market.days[end]
        orders = [item.order for item in run.closing_opening_orders[day]]
        ten_day_rise = STRESS_CASES["both_rise_10_sessions_then_zero"].bond_rise
        peak_non_cash = ten_day_rise * sum(
            order.quantity_delta * closes[day, order.symbol] for order in orders
        )
        minimum_cash = max(Decimal("0.70") * run.initial_cash,
                           Decimal("0.70") / Decimal("0.30") * peak_non_cash)
        fresh[name] = {
            "order_date": market.days[end], "scheduled_open": next_open,
            "orders": [asdict(order) for order in orders],
            "volatile_peak_cash_debit_at_30_percent": run.initial_cash - minimum_cash,
            "stresses": portfolio_risk(run, closes, shocks=STRESS_CASES)["stresses"],
        }
    return {
        "bond_snapshot_sha256": market.bond_sha256, "cash_floor": CASH_FLOOR,
        "rate_discount_asset_loss": RATE_AND_DISCOUNT_LOSS, "prefix_checks": prefix_checks(market),
        "continuous": continuous, "rolling": rolling, "fresh_order_budget": fresh,
    }


def main() -> None:
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        market = inputs(connection)
        cutoff = market.days[-1]
        days = WarmResearchReadRepository(connection).load_execution_calendar(
            symbols=[BOND], start_date=cutoff + timedelta(days=1),
            end_date=cutoff + timedelta(days=7),
        )[BOND]
    print(json.dumps(replay(market, days[0]), default=str, indent=2))


if __name__ == "__main__":
    main()
