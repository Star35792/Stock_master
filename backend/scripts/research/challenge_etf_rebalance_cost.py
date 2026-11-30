"""Challenge cost-gated 510300 rebalancing without changing the forward books."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import date, timedelta
from decimal import ROUND_CEILING, Decimal
from statistics import median
from types import SimpleNamespace

import duckdb

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal
from app.backtest.engine import BacktestResult, FrozenOpeningOrder
from app.repositories.research_read import WarmResearchReadRepository
from scripts.research.challenge_etf_cash_floor import (
    EXECUTION_CASES as CASH_FLOOR_EXECUTION_CASES,
    PHASES,
    UP_STEP,
    cash_only_drawdown,
)
from scripts.research.challenge_etf_entry_windows import (
    EXECUTION_CASES,
    FIRST_REVIEW,
    HORIZONS,
    INITIAL_CASH,
    LEGACY_REVIEW,
    REVIEW_INTERVAL,
    SOURCE_SHA,
    SYMBOL,
    WINDOW,
    Market,
    assert_prefix,
    measure,
    read_market,
    run_window,
    summarize,
)

MINIMUM_NOTIONAL = (Decimal(5) / Decimal("0.0015")).quantize(
    Decimal("0.01"), rounding=ROUND_CEILING,
)
RISE_SESSIONS = (10, 11, 14)
CONTINUOUS_EXECUTION_CASES = tuple(dict.fromkeys((*CASH_FLOOR_EXECUTION_CASES, *EXECUTION_CASES)))


class CostFilteredOpeningEngine(DailyEventBacktestEngine):
    """Apply the cutoff to the original frozen order using the signal close only."""

    filter_sales = True

    def _freeze_opening_order(
        self,
        signal: TargetWeightSignal,
        execution_date: date,
        close_bar: SimpleNamespace,
        equity: Decimal,
        held: int,
        cash: Decimal,
        *,
        price_tick: Decimal,
    ) -> FrozenOpeningOrder:
        order = super()._freeze_opening_order(
            signal, execution_date, close_bar, equity, held, cash, price_tick=price_tick,
        )
        if (
            held > 0 and signal.target_weight > 0 and order.quantity_delta
            and order.quantity_delta != -held
            and (self.filter_sales or order.quantity_delta > 0)
            and abs(order.quantity_delta) * close_bar.close < MINIMUM_NOTIONAL
        ):
            return replace(
                order, quantity_delta=0, buy_price_ceiling=None, reserved_cash=Decimal(0),
            )
        return order


class BuyCostFilteredOpeningEngine(CostFilteredOpeningEngine):
    filter_sales = False


BOOKS = {
    "fixed_10": ("fixed_10", DailyEventBacktestEngine),
    "hold_10": ("hold_10", DailyEventBacktestEngine),
    "cash_floor_exit": ("cash_floor_exit", DailyEventBacktestEngine),
    "filter_both": ("fixed_10", CostFilteredOpeningEngine),
    "filter_buys": ("fixed_10", BuyCostFilteredOpeningEngine),
}


def stress_with_pending_buy(
    result: BacktestResult, closes: dict[date, Decimal], rise_sessions: int,
) -> tuple[Decimal, date | None, str]:
    """Include both the no-fill path and a fully funded pending buy before the shock."""
    worst, anchor, _ = cash_only_drawdown(result.equity_curve, rise_sessions=rise_sessions)
    adverse_path = "unchanged_position"
    peak = INITIAL_CASH
    rise = UP_STEP ** rise_sessions
    for point in result.equity_curve:
        peak = max(peak, point.total_equity)
        buys = [
            pending.order for pending in result.closing_opening_orders.get(point.trade_date, ())
            if pending.order.quantity_delta > 0
        ]
        if not buys:
            continue
        cash = point.cash - sum(order.reserved_cash for order in buys)
        shares = sum(order.quantity_delta for order in buys)
        upper_peak = max(
            peak, cash + point.dividend_receivable
            + (point.market_value + shares * closes[point.trade_date]) * rise,
        )
        drawdown = 1 - cash / upper_peak
        if drawdown > worst:
            worst, anchor, adverse_path = drawdown, point.trade_date, "pending_buy_filled"
    return worst, anchor, adverse_path


def result_summary(result: BacktestResult, end: int, closes: dict[date, Decimal]) -> dict:
    return {
        **asdict(measure(result, end)),
        "final_equity": result.final_equity,
        "fees_and_slippage": sum(
            trade.commission + abs(trade.fill_price - trade.reference_price) * trade.quantity
            for trade in result.trades
        ),
        "max_weight": max(point.market_value / point.total_equity for point in result.equity_curve),
        "stress_without_pending": {
            n: cash_only_drawdown(result.equity_curve, rise_sessions=n)[:2] for n in RISE_SESSIONS
        },
        "stress_with_pending": {
            n: stress_with_pending_buy(result, closes, n) for n in RISE_SESSIONS
        },
    }


def continuous_challenge(market: Market, next_open: date) -> dict:
    end = len(market.days) - 1
    closes = {bar.trade_date: bar.close for bar in market.bars}
    starts = {"early": FIRST_REVIEW, **{str(phase): WINDOW - 1 + phase for phase in PHASES}}
    cases = {}
    for name, start in starts.items():
        for bps, delay in CONTINUOUS_EXECUTION_CASES:
            cases[f"{name}_{bps}bp_delay{delay}"] = {
                book: result_summary(
                    run_window(
                        market, start, end, rule, bps, delay, engine_type=engine,
                        next_open_after_history=next_open,
                    ),
                    end - start, closes,
                )
                for book, (rule, engine) in BOOKS.items()
            }
    return cases


def rolling_challenge(market: Market) -> dict:
    cases = {}
    for bps, delay in EXECUTION_CASES:
        books = {horizon: {book: [] for book in BOOKS} for horizon in HORIZONS}
        for start in range(FIRST_REVIEW, len(market.days) - min(HORIZONS), REVIEW_INTERVAL):
            available = len(market.days) - start - 1
            complete = [days for days in HORIZONS if days <= available]
            for book, (rule, engine) in BOOKS.items():
                result = run_window(
                    market, start, start + max(complete), rule, bps, delay, engine_type=engine,
                )
                for days in complete:
                    books[days][book].append(measure(result, days))
        cases[f"{bps}bp_delay{delay}"] = {
            days: {
                book: {
                    **summarize(rows, groups["hold_10"]),
                    "median_excess_over_fixed_10": median(
                        row.net_return - fixed.net_return
                        for row, fixed in zip(rows, groups["fixed_10"], strict=True)
                    ),
                    "median_trades": median(row.trades for row in rows),
                }
                for book, rows in groups.items()
            }
            for days, groups in books.items()
        }
    return cases


def replay(market: Market, next_open: date) -> dict:
    prefix_checks = 0
    for end in range(LEGACY_REVIEW, len(market.days) - 20, REVIEW_INTERVAL):
        start = max(FIRST_REVIEW, end - 12 * REVIEW_INTERVAL)
        for engine in (CostFilteredOpeningEngine, BuyCostFilteredOpeningEngine):
            assert_prefix(market, start, end, "fixed_10", 50, 3, engine_type=engine)
            prefix_checks += 1
    return {
        "market_sha256": SOURCE_SHA,
        "observed_through": market.days[-1],
        "next_calendar_open": next_open,
        "minimum_notional": MINIMUM_NOTIONAL,
        "prefix_checks": prefix_checks,
        "continuous": continuous_challenge(market, next_open),
        "rolling": rolling_challenge(market),
    }


def main() -> None:
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        market = read_market(connection)
        cutoff = market.days[-1]
        calendar = WarmResearchReadRepository(connection).load_execution_calendar(
            symbols=[SYMBOL], start_date=cutoff + timedelta(days=1),
            end_date=cutoff + timedelta(days=7),
        )
    print(json.dumps(replay(market, calendar[SYMBOL][0]), default=str, indent=2))


if __name__ == "__main__":
    main()
