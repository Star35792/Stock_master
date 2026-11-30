"""Test an equity sleeve whose sell signal leaves room for 30 missed opens."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from itertools import pairwise
from types import SimpleNamespace

import duckdb

from app.backtest import TargetWeightSignal
from app.backtest.cash_dividend import ResearchCashDividend
from app.backtest.engine import (
    BacktestResult,
    CashStressBudget,
    FrozenOpeningOrder,
    ResearchOpeningOrderPolicy,
)
from app.backtest.fees import AShareCostFeeModel, FeeResult
from app.repositories.research_read import WarmResearchReadRepository
from scripts.research.challenge_deposit_benchmark import (
    RATE_SHA256,
    RateTable,
    load_rates,
    redeemable_curve,
    summarize_spreads,
)
from scripts.research.challenge_deposit_equity_exit import StressCappedEntryEngine, bank_bases
from scripts.research.challenge_deposit_equity_sleeve import (
    DEPOSIT_PRINCIPAL,
    LOSS_LIMIT,
    LOT,
    run_sleeve,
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
from scripts.research.challenge_etf_exit_liquidity import (
    DOWN,
    HALF_TICK,
    UP,
    HeldState,
    make_price_path,
    rounded,
)
from scripts.research.challenge_etf_intraday_exit import (
    drawdown,
    exit_fees,
    observed_paths,
    sale_drawdown_ceiling,
    sale_path_tail,
)

REFUSAL_BUDGET = 30
WAIT_AND_REFUSE = REFUSAL_BUDGET + 1
TRANSIENT_RESERVE = Decimal("500")
EXECUTION_CASES = ((15, 0), (50, 3), (50, REFUSAL_BUDGET))


@dataclass(frozen=True)
class ExitDecision:
    day: date
    prior_bound: Decimal
    continuing_bound: Decimal
    reason: str


def deadline_ceiling(state: HeldState, bps: int) -> Decimal:
    # Price-only proof first, plus any subsequent loss of the transient non-ETF mark.
    return (sale_drawdown_ceiling(state, WAIT_AND_REFUSE, bps)
            + TRANSIENT_RESERVE / state.previous_peak)


def opening_state(order: FrozenOpeningOrder, price: Decimal) -> HeldState:
    retained_equity = INITIAL_CASH - order.reserved_cash
    return HeldState(price, order.quantity_delta, retained_equity, INITIAL_CASH)


class DeadlineEntryEngine(StressCappedEntryEngine):
    """Keep the existing entry gate and require the new opening-to-exit deadline."""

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
        if not isinstance(self.fee_model, AShareCostFeeModel):
            raise ValueError("the deadline budget uses the A-share equity ETF fee model")
        bps = int(self.fee_model.slippage_bps)
        ceiling = order.buy_price_ceiling
        assert ceiling is not None
        for quantity in range(order.quantity_delta, 0, -self.lot_size):
            quote = self.fee_model.apply(
                reference_price=ceiling, quantity=quantity, side="buy", symbol=signal.symbol,
                security_type=close_bar.security_type, trade_date=execution_date,
            )
            reduced = replace(order, quantity_delta=quantity,
                              reserved_cash=quantity * quote.fill_price + quote.total_fee)
            if deadline_ceiling(opening_state(reduced, close_bar.close), bps) < LOSS_LIMIT:
                return reduced
        return replace(order, quantity_delta=0, buy_price_ceiling=None, reserved_cash=Decimal(0))


class DividendAwareEntryEngine(DeadlineEntryEngine):
    """A new position cannot claim a cash distribution attached to yesterday's holdings."""

    _ordinary_entry_band: tuple[Decimal, Decimal] | None = None

    def _freeze_opening_order(
        self, signal: TargetWeightSignal, execution_date: date, close_bar: SimpleNamespace,
        equity: Decimal, held: int, cash: Decimal, *, price_tick: Decimal,
        stress_budget: CashStressBudget | None = None,
    ) -> FrozenOpeningOrder:
        order = super()._freeze_opening_order(
            signal, execution_date, close_bar, equity, held, cash, price_tick=price_tick,
            stress_budget=stress_budget,
        )
        if order.quantity_delta > 0:
            self._ordinary_entry_band = rounded(close_bar.close, DOWN), rounded(close_bar.close, UP)
        return order

    def _quote_frozen_opening_order(
        self, order: FrozenOpeningOrder, bar: SimpleNamespace, cash: Decimal,
        policy: ResearchOpeningOrderPolicy,
    ) -> tuple[FeeResult | None, str | None]:
        if order.quantity_delta > 0 and self._ordinary_entry_band != (bar.limit_down, bar.limit_up):
            return None, "initial buy has no entitlement for the adjusted opening band"
        return super()._quote_frozen_opening_order(order, bar, cash, policy)


