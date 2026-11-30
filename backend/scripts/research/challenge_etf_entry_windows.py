"""Replay the registered 510300 rules from every complete entry window."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from statistics import median
from types import SimpleNamespace

import duckdb

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal, build_fee_model
from app.backtest.cash_dividend import ResearchCashDividend
from app.backtest.engine import BacktestResult, ResearchOpeningOrderPolicy
from app.backtest.performance import BacktestPerformanceAnalyzer
from app.repositories.research_read import WarmResearchReadRepository
from app.services.backtest_snapshot import _build_market_snapshot
from scripts.research.challenge_etf_cash_floor import SOURCE_SHA, retained_fraction_for_rise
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
    with_etf_limits,
)

LEGACY_REVIEW = WINDOW - 1 + EARLY_PHASE
FIRST_REVIEW = LEGACY_REVIEW % REVIEW_INTERVAL
HORIZONS = (252, 756)
EXECUTION_CASES = ((15, 0), (50, 0), (50, 3))
RULES = ("fixed_10", "cash_floor_exit", "hold_10", "cash")


@dataclass(frozen=True)
class Market:
    days: list[date]
    bars: list[SimpleNamespace]
    dividends: list[ResearchCashDividend]


@dataclass(frozen=True)
class EntryOutcome:
    review: date
    through: date
    net_return: Decimal
    max_drawdown: Decimal
    trades: int


def read_market(connection: duckdb.DuckDBPyConnection) -> Market:
    repository = WarmResearchReadRepository(connection)
    keys = {"symbols": [SYMBOL], "start_date": EARLY_START, "end_date": END}
    bars = repository.list_daily_bars(**keys, adjust_type="none", enrich_price_limits=False)
    calendar = repository.load_execution_calendar(**keys)
    actions = repository.list_corporate_actions(**keys)
    snapshot = _build_market_snapshot(
        **keys, bars=bars, corporate_actions=actions, execution_calendar=calendar,
    )
    days = calendar[SYMBOL]
    if snapshot["sha256"] != SOURCE_SHA or [bar.trade_date for bar in bars] != days:
        raise ValueError("entry-window comparison requires the complete reviewed market history")
    dividends = etf_dividends(actions, expected_count=14)
    prepared = with_etf_limits(bars, {item.ex_date: item.cash_per_share for item in dividends})
    return Market(days, prepared, dividends)


def run_window(
    market: Market, start: int, end: int, rule: str, bps: int, sell_delay: int,
    *, engine_type: type[DailyEventBacktestEngine] = DailyEventBacktestEngine,
    next_open_after_history: date | None = None,
) -> BacktestResult:
    first_date, cutoff = market.days[start], market.days[end]
    reviews = range(start, end + 1, REVIEW_INTERVAL)
    if rule == "hold_10":
        reviews = range(start, start + 1)
    elif rule == "cash":
        reviews = range(0)
    cash_floor = rule == "cash_floor_exit"
    weight = RESERVE_WEIGHT if cash_floor else Decimal("0.10")
    signals = [TargetWeightSignal(market.days[offset], SYMBOL, weight) for offset in reviews]
    dividends = [
        event for event in market.dividends
        if first_date <= event.record_date and event.ex_date <= cutoff
    ]
    policy = ResearchOpeningOrderPolicy(
        require_price_limits=True, price_tick=ETF_TICK,
        cash_floor_peak_fraction=retained_fraction_for_rise(14) if cash_floor else None,
        exit_below_cash_floor=cash_floor, sell_open_delay=sell_delay,
    )
    fees = build_fee_model(
        fee_model_version="a_share_cost_v1", slippage_bps=Decimal(bps),
        sell_stamp_duty_rate=Decimal(0), transfer_fee_rate=Decimal(0), exchange_fee_rate=Decimal(0),
    )
    execution_days = market.days[start:end + 2]
    if next_open_after_history is not None and end == len(market.days) - 1:
        if next_open_after_history <= cutoff:
            raise ValueError("the next open must follow the final observed close")
        execution_days.append(next_open_after_history)
    return engine_type(initial_cash=INITIAL_CASH, fee_model=fees).run(
        bars=market.bars[start:end + 1], signals=signals,
        execution_calendar={SYMBOL: execution_days},
        research_cash_dividends=dividends, research_opening_orders=policy,
        research_observed_through=cutoff,
    )


def measure(result: BacktestResult, horizon: int) -> EntryOutcome:
    curve = result.equity_curve[:horizon + 1]
    if len(curve) != horizon + 1 or curve[0].total_equity != INITIAL_CASH:
        raise ValueError("entry window must start in cash and contain every requested close")
    analyzer = BacktestPerformanceAnalyzer()
    metrics = analyzer.analyze_equity(
        initial_cash=INITIAL_CASH, equities=[point.total_equity for point in curve[1:]],
    )
    end = curve[-1].trade_date
    return EntryOutcome(
        curve[0].trade_date, end, metrics.total_return, -metrics.maximum_drawdown,
        sum(trade.trade_date <= end for trade in result.trades),
    )


def summarize(outcomes: list[EntryOutcome], passive: list[EntryOutcome]) -> dict:
    pairs = list(zip(outcomes, passive, strict=True))
    if any((a.review, a.through) != (b.review, b.through) for a, b in pairs):
        raise ValueError("entry-window comparisons must use identical review and cutoff dates")
    return {
        "windows": len(outcomes),
        "negative": sum(row.net_return < 0 for row in outcomes),
        "positive": sum(row.net_return > 0 for row in outcomes),
        "zero": sum(row.net_return == 0 for row in outcomes),
        "no_trade": sum(not row.trades for row in outcomes),
        "beats_hold_10": sum(a.net_return > b.net_return for a, b in pairs),
        "median_return": median(row.net_return for row in outcomes),
        "median_excess_over_hold_10": median(a.net_return - b.net_return for a, b in pairs),
        "worst_terminal": asdict(min(outcomes, key=lambda row: row.net_return)),
        "best_terminal": asdict(max(outcomes, key=lambda row: row.net_return)),
        "worst_drawdown": asdict(max(outcomes, key=lambda row: row.max_drawdown)),
    }


def continuous(market: Market, start: int, rule: str, bps: int) -> dict:
    end = len(market.days) - 1
    run = run_window(market, start, end, rule, bps, 0)
    previous = INITIAL_CASH
    year_ends = {}
    for point in run.equity_curve:
        year_ends[point.trade_date.year] = point.total_equity
    yearly_pnl = {}
    for year, equity in year_ends.items():
        yearly_pnl[year] = equity - previous
        previous = equity
    return {
        **asdict(measure(run, end - start)),
        "final_equity": previous,
        "yearly_pnl": yearly_pnl,
        "fees_and_slippage": sum(
            trade.commission + abs(trade.fill_price - trade.reference_price) * trade.quantity
            for trade in run.trades
        ),
    }


def assert_prefix(
    market: Market, start: int, end: int, rule: str, bps: int, delay: int,
    *, engine_type: type[DailyEventBacktestEngine] = DailyEventBacktestEngine,
) -> None:
    later = run_window(market, start, end + 20, rule, bps, delay, engine_type=engine_type)
    prefix = run_window(market, start, end, rule, bps, delay, engine_type=engine_type)
    cutoff = market.days[end]
    if (
        later.equity_curve[:end - start + 1] != prefix.equity_curve
        or [item for item in later.trades if item.trade_date <= cutoff] != prefix.trades
        or [item for item in later.positions if item.trade_date <= cutoff] != prefix.positions
        or tuple(item for item in later.research_dividends if item.event.ex_date <= cutoff)
        != prefix.research_dividends
        or [item for item in later.execution_events if item.trade_date <= cutoff]
        != prefix.execution_events
        or tuple(item for item in later.cash_floor_exits if item.trigger_date <= cutoff)
        != prefix.cash_floor_exits
        or tuple(item for item in later.frozen_opening_orders if item.signal_date <= cutoff)
        != prefix.frozen_opening_orders
        or {day: orders for day, orders in later.closing_opening_orders.items() if day <= cutoff}
        != prefix.closing_opening_orders
    ):
        raise ValueError(f"later market data changed the {rule} result through {cutoff}")


def replay(market: Market) -> dict:
    rows = {}
    for bps, delay in EXECUTION_CASES:
        books = {horizon: defaultdict(list) for horizon in HORIZONS}
        for start in range(FIRST_REVIEW, len(market.days) - min(HORIZONS), REVIEW_INTERVAL):
            available = len(market.days) - start - 1
            complete = [days for days in HORIZONS if days <= available]
            for rule in RULES:
                run = run_window(market, start, start + max(complete), rule, bps, delay)
                for horizon in complete:
                    books[horizon][rule].append(measure(run, horizon))
        rows[f"{bps}bp_delay{delay}"] = {
            horizon: {rule: summarize(by_rule[rule], by_rule["hold_10"]) for rule in RULES}
            for horizon, by_rule in books.items()
        }

    # Exercise both regular reviews and ex-dates. Each short replay sees only its next calendar day.
    offsets = {day: index for index, day in enumerate(market.days)}
    cutoffs = set(range(LEGACY_REVIEW + REVIEW_INTERVAL, len(market.days) - 20, 260))
    cutoffs.update(offsets[item.ex_date] for item in market.dividends)
    cutoffs = sorted(day for day in cutoffs if FIRST_REVIEW < day < len(market.days) - 20)
    for end in cutoffs:
        start = max(FIRST_REVIEW, end - 260 - (end - FIRST_REVIEW) % REVIEW_INTERVAL)
        for rule in RULES:
            assert_prefix(market, start, end, rule, 50, 3)

    return {
        "source_sha256": SOURCE_SHA,
        "observed_through": market.days[-1],
        "prefix_checks": len(cutoffs) * len(RULES),
        "continuous": {
            "legacy_start_2bp": {
                rule: continuous(market, LEGACY_REVIEW, rule, 2) for rule in RULES
            },
            "legacy_start_15bp": {
                rule: continuous(market, LEGACY_REVIEW, rule, 15) for rule in RULES
            },
            "early_start_15bp": {
                rule: continuous(market, FIRST_REVIEW, rule, 15) for rule in RULES
            },
        },
        "entry_windows": rows,
    }


def main() -> None:
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        market = read_market(connection)
    print(json.dumps(replay(market), default=str, indent=2))


if __name__ == "__main__":
    main()
