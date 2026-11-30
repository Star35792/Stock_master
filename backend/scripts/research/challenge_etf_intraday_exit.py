"""Measure intraday drawdown and the first executable open after blocked exits."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
from decimal import ROUND_CEILING, Decimal, localcontext
from types import SimpleNamespace

import duckdb

from app.backtest import build_fee_model
from app.backtest.engine import BacktestResult
from app.backtest.fees import FeeModel
from scripts.research.challenge_deposit_benchmark import RATE_SHA256, RateTable, load_rates
from scripts.research.challenge_deposit_equity_exit import bank_bases, both_books
from scripts.research.challenge_deposit_equity_sleeve import DEPOSIT_PRINCIPAL, LOSS_LIMIT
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
from scripts.research.challenge_etf_exit_liquidity import (
    DOWN,
    HALF_TICK,
    MAX_OPENS,
    UP,
    HeldState,
    fresh_witness,
    make_price_path,
    rounded,
    state_at,
)

EXECUTION_CASES = ((15, 0), (50, 3))
REFUSALS = (0, 3, 10, 30)


@dataclass(frozen=True)
class Mark:
    day: date
    event: str
    equity: Decimal


@dataclass(frozen=True)
class Drawdown:
    value: Decimal
    peak: Mark
    trough: Mark


def drawdown(marks: list[Mark]) -> Drawdown:
    peak = marks[0]
    worst = Drawdown(Decimal(0), peak, peak)
    for mark in marks:
        if mark.equity > peak.equity:
            peak = mark
        drop = 1 - mark.equity / peak.equity
        if drop > worst.value:
            worst = Drawdown(drop, peak, mark)
    return worst


def observed_paths(
    result: BacktestResult, bars: list[SimpleNamespace], bank: list[Decimal],
) -> tuple[list[Mark], list[Mark], list[Mark]]:
    """Generate close marks and the two extreme paths allowed by the observed OHLC."""
    starting_mark = Mark(bars[0].trade_date, "initial", INITIAL_CASH)
    closes, low_first, high_first = [starting_mark], [starting_mark], [starting_mark]
    trades = {trade.trade_date: trade for trade in result.trades}
    if len(trades) != len(result.trades):
        raise ValueError("expected at most one opening fill per session in the equity sleeve")
    held = 0
    for point, bar, deposit in zip(result.equity_curve, bars, bank, strict=True):
        day = bar.trade_date
        if point.trade_date != day:
            raise ValueError("the equity snapshots and price bars must share the same calendar")
        remainder = deposit + point.cash + point.dividend_receivable
        trade = trades.get(day)
        open_marks = []
        if trade is not None:
            if trade.symbol != SYMBOL or trade.reference_price != bar.open:
                raise ValueError("intraday audit requires the observed opening reference")
            delta = trade.quantity if trade.side == "buy" else -trade.quantity
            # Payment just moves value between booked receivable and cash. Undo only the fill.
            before = remainder + delta * trade.fill_price + trade.commission + held * bar.open
            open_marks.append(Mark(day, "before_open_fill", before))
            held += delta
        if held < 0 or held * bar.close != point.market_value:
            raise ValueError("intraday share count does not match the closing account")
        open_marks.append(Mark(day, "after_open_fill" if trade else "open",
                               remainder + held * bar.open))
        close = Mark(day, "close", deposit + point.total_equity)
        closes.append(close)
        low_first.extend(open_marks)
        high_first.extend(open_marks)
        if held:
            if not 0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high:
                raise ValueError(f"incomplete or inconsistent held-price evidence on {day}")
            low = Mark(day, "intraday_low", remainder + held * bar.low)
            high = Mark(day, "intraday_high", remainder + held * bar.high)
            low_first.extend((low, high))
            high_first.extend((high, low))
        low_first.append(close)
        high_first.append(close)
    return closes, low_first, high_first


def audit_paths(paths: tuple[list[Mark], list[Mark], list[Mark]]) -> dict[str, Drawdown]:
    marks = dict(zip(("close", "low_before_high", "high_before_low"), paths, strict=True))
    return {name: drawdown(curve) for name, curve in marks.items()}


def exit_fees(bps: int) -> FeeModel:
    return build_fee_model(
        fee_model_version="a_share_cost_v1", slippage_bps=Decimal(bps),
        sell_stamp_duty_rate=Decimal(0), transfer_fee_rate=Decimal(0), exchange_fee_rate=Decimal(0),
    )


def sale_drawdown_ceiling(state: HeldState, refused: int, bps: int) -> Decimal:
    """Bound drawdown if the full pending position fills at the next open after `refused`."""
    if refused < 0:
        raise ValueError("expected a nonnegative number of refused openings")
    with localcontext() as context:
        context.prec = 256
        highs = [state.price]
        for _ in range(refused + 1):
            highs.append(UP * highs[-1] + HALF_TICK)
        down = [Decimal(1)]
        for _ in range(refused + 1):
            down.append(DOWN * down[-1])
        offset = HALF_TICK / (1 - DOWN)
        recorded_trough = max(ETF_TICK, down[-1] * (state.price + offset) - offset)
        upper = max(Decimal(0), 1 - state.wealth_at(recorded_trough) / state.previous_peak)
        for peak_day in range(1, refused + 1):
            prior = highs[peak_day - 1]
            # The peak day can trade from its own upper band to its lower band before closing.
            trough = max(ETF_TICK, down[refused - peak_day + 2] * (prior + offset) - offset)
            upper = max(upper, 1 - state.wealth_at(trough) / state.wealth_at(highs[peak_day]))

        # An executed fill must be inside the band. Bound explicit costs using the highest open.
        quote = exit_fees(bps).apply(
            reference_price=highs[-1], quantity=state.quantity, side="sell",
            symbol=SYMBOL, security_type="etf",
        )
        fee_impact = quote.total_fee / state.previous_peak
        # The executable open may itself set a new high just before the fill.
        opening_slippage = state.quantity * (highs[-1] - quote.fill_price) / state.previous_peak
        return (max(upper, opening_slippage) + fee_impact).quantize(
            Decimal("0.000000000001"), rounding=ROUND_CEILING,
        )


def sale_path_tail(
    trigger: date, state: HeldState, refused: int, peak_day: int, bps: int,
    *, cash_ex: dict[int, Decimal] | None = None,
) -> list[SimpleNamespace]:
    bars = []
    price = state.price
    distributions = cash_ex or {}
    for i in range(1, refused + 2):
        reference = price - distributions.get(i, Decimal(0))
        if reference <= 0:
            raise ValueError("the dividend must leave a positive ex-date price reference")
        lower, upper = rounded(reference, DOWN), rounded(reference, UP)
        day = trigger + timedelta(days=i)
        if i <= refused:
            open_ = lower
            high = upper if i <= peak_day else lower
            close = upper if i < peak_day else lower
        else:
            # First quote that is above limit-down and admits the modeled slipped fill.
            fill_fraction = 1 - Decimal(bps) / 10000
            open_ = max(lower + ETF_TICK, (lower / fill_fraction).quantize(
                ETF_TICK, rounding=ROUND_CEILING,
            ))
            if open_ > upper:
                raise ValueError("the proposed opening cannot admit a sale inside the price band")
            high = close = open_
        bars.append(SimpleNamespace(
            trade_date=day, symbol=SYMBOL, security_type="etf", adjust_type="none",
            open=open_, high=high, low=min(open_, close), close=close,
            is_suspended=False, limit_down=lower, limit_up=upper,
        ))
        price = close
    return bars


def fresh_sale_witness(price: Decimal, reference: dict) -> dict:
    state = HeldState(**reference["trigger_state"])
    lower = next((n for n in range(MAX_OPENS + 1)
                  if sale_drawdown_ceiling(state, n, 15) > LOSS_LIMIT), None)
    if lower is None:
        raise ValueError("the outer price band stays inside the threshold throughout the search")
    prefix = make_price_path(price, reference["rises_to_trigger"], 0)
    trigger = prefix.days[-1]
    for bar in prefix.bars:
        bar.high, bar.low = max(bar.open, bar.close), min(bar.open, bar.close)
    fees = exit_fees(15)
    for refused in range(lower, MAX_OPENS + 1):
        for peak_day in range(refused + 1):
            tail = sale_path_tail(trigger, state, refused, peak_day, 15)
            open_ = tail[-1].open
            peak = max(state.previous_peak, *(state.wealth_at(bar.high) for bar in tail))
            quote = fees.apply(reference_price=open_, quantity=state.quantity, side="sell",
                               symbol=SYMBOL, security_type="etf")
            proceeds = state.wealth_at(quote.fill_price) - quote.total_fee
            if 1 - proceeds / peak > LOSS_LIMIT:
                scenario = Market([*prefix.days, *(bar.trade_date for bar in tail)],
                                  prefix.bars + tail, [])
                bank = [DEPOSIT_PRINCIPAL] * len(scenario.days)
                _, book, observed_trigger = both_books(scenario, 0, len(bank) - 1, 15, bank, bank)
                days_blocked = sum(event.side == "sell" for event in book.execution_events)
                marks = observed_paths(book, scenario.bars, bank)[2]
                result = drawdown(marks)
                seen_peak = INITIAL_CASH
                first_breach = None
                for mark in marks:
                    seen_peak = max(seen_peak, mark.equity)
                    if 1 - mark.equity / seen_peak > LOSS_LIMIT:
                        first_breach = mark
                        break
                if (observed_trigger != trigger or days_blocked != refused
                    or book.trades[-1].side != "sell" or result.value <= LOSS_LIMIT
                    or result.peak.equity != peak or result.trough.equity != proceeds
                    or first_breach is None or first_breach.day != book.trades[-1].trade_date):
                    raise ValueError("the opening-fill witness did not reproduce in the engine")
                return {"lower_bound": lower, "verified_refused_opens": refused,
                        "intraday_peak_after_refused_open": peak_day, "sale_raw_open": open_,
                        "after_fees": proceeds, "first_breach": asdict(first_breach),
                        "drawdown": asdict(result)}
    raise ValueError("no witness within the configured search range")


def held_trigger_state(
    result: BacktestResult, paths: tuple[list[Mark], list[Mark], list[Mark]], days: list[date],
    bank: list[Decimal], trigger: date,
) -> HeldState:
    state = state_at(result, days, bank, trigger)
    peak = max(mark.equity for mark in paths[2] if mark.day <= trigger)
    return replace(state, previous_peak=peak)


def replay(market: Market, rates: RateTable) -> dict:
    start, last = LEGACY_REVIEW, len(market.days) - 1
    continuous, rolling, exit_bounds = {}, {}, {}
    offset = {day: i for i, day in enumerate(market.days)}
    for bps, delay in EXECUTION_CASES:
        label = f"{bps}bp_delay{delay}"
        days = market.days[start:]
        bank, vested = bank_bases(days, rates)
        _, book, _ = both_books(market, start, last, bps, bank, vested, sell_delay=delay)
        continuous[label] = {key: asdict(value) for key, value in audit_paths(
            observed_paths(book, market.bars[start:], bank),
        ).items()}
        rolling[label] = {}
        states = {}
        for horizon in HORIZONS:
            rows = []
            for begin in range(start, last - horizon + 1, REVIEW_INTERVAL):
                end = begin + horizon
                days = market.days[begin:end + 1]
                bank, vested = bank_bases(days, rates)
                _, book, trigger = both_books(
                    market, begin, end, bps, bank, vested, sell_delay=delay,
                )
                paths = observed_paths(book, market.bars[begin:end + 1], bank)
                rows.append((days[0], audit_paths(paths)))
                if trigger is None or (begin, trigger) in states:
                    continue
                state = held_trigger_state(book, paths, days, bank, trigger)
                cutoff = offset[trigger]
                prior = RateTable([quote for quote in rates.quotes if quote.effective < trigger])
                short_days = market.days[begin:cutoff + 1]
                short_bank, short_vested = bank_bases(short_days, prior)
                _, prefix, prefix_trigger = both_books(
                    market, begin, cutoff, bps, short_bank, short_vested, sell_delay=delay,
                )
                short_paths = observed_paths(prefix, market.bars[begin:cutoff + 1], short_bank)
                if (prefix_trigger != trigger
                    or short_paths != tuple([m for m in path if m.day <= trigger] for path in paths)
                    or held_trigger_state(prefix, short_paths, short_days, short_bank, trigger)
                    != state):
                    raise ValueError(f"later data changed the observed intraday path on {trigger}")
                states[begin, trigger] = state
            worst = {}
            for key in ("close", "low_before_high", "high_before_low"):
                date_, result = max(rows, key=lambda row: row[1][key].value)
                worst[key] = {"review": date_, **asdict(result[key])}
            rolling[label][horizon] = {"windows": len(rows), "worst_by_method": worst}
        exit_bounds[label] = {
            "trigger_states": len(states), "prefix_checks": len(states),
            "worst_conditional_ceiling": {
                n: max(sale_drawdown_ceiling(state, n, bps) for state in states.values())
                for n in REFUSALS
            },
        }

    # This synthetic reference starts from the latest trusted close and rises into its trigger.
    latest_price = market.bars[-1].close
    reference = fresh_witness(latest_price)
    fresh = HeldState(**reference["trigger_state"])
    return {"equity_snapshot_sha256": SOURCE_SHA, "rate_snapshot_sha256": RATE_SHA256,
            "from": market.days[start], "through": market.days[last], "continuous": continuous,
            "rolling": rolling, "actual_trigger_bounds": exit_bounds,
            "fresh_reference_ceiling": {n: sale_drawdown_ceiling(fresh, n, 15) for n in REFUSALS},
            "fresh_recovery_witness": fresh_sale_witness(latest_price, reference)}


def main() -> None:
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        market = read_market(connection)
    print(json.dumps(replay(market, load_rates()), default=str, indent=2))


if __name__ == "__main__":
    main()