def cash_bases(
    cash: Decimal, receivable: Decimal, deposit: Decimal, principal: Decimal,
    *, dividend_aware: bool,
) -> tuple[Decimal, Decimal]:
    protected = principal + cash + (receivable if dividend_aware else Decimal(0))
    return protected, deposit + cash + receivable - protected


def choose_exit(
    passive: BacktestResult, bars: list[SimpleNamespace], bank: list[Decimal],
    vested: list[Decimal], bps: int, *, dividend_aware: bool = False,
) -> ExitDecision | None:
    if not passive.trades:
        return None
    buy = passive.trades[0]
    prior = deadline_ceiling(opening_state(passive.frozen_opening_orders[0], bars[0].close), bps)
    peak = INITIAL_CASH
    peaks_at_close = {}
    for mark in observed_paths(passive, bars, bank)[2]:
        peak = max(peak, mark.equity)
        if mark.event == "close":
            peaks_at_close[mark.day] = peak
    for point, principal, deposit in zip(passive.equity_curve, vested, bank, strict=True):
        if point.market_value <= 0:
            continue
        protected, excess = cash_bases(
            point.cash, point.dividend_receivable, deposit, principal,
            dividend_aware=dividend_aware,
        )
        state = HeldState(point.market_value / buy.quantity, buy.quantity, protected,
                          peaks_at_close[point.trade_date])
        ceiling = deadline_ceiling(state, bps)
        if ceiling >= LOSS_LIMIT or excess > TRANSIENT_RESERVE:
            reason = "transient_valuation" if excess > TRANSIENT_RESERVE else "wait_budget"
            return ExitDecision(point.trade_date, prior, ceiling, reason)
        prior = ceiling
    return None


def run_candidate(
    market: Market, start: int, end: int, bps: int, bank: list[Decimal], vested: list[Decimal],
    *, sell_delay: int = 0, next_open: date | None = None, dividend_aware: bool = False,
) -> tuple[BacktestResult, ExitDecision | None]:
    engine_type = DividendAwareEntryEngine if dividend_aware else DeadlineEntryEngine
    options = dict(book="up_to_10000", bps=bps, next_open=next_open, engine_type=engine_type)
    passive = run_sleeve(market, start, end, **options)
    decision = choose_exit(passive, market.bars[start:end + 1], bank, vested, bps,
                           dividend_aware=dividend_aware)
    if decision is None:
        return passive, None
    active = run_sleeve(market, start, end, **options, exit_on=decision.day, sell_delay=sell_delay)
    cutoff = market.days.index(decision.day, start, end + 1) - start + 1
    if (active.equity_curve[:cutoff] != passive.equity_curve[:cutoff]
        or active.frozen_opening_orders[:1] != passive.frozen_opening_orders
        or decision.prior_bound >= LOSS_LIMIT):
        raise ValueError("the exit changed its own evidence or lacked a valid prior deadline")
    return active, decision


