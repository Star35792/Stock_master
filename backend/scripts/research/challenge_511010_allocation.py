"""Compare cash, equity and sovereign-bond ETF allocations on a shared calendar."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from statistics import median
from types import SimpleNamespace

import duckdb

from app.backtest import DailyEventBacktestEngine, TargetWeightSignal, build_fee_model
from app.backtest.cash_dividend import ResearchCashDividend
from app.backtest.engine import BacktestResult, ResearchOpeningOrderPolicy
from app.repositories.research_read import WarmResearchReadRepository
from app.services.backtest_snapshot import _build_market_snapshot
from scripts.ingest.collect_511010_research_market import (
    END,
    SESSIONS,
    SSE_SOURCE,
    START,
    SYMBOL as BOND,
)
from scripts.research.challenge_etf_entry_windows import (
    HORIZONS,
    INITIAL_CASH,
    LEGACY_REVIEW,
    REVIEW_INTERVAL,
    measure,
    read_market,
)
from scripts.research.challenge_etf_trend import ETF_TICK, SYMBOL as EQUITY, with_etf_limits

WEIGHTS = {
    "cash": {},
    "equity_10": {EQUITY: Decimal("0.10")},
    "bond_40": {BOND: Decimal("0.40")},
    "equity_10_bond_40": {EQUITY: Decimal("0.10"), BOND: Decimal("0.40")},
    "equity_10_bond_20": {EQUITY: Decimal("0.10"), BOND: Decimal("0.20")},
}
EXECUTION_CASES = ((15, 0), (50, 0), (50, 3))
BOND_SNAPSHOT_SHA = "d562a7c5174a1c2d84bd79f87978d60dc607758556b516b5d36ec765c0911f91"


@dataclass(frozen=True)
class JointShock:
    equity_loss: Decimal
    bond_loss: Decimal
    equity_rise: Decimal = Decimal(1)
    bond_rise: Decimal = Decimal(1)
    loses_receivables: bool = False


SHOCKS = {
    "equity_55_bond_10": JointShock(Decimal("0.55"), Decimal("0.10")),
    "equity_zero_bond_20": JointShock(Decimal(1), Decimal("0.20")),
    "equity_zero_bond_50": JointShock(Decimal(1), Decimal("0.50")),
    "both_zero": JointShock(Decimal(1), Decimal(1), loses_receivables=True),
    "equity_10_rises_then_zero_bond_20": JointShock(
        Decimal(1), Decimal("0.20"), equity_rise=Decimal("1.10") ** 10,
    ),
}


@dataclass(frozen=True)
class Inputs:
    days: list[date]
    bars: dict[str, list[SimpleNamespace]]
    dividends: list[ResearchCashDividend]
    review_offset: int
    bond_sha256: str


def inputs(connection: duckdb.DuckDBPyConnection) -> Inputs:
    equity = read_market(connection)
    repository = WarmResearchReadRepository(connection)
    key = {"symbols": [BOND], "start_date": START, "end_date": END}
    trade_days = repository.load_execution_calendar(**key)[BOND]
    bars = repository.list_daily_bars(**key, adjust_type="none", enrich_price_limits=False)
    action_rows = repository.list_corporate_actions(**key)
    if (
        len(trade_days) != SESSIONS or [bar.trade_date for bar in bars] != trade_days
        or any(bar.security_type != "etf" or bar.source_name != SSE_SOURCE for bar in bars)
        or len(action_rows) != 7
    ):
        raise ValueError("the verified 511010 market publication is incomplete")
    bond_dividends = []
    for action in action_rows:
        if (
            action.action_type != "cash_dividend" or action.source_name != SSE_SOURCE
            or not action.record_date < action.ex_date < action.payment_date
            or action.cash_dividend <= 0
        ):
            raise ValueError("inconsistent cash distribution in the 511010 publication")
        bond_dividends.append(ResearchCashDividend(
            BOND, action.record_date, action.ex_date, action.payment_date, action.cash_dividend,
        ))
    snapshot = _build_market_snapshot(**key, bars=bars, corporate_actions=action_rows,
                                      execution_calendar={BOND: trade_days})
    if snapshot["sha256"] != BOND_SNAPSHOT_SHA:
        raise ValueError("the frozen 511010 market snapshot has changed")
    offset = equity.days.index(START)
    if equity.days[offset:] != trade_days:
        raise ValueError("equity and treasury ETF sessions do not match")
    return Inputs(
        trade_days, {EQUITY: equity.bars[offset:], BOND: with_etf_limits(
            bars, {row.ex_date: row.cash_per_share for row in bond_dividends},
        )}, [*equity.dividends, *bond_dividends], LEGACY_REVIEW - offset, snapshot["sha256"],
    )


def run_window(
    market: Inputs, start: int, end: int, book: str | dict[str, Decimal], bps: int, delay: int,
    *, exit_cash_floor: Decimal | None = None, next_open_after_history: date | None = None,
    cash_stress_growth_factor: Decimal | None = None,
) -> BacktestResult:
    days = market.days[start:end + 1]
    targets = WEIGHTS[book] if isinstance(book, str) else book
    symbols = market.bars if exit_cash_floor is None else targets
    schedule = market.days[start:end + 2]
    if next_open_after_history is not None and end == len(market.days) - 1:
        if next_open_after_history <= days[-1]:
            raise ValueError("the next calendar opening must follow the last observed close")
        schedule.append(next_open_after_history)
    calendar = {symbol: schedule for symbol in symbols}
    signals = [TargetWeightSignal(day, symbol, weight) for day in days[::REVIEW_INTERVAL]
               for symbol, weight in targets.items()]
    fees = build_fee_model(
        fee_model_version="a_share_cost_v1", slippage_bps=Decimal(bps),
        sell_stamp_duty_rate=Decimal(0), transfer_fee_rate=Decimal(0), exchange_fee_rate=Decimal(0),
    )
    return DailyEventBacktestEngine(initial_cash=INITIAL_CASH, fee_model=fees).run(
        bars=[row for symbol in symbols for row in market.bars[symbol][start:end + 1]],
        signals=signals, execution_calendar=calendar,
        research_cash_dividends=[event for event in market.dividends
                                 if event.symbol in symbols and days[0] <= event.record_date
                                 and event.ex_date <= days[-1]],
        research_opening_orders=ResearchOpeningOrderPolicy(
            require_price_limits=True, price_tick=ETF_TICK, sell_open_delay=delay,
            cash_floor_peak_fraction=exit_cash_floor,
            exit_below_cash_floor=exit_cash_floor is not None,
            cash_stress_growth_factor=cash_stress_growth_factor,
        ),
        research_observed_through=days[-1],
    )


def portfolio_risk(
    result: BacktestResult, closes: dict[tuple[date, str], Decimal],
    *, shocks: dict[str, JointShock] = SHOCKS,
) -> dict:
    by_date = {(row.trade_date, row.symbol): row for row in result.positions}
    stress = dict.fromkeys(shocks, (Decimal(0), None, "held"))
    weights = {EQUITY: [], BOND: []}
    peak = INITIAL_CASH
    for point in result.equity_curve:
        equity, bond = [by_date.get((point.trade_date, symbol)) for symbol in weights]
        e_value = equity.market_value if equity else Decimal(0)
        b_value = bond.market_value if bond else Decimal(0)
        weights[EQUITY].append(e_value / point.total_equity)
        weights[BOND].append(b_value / point.total_equity)
        peak = max(peak, point.total_equity)
        states = [(point.cash, e_value, b_value, "held")]
        buys = [pending.order for pending in result.closing_opening_orders[point.trade_date]
                if pending.order.quantity_delta > 0]
        if buys:
            extra = {symbol: sum(order.quantity_delta * closes[point.trade_date, symbol]
                                 for order in buys if order.symbol == symbol) for symbol in weights}
            states.append((point.cash - sum(order.reserved_cash for order in buys),
                           e_value + extra[EQUITY], b_value + extra[BOND], "pending_buys_filled"))
        for cash, stock, debt, state in states:
            receivable = point.dividend_receivable
            for name, shock in shocks.items():
                stressed_value = cash + receivable + debt * shock.bond_rise
                stressed_value += stock * shock.equity_rise
                stressed_peak = max(peak, stressed_value)
                residual = cash + stock * (1 - shock.equity_loss) + debt * (1 - shock.bond_loss)
                if not shock.loses_receivables:
                    residual += receivable
                drop = 1 - residual / stressed_peak
                if drop > stress[name][0]:
                    stress[name] = (drop, point.trade_date, state)
    return {
        "max_etf_weight": {symbol: max(values) for symbol, values in weights.items()},
        "mean_etf_weight": {symbol: sum(values) / len(values)
                            for symbol, values in weights.items()},
        "stresses": stress,
    }


def book_summary(
    result: BacktestResult, closes: dict[tuple[date, str], Decimal],
    *, shocks: dict[str, JointShock] = SHOCKS,
) -> dict:
    risk = portfolio_risk(result, closes, shocks=shocks)
    return {
        **asdict(measure(result, len(result.equity_curve) - 1)),
        "final_equity": result.final_equity,
        "max_etf_weight": risk["max_etf_weight"],
        "mean_etf_weight": risk["mean_etf_weight"],
        "first_bond_fill_units": next((trade.quantity for trade in result.trades
                                      if trade.symbol == BOND and trade.side == "buy"), None),
        "fees_and_slippage": sum(trade.commission + abs(trade.fill_price - trade.reference_price)
                                * trade.quantity for trade in result.trades),
        "dividends_accrued": {
            symbol: sum(
                item.net for item in result.research_dividends if item.event.symbol == symbol
            )
            for symbol in (EQUITY, BOND)
        },
        "stresses": risk["stresses"],
    }


def replay(market: Inputs) -> dict:
    start, end = market.review_offset, len(market.days) - 1
    closes = {(row.trade_date, symbol): row.close for symbol, bars in market.bars.items()
              for row in bars}
    continuous = {}
    rolling = {}
    for bps, delay in EXECUTION_CASES:
        label = f"{bps}bp_delay{delay}"
        continuous[label] = {
            book: book_summary(run_window(market, start, end, book, bps, delay), closes)
            for book in WEIGHTS
        }
        records = {book: {horizon: [] for horizon in HORIZONS} for book in WEIGHTS}
        for anchor in range(start, end - min(HORIZONS) + 1, REVIEW_INTERVAL):
            complete = [horizon for horizon in HORIZONS if anchor + horizon <= end]
            for book in WEIGHTS:
                run = run_window(market, anchor, anchor + max(complete), book, bps, delay)
                for horizon in complete:
                    records[book][horizon].append(measure(run, horizon))
        rolling[label] = {book: {horizon: {
            "windows": len(rows), "losses": sum(row.net_return < 0 for row in rows),
            "median_return": median(row.net_return for row in rows),
            "worst_terminal": asdict(min(rows, key=lambda row: row.net_return)),
            "worst_drawdown": asdict(max(rows, key=lambda row: row.max_drawdown)),
        } for horizon, rows in series.items()} for book, series in records.items()}

    checks = 0
    cutoffs = sorted({*range(start + 240, end - 20, 240),
                      *(market.days.index(item.ex_date) for item in market.dividends
                        if market.days[start] < item.ex_date < market.days[end - 20])})
    for cutoff in cutoffs:
        anchor = max(start, start + ((cutoff - start - 240) // REVIEW_INTERVAL) * REVIEW_INTERVAL)
        for book in ("equity_10_bond_40", "equity_10_bond_20"):
            first = run_window(market, anchor, cutoff, book, 50, 3)
            extended = run_window(market, anchor, cutoff + 20, book, 50, 3)
            day = market.days[cutoff]
            if (
                first.equity_curve != extended.equity_curve[:len(first.equity_curve)]
                or first.positions != [row for row in extended.positions if row.trade_date <= day]
                or first.trades != [row for row in extended.trades if row.trade_date <= day]
                or first.execution_events != [row for row in extended.execution_events
                                              if row.trade_date <= day]
                or first.research_dividends != tuple(row for row in extended.research_dividends
                                                    if row.event.ex_date <= day)
                or first.frozen_opening_orders != tuple(
                    row for row in extended.frozen_opening_orders if row.signal_date <= day
                )
                or first.closing_opening_orders != {day_: rows for day_, rows
                                                     in extended.closing_opening_orders.items()
                                                     if day_ <= day}
            ):
                raise ValueError(f"future data changed the portfolio result through {day}")
            checks += 1
    return {"bond_snapshot_sha256": market.bond_sha256, "prefix_checks": checks,
            "continuous": continuous, "rolling": rolling}


def main() -> None:
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        market = inputs(connection)
    print(json.dumps(replay(market), default=str, indent=2))


if __name__ == "__main__":
    main()
