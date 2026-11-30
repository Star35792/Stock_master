"""Challenge a ring-fenced deposit and one-entry equity ETF allocation."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from types import SimpleNamespace

import duckdb

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal, build_fee_model
from app.backtest.engine import BacktestResult, ResearchOpeningOrderPolicy
from app.repositories.research_read import WarmResearchReadRepository
from scripts.research.challenge_deposit_benchmark import (
    RATE_SHA256,
    RateTable,
    deposit_metrics,
    load_rates,
    redeemable_curve,
    summarize_spreads,
)
from scripts.research.challenge_etf_entry_windows import (
    ETF_TICK,
    HORIZONS,
    INITIAL_CASH,
    LEGACY_REVIEW,
    REVIEW_INTERVAL,
    SOURCE_SHA,
    SYMBOL,
    Market,
    read_market,
)

TRADING_CASH = Decimal("10000")
DEPOSIT_PRINCIPAL = INITIAL_CASH - TRADING_CASH
LOSS_LIMIT = Decimal("0.30")
LOT = 100
CASES = (15, 50)
RISES = (0, 15, 20)
BOOKS = ("up_to_10000", "one_lot")


@dataclass(frozen=True)
class Stress:
    drawdown: Decimal
    day: date
    path: str


def run_sleeve(
    market: Market, start: int, end: int, *, book: str, bps: int, next_open: date | None = None,
    engine_type: type[DailyEventBacktestEngine] = DailyEventBacktestEngine,
    exit_on: date | None = None, sell_delay: int = 0,
) -> BacktestResult:
    days = market.days[start:end + 1]
    calendar = market.days[start:end + 2]
    if next_open is not None:
        if len(calendar) != len(days) or next_open <= days[-1]:
            raise ValueError("the proposed session must follow the last known session")
        calendar.append(next_open)
    if book not in BOOKS:
        raise ValueError(f"unknown research book: {book}")
    one_lot_weight = LOT * market.bars[start].close / TRADING_CASH
    weight = min(Decimal(1), one_lot_weight) if book == "one_lot" else Decimal(1)
    signals = [TargetWeightSignal(days[0], SYMBOL, weight)]
    if exit_on is not None:
        if exit_on <= days[0] or exit_on not in days:
            raise ValueError("the exit must use an observed close after the entry signal")
        signals.append(TargetWeightSignal(exit_on, SYMBOL, Decimal(0)))
    fees = build_fee_model(
        fee_model_version="a_share_cost_v1", slippage_bps=Decimal(bps),
        sell_stamp_duty_rate=Decimal(0), transfer_fee_rate=Decimal(0), exchange_fee_rate=Decimal(0),
    )
    return engine_type(initial_cash=TRADING_CASH, lot_size=LOT, fee_model=fees).run(
        bars=market.bars[start:end + 1], signals=signals,
        execution_calendar={SYMBOL: calendar}, research_observed_through=days[-1],
        research_opening_orders=ResearchOpeningOrderPolicy(
            require_price_limits=True, price_tick=ETF_TICK, sell_open_delay=sell_delay,
        ),
        research_cash_dividends=[event for event in market.dividends
                                 if days[0] <= event.record_date and event.ex_date <= days[-1]],
    )


def bank_values(
    days: list[date], rates: RateTable, *, include_early_interest: bool = True,
) -> list[Decimal]:
    # The benchmark's allocation values include the cash outside the deposit.
    return [value - TRADING_CASH for value in redeemable_curve(
        days, rates, 12, allocation=DEPOSIT_PRINCIPAL / INITIAL_CASH,
        include_early_interest=include_early_interest,
    )]


def hybrid_values(result: BacktestResult, days: list[date], bank: list[Decimal]) -> list[Decimal]:
    if result.initial_cash != TRADING_CASH or [p.trade_date for p in result.equity_curve] != days:
        raise ValueError("the ETF book does not match the ring-fenced starting cash or calendar")
    return [deposit + point.total_equity
            for point, deposit in zip(result.equity_curve, bank, strict=True)]


def challenge_stress(
    result: BacktestResult, bank: list[Decimal], bank_principal: list[Decimal],
) -> dict[int, Stress]:
    """After a rally and risky sleeve loss, keep matured deposit principal and settled cash."""
    peak = INITIAL_CASH
    growth = {n: Decimal("1.10") ** n for n in RISES}
    worst = {n: Stress(Decimal(0), result.equity_curve[0].trade_date, "held") for n in RISES}
    for point, deposit, vested in zip(result.equity_curve, bank, bank_principal, strict=True):
        peak = max(peak, deposit + point.total_equity)
        states = [(point.cash, point.market_value, "held")]
        for pending in result.closing_opening_orders.get(point.trade_date, ()):
            order = pending.order
            if order.quantity_delta > 0:
                if order.buy_price_ceiling is None or order.reserved_cash > point.cash:
                    raise ValueError("positive buy must be funded within the ETF book")
                states.append((point.cash - order.reserved_cash,
                               point.market_value + order.quantity_delta * order.buy_price_ceiling,
                               "pending_buy_filled_at_limit"))
        for cash, holding, path in states:
            for n, factor in growth.items():
                stressed_peak = max(peak, deposit + cash + holding * factor
                                    + point.dividend_receivable)
                drawdown = 1 - (vested + cash) / stressed_peak
                if drawdown > worst[n].drawdown:
                    worst[n] = Stress(drawdown, point.trade_date, path)
    return worst


def outcome(
    result: BacktestResult, days: list[date], bank: list[Decimal], bank_principal: list[Decimal],
    benchmark: list[Decimal],
) -> dict:
    wealth = deposit_metrics(hybrid_values(result, days, bank))
    stress = challenge_stress(result, bank, bank_principal)
    return {
        **wealth, "excess_over_full_deposit": wealth["terminal"] - benchmark[-1],
        "first_buy": asdict(result.trades[0]) if result.trades else None,
        "trade_count": len(result.trades),
        "paid_dividends": result.equity_curve[-1].cash - TRADING_CASH + sum(
            trade.quantity * trade.fill_price + trade.commission for trade in result.trades
        ),
        "stresses": {n: asdict(row) for n, row in stress.items()},
    }


def assert_prefix(market: Market, rates: RateTable, end: int, book: str) -> None:
    start, cutoff = LEGACY_REVIEW, market.days[end]
    prefix = run_sleeve(market, start, end, book=book, bps=50)
    later = run_sleeve(market, start, end + 20, book=book, bps=50)
    days = market.days[start:end + 1]
    later_days = market.days[start:end + 21]
    truncated = RateTable([quote for quote in rates.quotes if quote.effective < cutoff])
    later_benchmark = redeemable_curve(later_days, rates, 12)[:len(days)]
    principal = bank_values(days, truncated, include_early_interest=False)
    later_principal = bank_values(later_days, rates, include_early_interest=False)[:len(days)]
    if (
        prefix.equity_curve != later.equity_curve[:len(days)]
        or prefix.positions != [row for row in later.positions if row.trade_date <= cutoff]
        or prefix.trades != [row for row in later.trades if row.trade_date <= cutoff]
        or prefix.execution_events != [row for row in later.execution_events
                                       if row.trade_date <= cutoff]
        or prefix.research_dividends != tuple(row for row in later.research_dividends
                                              if row.event.ex_date <= cutoff)
        or prefix.frozen_opening_orders != later.frozen_opening_orders
        or prefix.closing_opening_orders != {day: rows for day, rows in
                                            later.closing_opening_orders.items() if day <= cutoff}
        or bank_values(days, truncated) != bank_values(later_days, rates)[:len(days)]
        or principal != later_principal
        or redeemable_curve(days, truncated, 12) != later_benchmark
    ):
        raise ValueError(f"subsequent rates or market evidence changed the prefix on {cutoff}")


def bounded_price_path_counterexample() -> dict:
    """Keep synthetic prices positive and round successive 10% moves inward to the tick."""
    price = Decimal("4.018")
    moves = [(Decimal("1.10"), ROUND_DOWN)] * 18 + [(Decimal("0.90"), ROUND_UP)] * 20
    closes = [price, price]
    for multiplier, rounding in moves:
        closes.append((closes[-1] * multiplier).quantize(ETF_TICK, rounding=rounding))
    days = [date(2026, 1, 1) + timedelta(days=index) for index in range(len(closes))]
    bars = []
    for i, (day, close) in enumerate(zip(days, closes, strict=True)):
        previous = closes[max(i - 1, 0)]
        bars.append(SimpleNamespace(
            trade_date=day, symbol=SYMBOL, security_type="etf", adjust_type="none",
            open=close, close=close, is_suspended=False,
            limit_up=(previous * Decimal("1.10")).quantize(ETF_TICK, rounding=ROUND_DOWN),
            limit_down=(previous * Decimal("0.90")).quantize(ETF_TICK, rounding=ROUND_UP),
        ))
    result = run_sleeve(Market(days, bars, []), 0, len(days) - 1, book="up_to_10000", bps=15)
    values = hybrid_values(result, days, [DEPOSIT_PRINCIPAL] * len(days))
    return {**deposit_metrics(values), "peak": max(values), "shares": result.trades[0].quantity,
            "peak_etf_close": max(closes), "terminal_etf_close": closes[-1]}


def compare(market: Market, rates: RateTable, next_open: date) -> dict:
    start, last = LEGACY_REVIEW, len(market.days) - 1
    days = market.days[start:]
    full_bank, benchmark = bank_values(days, rates), redeemable_curve(days, rates, 12)
    bank_principal = bank_values(days, rates, include_early_interest=False)
    continuous, rolling, fresh = {}, {}, {}
    for bps in CASES:
        continuous[bps], rolling[bps], fresh[bps] = {}, {}, {}
        for book in BOOKS:
            result = run_sleeve(market, start, last, book=book, bps=bps)
            continuous[bps][book] = outcome(result, days, full_bank, bank_principal, benchmark)
            first = run_sleeve(market, last, last, book=book, bps=bps, next_open=next_open)
            if first.trades or len(first.equity_curve) != 1:
                raise ValueError("fresh planning advanced through an unobserved date")
            fresh[bps][book] = {
                "plans": [asdict(order) for order in first.frozen_opening_orders],
                "stresses": {n: asdict(row) for n, row in challenge_stress(
                    first, [DEPOSIT_PRINCIPAL], [DEPOSIT_PRINCIPAL],
                ).items()},
            }
        for horizon in HORIZONS:
            outcomes = {book: [] for book in BOOKS}
            for anchor in range(start, last - horizon + 1, REVIEW_INTERVAL):
                end = anchor + horizon
                window = market.days[anchor:end + 1]
                bank_window = bank_values(window, rates)
                principal_window = bank_values(window, rates, include_early_interest=False)
                benchmark_window = redeemable_curve(window, rates, 12)
                for book in BOOKS:
                    result = run_sleeve(market, anchor, end, book=book, bps=bps)
                    outcomes[book].append(outcome(
                        result, window, bank_window, principal_window, benchmark_window,
                    ))
            rolling[bps][horizon] = {book: {
                **summarize_spreads([row["excess_over_full_deposit"] for row in rows]),
                "unfilled": sum(not row["trade_count"] for row in rows),
                "worst_drawdown": max(row["max_drawdown"] for row in rows),
                "stress_breach_windows": {n: sum(row["stresses"][n]["drawdown"] > LOSS_LIMIT
                                                 for row in rows) for n in RISES},
            } for book, rows in outcomes.items()}

    offsets = {day: i for i, day in enumerate(market.days)}
    samples = {start, start + 1, *range(start + 180, last - 20, 240),
               *(offsets[item.ex_date] for item in market.dividends)}
    cutoffs = sorted(end for end in samples if start <= end <= last - 20)
    for end in cutoffs:
        for book in BOOKS:
            assert_prefix(market, rates, end, book)
    return {
        "start": days[0], "end": days[-1], "next_open": next_open,
        "equity_snapshot_sha256": SOURCE_SHA, "rate_snapshot_sha256": RATE_SHA256,
        "full_deposit": deposit_metrics(benchmark), "continuous": continuous,
        "deposit_and_zero_interest_cash": deposit_metrics([v + TRADING_CASH for v in full_bank]),
        "rolling": rolling, "fresh": fresh, "prefix_checks": len(cutoffs) * len(BOOKS),
        "bounded_price_path_counterexample": bounded_price_path_counterexample(),
    }


def main() -> None:
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        market = read_market(connection)
        last = market.days[-1]
        future = WarmResearchReadRepository(connection).load_execution_calendar(
            symbols=[SYMBOL], start_date=last + timedelta(days=1),
            end_date=last + timedelta(days=7),
        )[SYMBOL]
    print(json.dumps(compare(market, load_rates(), future[0]), indent=2, default=str))


if __name__ == "__main__":
    main()