def outcome(
    result: BacktestResult, bars: list[SimpleNamespace], bank: list[Decimal],
    vested: list[Decimal], benchmark: Decimal, decision: ExitDecision | None,
    *, dividend_aware: bool = False,
) -> dict:
    closes, _, upper = observed_paths(result, bars, bank)
    held_cash, transients = [], []
    for point, deposit, principal in zip(result.equity_curve, bank, vested, strict=True):
        if point.market_value > 0:
            protected, transient = cash_bases(
                point.cash, point.dividend_receivable, deposit, principal,
                dividend_aware=dividend_aware,
            )
            held_cash.append(protected)
            transients.append(transient)
    buy = next((trade for trade in result.trades if trade.side == "buy"), None)
    sell = next((trade for trade in result.trades if trade.side == "sell"), None)
    locations = {bar.trade_date: i for i, bar in enumerate(bars)}
    band_exceptions = []
    covered_distributions, unsupported_bands = [], []
    accrued = {row.event.ex_date: row for row in result.research_dividends}
    if buy:
        last_held = locations[sell.trade_date] if sell else len(bars) - 1
        for i in range(locations[buy.trade_date], last_held + 1):
            previous, bar = bars[i - 1], bars[i]
            ordinary = (rounded(previous.close, DOWN), rounded(previous.close, UP))
            changed = (bar.limit_down, bar.limit_up) != ordinary
            if changed:
                band_exceptions.append(bar.trade_date)
            item = accrued.get(bar.trade_date)
            if changed or (dividend_aware and item is not None):
                if dividend_aware and item and item.event.record_date == previous.trade_date:
                    dividend = item.event.cash_per_share
                    reference = previous.close - dividend
                    if (item.eligible_quantity == buy.quantity
                        and item.net == buy.quantity * dividend
                        and reference > 0 and bar.limit_down == rounded(reference, DOWN)
                        and bar.limit_up == rounded(reference, UP)):
                        covered_distributions.append(bar.trade_date)
                        continue
                unsupported_bands.append(bar.trade_date)
    refused = sum(event.side == "sell" for event in result.execution_events)
    transient_max = max(transients, default=Decimal(0))
    close_risk, intraday_risk = drawdown(closes).value, drawdown(upper).value
    return {
        "terminal": closes[-1].equity, "deposit_spread": closes[-1].equity - benchmark,
        "close_drawdown": close_risk, "intraday_drawdown": intraday_risk,
        "first_buy_shares": buy.quantity if buy else 0,
        "exit": asdict(decision) if decision else None,
        "exit_fill": sell.trade_date if sell else None,
        "refused": refused, "refusal_budget_breached": refused > REFUSAL_BUDGET,
        "transient_max": transient_max,
        "transient_bound_breached": transient_max > TRANSIENT_RESERVE,
        "protected_cash_decreased": any(a > b for a, b in pairwise(held_cash)),
        "changed_price_bands": band_exceptions,
        "covered_cash_distributions": covered_distributions,
        "unsupported_price_bands": unsupported_bands,
        "entry_band_rejected": any(
            event.side == "buy" and "adjusted opening band" in (event.reason or "")
            for event in result.execution_events
        ),
    }


def check_prefix(
    market: Market, rates: RateTable, start: int, end: int, bps: int,
    *, dividend_aware: bool = False,
) -> None:
    cutoff = market.days[end]
    later = min(end + 35, len(market.days) - 1)
    active, decision = run_candidate(
        market, start, later, bps, *bank_bases(market.days[start:later + 1], rates), sell_delay=30,
        dividend_aware=dividend_aware,
    )
    eligible = RateTable([quote for quote in rates.quotes if quote.effective < cutoff])
    short, prior = run_candidate(
        market, start, end, bps, *bank_bases(market.days[start:end + 1], eligible), sell_delay=30,
        dividend_aware=dividend_aware,
    )
    if (prior != (decision if decision and decision.day <= cutoff else None)
        or short.equity_curve != active.equity_curve[:end - start + 1]
        or short.positions != [row for row in active.positions if row.trade_date <= cutoff]
        or short.trades != [trade for trade in active.trades if trade.trade_date <= cutoff]
        or short.research_dividends != tuple(row for row in active.research_dividends
                                             if row.event.ex_date <= cutoff)
        or short.frozen_opening_orders != tuple(order for order in active.frozen_opening_orders
                                                if order.signal_date <= cutoff)
        or short.execution_events != [row for row in active.execution_events
                                       if row.trade_date <= cutoff]
        or short.closing_opening_orders != {day: rows for day, rows in
                                            active.closing_opening_orders.items() if day <= cutoff}
    ):
        raise ValueError(f"later evidence changed the certified rule through {cutoff}")


