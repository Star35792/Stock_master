"""Challenge a cash-isolated equity ETF entry cap and a one-time downside exit."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import date, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from types import SimpleNamespace

import duckdb

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal
from app.backtest.engine import BacktestResult, CashStressBudget, FrozenOpeningOrder
from app.repositories.research_read import WarmResearchReadRepository
from scripts.research.challenge_deposit_benchmark import (
    RATE_SHA256,
    RateTable,
    deposit_metrics,
    load_rates,
    redeemable_curve,
    summarize_spreads,
)
from scripts.research.challenge_deposit_equity_sleeve import (
    DEPOSIT_PRINCIPAL,
    LOSS_LIMIT,
    RISES,
    bank_values,
    challenge_stress,
    hybrid_values,
    run_sleeve,
)
from scripts.research.challenge_etf_entry_windows import (
    ETF_TICK,
    EXECUTION_CASES,
    HORIZONS,
    INITIAL_CASH,
    LEGACY_REVIEW,
    REVIEW_INTERVAL,
    SOURCE_SHA,
    SYMBOL,
    Market,
    read_market,
)

UP = Decimal("1.10")
DOWN = Decimal("0.90")
RETAINED = 1 - LOSS_LIMIT
ENTRY_RISES = 20
EXIT_RISES = 15


class StressCappedEntryEngine(DailyEventBacktestEngine):
    """Only the first buy is size-limited. The deposit never funds an ETF fill."""

    def _freeze_opening_order(
        self, signal: TargetWeightSignal, execution_date: date, close_bar: SimpleNamespace,
        equity: Decimal, held: int, cash: Decimal, *, price_tick: Decimal,
        stress_budget: CashStressBudget | None = None,
    ) -> FrozenOpeningOrder:
        order = super()._freeze_opening_order(
            signal, execution_date, close_bar, equity, held, cash, price_tick=price_tick,
            stress_budget=stress_budget,
        )
        if order.quantity_delta <= 0:
            return order
        if held or equity != self.initial_cash or cash != self.initial_cash:
            raise ValueError("entry risk sizing only applies to fresh ring-fenced cash")
        ceiling = order.buy_price_ceiling
        assert ceiling is not None
        budget = CashStressBudget(
            DEPOSIT_PRINCIPAL + cash, INITIAL_CASH, Decimal(0), RETAINED, UP ** ENTRY_RISES,
        )
        for quantity in range(order.quantity_delta, 0, -self.lot_size):
            quote = self.fee_model.apply(
                reference_price=ceiling, quantity=quantity, side="buy", symbol=signal.symbol,
                security_type=close_bar.security_type, trade_date=execution_date,
            )
            reserved = quantity * quote.fill_price + quote.total_fee
            if budget.fits(reserved, quantity * ceiling):
                return replace(order, quantity_delta=quantity, reserved_cash=reserved)
        return replace(order, quantity_delta=0, buy_price_ceiling=None, reserved_cash=Decimal(0))


def first_exit(
    result: BacktestResult, bank: list[Decimal], vested: list[Decimal],
) -> date | None:
    """Find the first close whose held estate fails the stress. No suffix is consulted."""
    peak = INITIAL_CASH
    growth = UP ** EXIT_RISES
    for point, redeemable, principal in zip(result.equity_curve, bank, vested, strict=True):
        peak = max(peak, redeemable + point.total_equity)
        if point.market_value > 0:
            budget = CashStressBudget(
                principal + point.cash, peak,
                redeemable - principal + point.dividend_receivable, RETAINED, growth,
            )
            if not budget.fits(Decimal(0), point.market_value):
                return point.trade_date
    return None


def both_books(
    market: Market, start: int, end: int, bps: int, bank: list[Decimal], vested: list[Decimal],
    *, next_open: date | None = None, sell_delay: int = 0,
) -> tuple[BacktestResult, BacktestResult, date | None]:
    options = dict(book="up_to_10000", bps=bps, engine_type=StressCappedEntryEngine,
                   next_open=next_open)
    passive = run_sleeve(market, start, end, **options)
    trigger = first_exit(passive, bank, vested)
    if trigger is None:
        return passive, passive, None
    # The passive and exit books have identical histories through the trigger close.
    active = run_sleeve(market, start, end, **options, exit_on=trigger, sell_delay=sell_delay)
    length = market.days.index(trigger, start, end + 1) - start + 1
    active_dividends = tuple(row for row in active.research_dividends
                            if row.event.ex_date <= trigger)
    passive_dividends = tuple(row for row in passive.research_dividends
                             if row.event.ex_date <= trigger)
    if (
        active.equity_curve[:length] != passive.equity_curve[:length]
        or active.frozen_opening_orders[:1] != passive.frozen_opening_orders
        or [trade for trade in active.trades if trade.trade_date <= trigger] != passive.trades
        or active_dividends != passive_dividends
    ):
        raise ValueError("the exit replay changed the portfolio before the first exit order")
    return passive, active, trigger


def metrics(
    result: BacktestResult, days: list[date], bank: list[Decimal], vested: list[Decimal],
    benchmark: Decimal, *, trigger: date | None = None,
) -> dict:
    stats = deposit_metrics(hybrid_values(result, days, bank))
    fills = [trade.trade_date for trade in result.trades if trade.side == "sell"]
    blocked = [event.trade_date for event in result.execution_events if event.side == "sell"]
    return {
        **stats, "deposit_spread": stats["terminal"] - benchmark,
        "buy_quantity": sum(trade.quantity for trade in result.trades if trade.side == "buy"),
        "trigger": trigger, "exit_fill": fills[0] if fills else None,
        "blocked_count": len(blocked), "first_blocked": blocked[0] if blocked else None,
        "holding_at_end": result.equity_curve[-1].market_value > 0,
        "stresses": {n: asdict(stress) for n, stress in
                     challenge_stress(result, bank, vested).items()},
    }


def bank_bases(days: list[date], rates: RateTable) -> tuple[list[Decimal], list[Decimal]]:
    return bank_values(days, rates), bank_values(days, rates, include_early_interest=False)


def check_prefix(market: Market, rates: RateTable, start: int, end: int, extension: int) -> None:
    day = market.days[end]
    short_days = market.days[start:end + 1]
    extended_days = market.days[start:extension + 1]
    truncated = RateTable([quote for quote in rates.quotes if quote.effective < day])
    short_bases = bank_bases(short_days, truncated)
    long_bases = bank_bases(extended_days, rates)
    _, short, short_trigger = both_books(market, start, end, 50, *short_bases, sell_delay=3)
    _, later, later_trigger = both_books(market, start, extension, 50, *long_bases, sell_delay=3)
    if (
        short_trigger != (later_trigger if later_trigger and later_trigger <= day else None)
        or short.equity_curve != later.equity_curve[:len(short_days)]
        or short.positions != [x for x in later.positions if x.trade_date <= day]
        or short.trades != [x for x in later.trades if x.trade_date <= day]
        or short.execution_events != [x for x in later.execution_events if x.trade_date <= day]
        or short.research_dividends != tuple(x for x in later.research_dividends
                                             if x.event.ex_date <= day)
        or short.frozen_opening_orders != tuple(x for x in later.frozen_opening_orders
                                                if x.signal_date <= day)
        or short.closing_opening_orders != {d: orders for d, orders in
                                            later.closing_opening_orders.items() if d <= day}
        or short_bases != tuple(values[:len(short_days)] for values in long_bases)
    ):
        raise ValueError(f"later data changed the equity exit result through {day}")


def synthetic_market(rises: int, falls: int, *, blocked_opens: bool) -> Market:
    price = Decimal("4.018")
    moves = [(UP, ROUND_DOWN)] * rises + [(DOWN, ROUND_UP)] * falls
    closes = [price, price]
    for factor, rounding in moves:
        closes.append((closes[-1] * factor).quantize(ETF_TICK, rounding=rounding))
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(len(closes))]
    bars = []
    for i, (day, close) in enumerate(zip(days, closes, strict=True)):
        previous = closes[max(i - 1, 0)]
        lower = (previous * DOWN).quantize(ETF_TICK, rounding=ROUND_UP)
        upper = (previous * UP).quantize(ETF_TICK, rounding=ROUND_DOWN)
        bars.append(SimpleNamespace(
            trade_date=day, symbol=SYMBOL, security_type="etf", adjust_type="none",
            open=lower if blocked_opens and i > 1 else previous, close=close,
            is_suspended=False, limit_up=upper, limit_down=lower,
        ))
    return Market(days, bars, [])


def counterexamples() -> dict:
    rows = {}
    cases = ((24, 20, False, 0), (24, 20, False, 3), (18, 20, True, 0), (24, 20, True, 0))
    for rises, falls, blocked, delay in cases:
        market = synthetic_market(rises, falls, blocked_opens=blocked)
        days = market.days
        bank = [DEPOSIT_PRINCIPAL] * len(days)
        _, active, trigger = both_books(market, 0, len(days) - 1, 15, bank, bank, sell_delay=delay)
        opens = "blocked" if blocked else f"delay_{delay}"
        rows[f"{rises}_up_{falls}_down_open_{opens}"] = {
            **metrics(active, days, bank, bank, INITIAL_CASH, trigger=trigger),
            "peak_etf": max(bar.close for bar in market.bars),
            "terminal_etf": market.bars[-1].close,
        }
    return rows


def replay(market: Market, rates: RateTable, next_open: date) -> dict:
    start, last = LEGACY_REVIEW, len(market.days) - 1
    days = market.days[start:]
    bank, vested = bank_bases(days, rates)
    benchmark = redeemable_curve(days, rates, 12)[-1]
    continuous, rolling, fresh = {}, {}, {}
    audit_starts = {(start, start), (start, start + 1)}
    for bps, delay in EXECUTION_CASES:
        label = f"{bps}bp_delay{delay}"
        passive, exit_book, trigger = both_books(market, start, last, bps, bank, vested,
                                                 sell_delay=delay)
        continuous[label] = {
            "capped_hold": metrics(passive, days, bank, vested, benchmark),
            "risk_exit": metrics(exit_book, days, bank, vested, benchmark, trigger=trigger),
        }
        fresh_run, _, _ = both_books(
            market, last, last, bps, [DEPOSIT_PRINCIPAL], [DEPOSIT_PRINCIPAL], next_open=next_open,
        )
        if fresh_run.trades or len(fresh_run.equity_curve) != 1:
            raise ValueError("fresh snapshot unexpectedly contains a future valuation or fill")
        fresh[label] = {
            "orders": [asdict(order) for order in fresh_run.frozen_opening_orders],
            "stress": asdict(challenge_stress(
                fresh_run, [DEPOSIT_PRINCIPAL], [DEPOSIT_PRINCIPAL],
            )[ENTRY_RISES]),
        }
        rolling[label] = {}
        for horizon in HORIZONS:
            books = {"capped_hold": [], "risk_exit": []}
            for anchor in range(start, last - horizon + 1, REVIEW_INTERVAL):
                through = anchor + horizon
                window = market.days[anchor:through + 1]
                bank_window, vested_window = bank_bases(window, rates)
                terminal_deposit = redeemable_curve(window, rates, 12)[-1]
                hold, active, signal = both_books(
                    market, anchor, through, bps, bank_window, vested_window, sell_delay=delay,
                )
                for key, result in (("capped_hold", hold), ("risk_exit", active)):
                    books[key].append(metrics(
                        result, window, bank_window, vested_window, terminal_deposit,
                        trigger=signal if key == "risk_exit" else None,
                    ))
                if signal is not None and anchor % 120 == start % 120:
                    index = market.days.index(signal, anchor, through + 1)
                    audit_starts.update((anchor, end) for end in (index - 1, index, index + 1))
            rolling[label][horizon] = {name: {
                **summarize_spreads([row["deposit_spread"] for row in rows]),
                "worst_drawdown": max(row["max_drawdown"] for row in rows),
                "triggers": sum(row["trigger"] is not None for row in rows),
                "blocked_openings": sum(row["blocked_count"] for row in rows),
                "sell_fills": sum(row["exit_fill"] is not None for row in rows),
                "pending_exits": sum(row["trigger"] is not None and row["exit_fill"] is None
                                     for row in rows),
                "stress_breach_windows": {n: sum(row["stresses"][n]["drawdown"] > LOSS_LIMIT
                                                 for row in rows) for n in RISES},
            } for name, rows in books.items()}
    offsets = {day: i for i, day in enumerate(market.days)}
    audit_starts.update((start, offsets[d]) for event in market.dividends
                        for d in (event.ex_date, event.payment_date) if d in offsets)
    checks = sorted((anchor, end) for anchor, end in audit_starts if anchor <= end <= last - 20)
    for anchor, end in checks:
        check_prefix(market, rates, anchor, end, end + 20)
    return {
        "start": days[0], "through": days[-1], "next_open": next_open,
        "equity_snapshot_sha256": SOURCE_SHA, "rate_snapshot_sha256": RATE_SHA256,
        "terminal_deposit": benchmark, "continuous": continuous, "rolling": rolling,
        "fresh": fresh, "counterexamples": counterexamples(), "prefix_checks": len(checks),
    }


def main() -> None:
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        market = read_market(connection)
        last = market.days[-1]
        next_days = WarmResearchReadRepository(connection).load_execution_calendar(
            symbols=[SYMBOL], start_date=last + timedelta(days=1),
            end_date=last + timedelta(days=7),
        )[SYMBOL]
    print(json.dumps(replay(market, load_rates(), next_days[0]), default=str, indent=2))


if __name__ == "__main__":
    main()