def price_path_stress(reference: Decimal, *, dividend_aware: bool = False) -> dict:
    advancing = make_price_path(reference, 25, 0)
    for bar in advancing.bars:
        bar.high, bar.low = max(bar.open, bar.close), min(bar.open, bar.close)
    funds = [DEPOSIT_PRINCIPAL] * len(advancing.days)
    held, decision = run_candidate(advancing, 0, len(funds) - 1, 15, funds, funds,
                                   dividend_aware=dividend_aware)
    if decision is None:
        raise ValueError("rising markets did not reach the budget exit")
    end = advancing.days.index(decision.day)
    prefix = advancing.bars[:end + 1]
    peak = max(mark.equity for mark in observed_paths(held, advancing.bars, funds)[2]
               if mark.day <= decision.day)
    point = held.equity_curve[end]
    quantity = held.trades[0].quantity
    state = HeldState(point.market_value / quantity, quantity, DEPOSIT_PRINCIPAL + point.cash, peak)
    fees = exit_fees(15)
    scenarios = {}
    cases = [(REFUSAL_BUDGET, REFUSAL_BUDGET, {}), (REFUSAL_BUDGET + 5, REFUSAL_BUDGET + 5, {})]
    if dividend_aware:
        cases.extend((
            ("dividend_during_refusals", REFUSAL_BUDGET, {12: Decimal("0.092")}),
            ("dividend_on_sell_open", REFUSAL_BUDGET, {REFUSAL_BUDGET + 1: Decimal("0.092")}),
        ))
    for name, refused, cash_ex in cases:
        candidates = []
        for r in range(refused + 1):
            tail = sale_path_tail(decision.day, state, refused, r, 15, cash_ex=cash_ex)
            credit, expected_peak = Decimal(0), state.previous_peak
            for i, bar in enumerate(tail, 1):
                credit += cash_ex.get(i, Decimal(0))
                expected_peak = max(expected_peak, state.wealth_at(bar.high + credit))
            fill = fees.apply(reference_price=tail[-1].open, quantity=quantity, side="sell",
                              symbol=SYMBOL, security_type="etf")
            net = state.wealth_at(fill.fill_price + credit) - fill.total_fee
            candidates.append((1 - net / expected_peak, tail))
        _, tail = max(candidates, key=lambda row: row[0])
        bars = prefix + tail
        dividends = [ResearchCashDividend(
            SYMBOL, decision.day + timedelta(days=step - 1), decision.day + timedelta(days=step),
            decision.day + timedelta(days=step + 3), cash,
        ) for step, cash in cash_ex.items()]
        scenario = Market([bar.trade_date for bar in bars], bars, dividends)
        bank = [DEPOSIT_PRINCIPAL] * len(bars)
        vested = bank.copy()
        after_buy_peak = max(range(len(prefix), len(bars) - 1), key=lambda index: bars[index].high)
        bank[after_buy_peak] += TRANSIENT_RESERVE
        book, signal = run_candidate(scenario, 0, len(bars) - 1, 15, bank, vested,
                                     dividend_aware=dividend_aware)
        row = outcome(book, bars, bank, vested, INITIAL_CASH, signal, dividend_aware=dividend_aware)
        if signal != decision or row["refused"] != refused or row["exit_fill"] != scenario.days[-1]:
            raise ValueError("the manufactured refusal path changed its own starting state")
        if cash_ex:
            if len(row["covered_cash_distributions"]) != len(cash_ex):
                raise ValueError("declared ex-date did not preserve the held distribution rights")
            row["total_cash_dividend_right"] = sum(item.net for item in book.research_dividends)
            row["receivable_after_sale"] = book.equity_curve[-1].dividend_receivable
        scenarios[name] = row
    return scenarios


def audit_economic_prices(market: Market) -> dict:
    """Verify the dividend terms and economic quotes independently of the strategy."""
    events = {event.ex_date: event for event in market.dividends}
    entitlement = Decimal(0)
    verified = set()
    for previous, bar in pairwise(market.bars):
        prior_economic_close = previous.close + entitlement
        event = events.get(bar.trade_date)
        if event is not None:
            lot_credit = LOT * event.cash_per_share
            reference = previous.close - event.cash_per_share
            expected = rounded(reference, DOWN), rounded(reference, UP)
            if (event.record_date != previous.trade_date or reference <= 0
                or lot_credit != lot_credit.quantize(Decimal("0.01"))
                or (bar.limit_down, bar.limit_up) != expected):
                raise ValueError(f"the archived distribution does not qualify on {bar.trade_date}")
            entitlement += event.cash_per_share
            verified.add(bar.trade_date)
        min_economic = max(ETF_TICK, prior_economic_close * DOWN - HALF_TICK)
        max_economic = prior_economic_close * UP + HALF_TICK
        if not min_economic <= bar.low + entitlement <= bar.high + entitlement <= max_economic:
            raise ValueError(f"dividend-aware OHLC left the outer price band on {bar.trade_date}")
    if verified != set(events):
        raise ValueError("an archived cash distribution has no preceding trading-day evidence")
    return {"cash_distributions": len(verified), "economic_prices_checked": len(market.bars) - 1}


def replay(
    market: Market, rates: RateTable, next_open: date, *, dividend_aware: bool = False,
) -> dict:
    start, last = LEGACY_REVIEW, len(market.days) - 1
    final_day = market.days[last]
    fresh = {}
    for bps in (15, 50):
        result, decision = run_candidate(
            market, last, last, bps, [DEPOSIT_PRINCIPAL], [DEPOSIT_PRINCIPAL], next_open=next_open,
            dividend_aware=dividend_aware,
        )
        if result.trades or decision is not None or len(result.equity_curve) != 1:
            raise ValueError("fresh planning consumed prices after the cutoff")
        fresh[bps] = [{**asdict(order), "bound_with_reserve": deadline_ceiling(
            opening_state(order, market.bars[last].close), bps,
        ) if order.quantity_delta else None} for order in result.frozen_opening_orders]
    continuous, rolling = {}, {}
    checks = {(start, start, 15), (start, start + 1, 15)}
    offsets = {day: i for i, day in enumerate(market.days)}
    for bps, delay in EXECUTION_CASES:
        key = f"{bps}bp_delay{delay}"
        days = market.days[start:]
        bank, vested = bank_bases(days, rates)
        result, decision = run_candidate(market, start, last, bps, bank, vested, sell_delay=delay,
                                         dividend_aware=dividend_aware)
        continuous[key] = outcome(result, market.bars[start:], bank, vested,
                                  redeemable_curve(days, rates, 12)[-1], decision,
                                  dividend_aware=dividend_aware)
        rolling[key] = {}
        for horizon in HORIZONS:
            rows = []
            for begin in range(start, last - horizon + 1, REVIEW_INTERVAL):
                end = begin + horizon
                days = market.days[begin:end + 1]
                bank, vested = bank_bases(days, rates)
                book, signal = run_candidate(
                    market, begin, end, bps, bank, vested, sell_delay=delay,
                    dividend_aware=dividend_aware,
                )
                rows.append(outcome(book, market.bars[begin:end + 1], bank, vested,
                                    redeemable_curve(days, rates, 12)[-1], signal,
                                    dividend_aware=dividend_aware))
                if signal is not None and (begin - start) % (REVIEW_INTERVAL * 6) == 0:
                    i = offsets[signal.day]
                    checks.update((begin, cut, bps) for cut in (i - 1, i, i + 1) if cut <= end)
            rolling[key][horizon] = {
                **summarize_spreads([row["deposit_spread"] for row in rows]),
                "max_intraday_drawdown": max(row["intraday_drawdown"] for row in rows),
                "exit_signals": sum(row["exit"] is not None for row in rows),
                "exit_fills": sum(row["exit_fill"] is not None for row in rows),
                "refused_opens_across_windows": sum(row["refused"] for row in rows),
                "windows_with_changed_price_bands": sum(bool(row["changed_price_bands"])
                                                         for row in rows),
                "windows_with_uncovered_price_bands": sum(bool(row["unsupported_price_bands"])
                                                           for row in rows),
                "windows_with_rejected_entry_band": sum(row["entry_band_rejected"] for row in rows),
                "windows_with_liquidity_budget_breach": sum(row["refusal_budget_breached"]
                                                           for row in rows),
                "windows_with_cash_condition_breach": sum(row["transient_bound_breached"]
                                                          or row["protected_cash_decreased"]
                                                          for row in rows),
                "max_transient": max(row["transient_max"] for row in rows),
            }
    checks.update((start, offsets[d], 15) for x in market.dividends
                  for d in (x.ex_date, x.payment_date) if d in offsets)
    valid = [(begin, end, bps) for begin, end, bps in sorted(checks) if begin <= end < last]
    for begin, end, bps in valid:
        check_prefix(market, rates, begin, end, bps, dividend_aware=dividend_aware)
    stress = price_path_stress(market.bars[-1].close, dividend_aware=dividend_aware)
    return {"start": market.days[start], "through": final_day, "next_open": next_open,
            "equity_snapshot_sha256": SOURCE_SHA, "rate_snapshot_sha256": RATE_SHA256,
            "fresh_orders": fresh, "continuous": continuous, "rolling": rolling,
            "include_held_dividends": dividend_aware,
            "economics_audit": audit_economic_prices(market) if dividend_aware else None,
            "synthetic_wait": stress,
            "prefix_checks": len(valid)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dividend-aware", action="store_true")
    arguments = parser.parse_args()
    with duckdb.connect("data/stock_master.duckdb", read_only=True) as connection:
        market = read_market(connection)
        cutoff = market.days[-1]
        future = WarmResearchReadRepository(connection).load_execution_calendar(
            symbols=[SYMBOL], start_date=cutoff + timedelta(days=1),
            end_date=cutoff + timedelta(days=7),
        )[SYMBOL]
    result = replay(market, load_rates(), future[0], dividend_aware=arguments.dividend_aware)
    print(json.dumps(result, default=str, indent=2))


if __name__ == "__main__":
    main()
