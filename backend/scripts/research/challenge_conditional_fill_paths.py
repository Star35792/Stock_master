"""Replay bounded fill alternatives for frozen stock signals, using daily bars."""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace

import duckdb

from app.backtest import build_fee_model
from app.config.settings import settings
from app.repositories.research_read import WarmResearchReadRepository
from scripts.research.challenge_conditional_portfolio_drawdown import (
    CENT,
    MAX_DRAWDOWN,
    Position,
    pending_buy_envelope,
    price_step,
)

D = Decimal
INITIAL_CASH = D("100000")
BUY_BUDGET = D("5000")
LOT = 100
VALID_OPENS = 3
HOLD_SESSIONS = 5
FEES = build_fee_model(fee_model_version="a_share_cost_v2", slippage_bps=D(0))
THROUGH = date(2026, 10, 19)


@dataclass(frozen=True)
class Plan:
    symbol: str
    limit: Decimal


@dataclass(frozen=True)
class Holding:
    symbol: str
    quantity: int
    acquired: int


@dataclass(frozen=True)
class Order:
    side: str
    symbol: str
    shares: int
    limit: Decimal
    expires: int | None


@dataclass(frozen=True)
class Attempt:
    day: date
    order: Order
    fill_quantity: int
    price: Decimal | None
    fee: Decimal
    status: str
    cash: Decimal
    shares_after: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class Account:
    cash: Decimal = INITIAL_CASH
    holdings: tuple[Holding, ...] = ()
    pending: Order | None = None
    next_candidate: int = 0
    attempts: tuple[Attempt, ...] = ()
    equity: Decimal = INITIAL_CASH
    peak: Decimal = INITIAL_CASH
    drawdown: Decimal = D(0)
    peak_ceiling: Decimal = INITIAL_CASH
    drawdown_ceiling: Decimal = D(0)
    maximum_positions: int = 0


@dataclass(frozen=True)
class Tape:
    review: date
    days: tuple[date, ...]
    bars: Mapping[tuple[str, date], SimpleNamespace]


def _fee(order: Order, day: date, price: Decimal, shares: int) -> Decimal:
    return FEES.apply(reference_price=price, quantity=shares, side=order.side,
                      symbol=order.symbol, trade_date=day, security_type="stock").total_fee


def _select_order(
    tape: Tape, plans: tuple[Plan, ...], state: Account, index: int, refusals: int | None,
) -> tuple[Order | None, int]:
    prior = tape.days[index - 1] if index else tape.review
    due = next((p for p in state.holdings if index - p.acquired >= HOLD_SESSIONS), None)
    if state.pending and state.pending.side == "sell":
        due = next(p for p in state.holdings if p.symbol == state.pending.symbol)
    elif state.pending:
        return state.pending, state.next_candidate
    if due:
        floor = price_step(due.symbol, tape.bars[due.symbol, prior].close, rising=False)
        return Order("sell", due.symbol, due.quantity, floor, None), state.next_candidate
    for j in range(state.next_candidate, len(plans)):
        plan = plans[j]
        budget = min(state.cash, BUY_BUDGET)
        shares = int(budget // plan.limit) // LOT * LOT
        while shares:
            order = Order("buy", plan.symbol, shares, plan.limit, index + VALID_OPENS - 1)
            reserved = shares * plan.limit + _fee(order, tape.days[index], plan.limit, shares)
            if reserved <= budget and (refusals is None or _inside_risk_budget(
                tape, prior, state, order, reserved, refusals,
            )):
                return order, j + 1
            shares -= LOT
    return None, len(plans)


def _inside_risk_budget(
    tape: Tape, prior: date, state: Account, order: Order, reserved: Decimal, refusals: int,
) -> bool:
    holdings = tuple(Position(p.symbol, p.quantity, tape.bars[p.symbol, prior].close)
                     for p in state.holdings)
    pending = Position(order.symbol, order.shares,
                       max(order.limit, tape.bars[order.symbol, prior].close))
    # A separate sale for every lot can each incur a minimum fee.
    sale_lots = (order.shares + sum(p.quantity for p in state.holdings)) // LOT
    return pending_buy_envelope(
        holdings, pending, cash=state.cash, peak=state.peak_ceiling, reserved_cash=reserved,
        wait=VALID_OPENS + HOLD_SESSIONS - 1, refusals=refusals,
        exit_cash_debit_cap=D("5.01") * sale_lots,
    ).drawdown_ceiling < MAX_DRAWDOWN


def _fill_price(order: Order, bar: SimpleNamespace | None) -> tuple[Decimal | None, str]:
    if (
        bar is None
        or bar.is_suspended
        or (bar.special_treatment_status or "").strip().lower() not in {"normal", "none"}
        or not bar.limit_down
        or not bar.limit_up
        or bar.limit_down >= bar.limit_up
    ):
        return None, "status_or_band_unverified"
    if not (bar.limit_down <= bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close)
            <= bar.high <= bar.limit_up and bar.limit_down <= order.limit <= bar.limit_up):
        return None, "outside_price_band"
    if order.side == "buy":
        if bar.low > order.limit:
            return None, "not_reached"
        if bar.low == bar.limit_up:
            return None, "buy_locked_limit_up"
        return min(order.limit, bar.high), "quantity_unknown"
    if bar.open <= bar.limit_down or bar.open < order.limit:
        return None, "sell_open_blocked"
    return bar.open, "quantity_unknown"


def _marks(tape: Tape, index: int, cash: Decimal,
           holdings: tuple[Holding, ...]) -> tuple[Decimal, Decimal, Decimal]:
    day = tape.days[index]
    equity = low = high = cash
    for position in holdings:
        bar = tape.bars.get((position.symbol, day))
        if bar is None or not 0 < bar.low <= bar.close <= bar.high:
            raise ValueError(f"cannot value {position.symbol} on {day}")
        equity += position.quantity * bar.close
        low += position.quantity * bar.low
        high += position.quantity * bar.high
    return equity, low, high


def _mark(tape: Tape, index: int, state: Account, *, before: Account | None = None) -> Account:
    equity, low, high = _marks(tape, index, state.cash, state.holdings)
    if before is not None:
        _, before_low, before_high = _marks(tape, index, before.cash, before.holdings)
        low, high = min(low, before_low), max(high, before_high)
    peak = max(state.peak, equity)
    peak_ceiling = max(state.peak_ceiling, high)
    return replace(state, equity=equity, peak=peak,
                   drawdown=max(state.drawdown, 1 - equity / peak),
                   peak_ceiling=peak_ceiling,
                   drawdown_ceiling=max(state.drawdown_ceiling, 1 - low / peak_ceiling),
                   maximum_positions=max(state.maximum_positions, len(state.holdings)))


def _advance(
    tape: Tape, plans: tuple[Plan, ...], state: Account, index: int, refusals: int | None,
) -> Iterator[Account]:
    order, next_candidate = _select_order(tape, plans, state, index, refusals)
    state = replace(state, next_candidate=next_candidate)
    if order is None:
        yield _mark(tape, index, state)
        return
    day = tape.days[index]
    bar = tape.bars.get((order.symbol, day))
    price, reason = _fill_price(order, bar)
    max_quantity = 0
    if price is not None:
        assert bar is not None
        if bar.volume is None or bar.volume < LOT:
            reason = "insufficient_or_unknown_session_volume"
        else:
            # Total tape volume caps a scenario but says nothing about queue fills.
            max_quantity = min(order.shares, int(bar.volume))
    quantities = range(0, max_quantity + 1, LOT)
    for quantity in quantities:
        cash, holdings = state.cash, state.holdings
        fee = _fee(order, day, price, quantity) if quantity and price is not None else D(0)
        status = reason
        pending = order
        if quantity:
            assert price is not None
            remainder = order.shares - quantity
            if order.side == "buy":
                cash -= price * quantity + fee
                holdings = (*holdings, Holding(order.symbol, quantity, index))
                status = "partial_buy_cancelled_remainder" if remainder else "filled"
                pending = None
            else:
                cash += price * quantity - fee
                holdings = tuple(replace(p, quantity=remainder) if p.symbol == order.symbol else p
                                 for p in holdings if p.symbol != order.symbol or remainder)
                status = "partial_sell_remaining" if remainder else "filled"
                pending = replace(order, shares=remainder) if remainder else None
        elif order.expires == index:
            pending = None
            status += "_expired"
        if cash < 0:
            raise ValueError("frozen order exceeded available cash")
        attempt = Attempt(day, order, quantity, price if quantity else None, fee, status, cash,
                          tuple((p.symbol, p.quantity) for p in holdings))
        child = replace(state, cash=cash, holdings=holdings, pending=pending,
                        attempts=(*state.attempts, attempt))
        yield _mark(tape, index, child, before=state if quantity else None)


def replay(
    tape: Tape, plans: tuple[Plan, ...], *, refusals: int | None = None,
) -> Iterator[Account]:
    if not 1 <= len(plans) <= 4 or len({p.symbol for p in plans}) != len(plans):
        raise ValueError("use one to four distinct frozen buy plans")
    if any(not p.limit.is_finite() or p.limit < CENT or p.limit % CENT for p in plans):
        raise ValueError("expected positive limits in whole cents")
    if refusals is not None and (type(refusals) is not int or not 0 <= refusals <= 30):
        raise ValueError("expected a refusal budget of zero to thirty openings")
    if len(tape.days) > 12 or tape.days != tuple(sorted(set(tape.days))) or any(
        day <= tape.review for day in tape.days
    ):
        raise ValueError("expected at most twelve distinct dates after the review, in order")

    def walk(index: int, state: Account) -> Iterator[Account]:
        if index == len(tape.days):
            yield state
            return
        for child in _advance(tape, plans, state, index, refusals):
            yield from walk(index + 1, child)

    yield from walk(0, Account())


def summarize(tape: Tape, plans: tuple[Plan, ...], *, refusals: int | None = None) -> dict:
    worst = best = adverse = intraday = None
    total = losing = flat = open_positions = partial_fills = maximum_positions = 0
    for state in replay(tape, plans, refusals=refusals):
        total += 1
        losing += state.equity < INITIAL_CASH
        flat += state.equity == INITIAL_CASH
        open_positions += bool(state.holdings)
        partial_fills += any(0 < a.fill_quantity < a.order.shares for a in state.attempts)
        maximum_positions = max(maximum_positions, state.maximum_positions)
        if worst is None or state.equity < worst.equity:
            worst = state
        if best is None or state.equity > best.equity:
            best = state
        if adverse is None or state.drawdown > adverse.drawdown:
            adverse = state
        if intraday is None or state.drawdown_ceiling > intraday.drawdown_ceiling:
            intraday = state
    return {"paths": total, "loss_paths": losing, "flat_paths": flat,
            "unfinished_positions": open_positions, "paths_with_partial_fills": partial_fills,
            "maximum_positions": maximum_positions,
            "worst_equity_path": asdict(worst), "best_equity_path": asdict(best),
            "worst_drawdown_path": asdict(adverse), "worst_intraday_ceiling_path": asdict(intraday)}


# Frozen limit inputs from the previous two-factor and valuation diagnostic.
CASES = {
    date(2026, 9, 23): (
        ("601298.SH", "9.59", "9.69", "9.59"), ("601998.SH", "8.95", "9.05", "8.95"),
        ("600803.SH", "18.39", "18.58", "11.35"), ("605008.SH", "14.10", "14.25", None),
    ),
    date(2026, 9, 24): (
        ("601298.SH", "9.65", "9.75", "9.65"), ("600886.SH", "14.30", "14.86", "12.46"),
        ("600377.SH", "12.58", "12.77", "12.37"), ("601328.SH", "7.48", "7.56", "7.48"),
    ),
}


def read_tape(repo: WarmResearchReadRepository, review: date, symbols: list[str]) -> Tape:
    key = dict(symbols=symbols, start_date=review, end_date=THROUGH)
    calendar = repo.load_execution_calendar(**key)
    dates = {tuple(day for day in calendar[s] if day > review) for s in symbols}
    if len(dates) != 1 or not next(iter(dates)):
        raise ValueError("scenario requires a common nonempty trading calendar")
    if repo.list_corporate_actions(**key):
        raise ValueError("company event in frozen symbol set; cash and share accounting required")
    rows = repo.list_daily_bars(**key, adjust_type="none", enrich_price_limits=False)
    return Tape(review, dates.pop(), {(r.symbol, r.trade_date): r for r in rows})


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-reported-evidence", action="store_true",
                        help="拒绝缺逐证券逐日原始价带与状态血缘的窗口")
    args = parser.parse_args(argv)
    output = {}
    with duckdb.connect(settings.metadata_db_path, read_only=True) as db:
        repo = WarmResearchReadRepository(db)
        for day, rows in CASES.items():
            symbols = [row[0] for row in rows]
            tape = read_tape(repo, day, symbols)
            reported = repo.reported_execution_keys(start_date=day, end_date=THROUGH,
                                                    symbols=symbols)
            required = {(symbol, session) for symbol in symbols for session in tape.days}
            missing = sorted(required - reported, key=lambda entry: (entry[1], entry[0]))
            evidence = {"status": "incomplete" if missing else "reported_fields_match",
                        "expected": len(required), "matched": len(required & reported),
                        "first_missing": missing[0] if missing else None}
            if args.require_reported_evidence and missing:
                output[day.isoformat()] = {"status": "blocked_reported_evidence",
                                           "execution_evidence": evidence}
                continue
            serial = [vars(tape.bars[key]) for key in sorted(tape.bars)]
            stamp = sha256(json.dumps(serial, sort_keys=True, default=str).encode()).hexdigest()
            results = {name: summarize(tape, tuple(Plan(r[0], D(r[i])) for r in rows if r[i]))
                       for i, name in enumerate(("technical", "close", "valuation"), start=1)}
            for name, column in (("technical", 1), ("valuation", 3)):
                limits = tuple(Plan(r[0], D(r[column])) for r in rows if r[column])
                results[f"{name}_risk_30"] = summarize(tape, limits, refusals=30)
            output[day.isoformat()] = {"status": "historical_scenarios_only",
                                       "execution_evidence": evidence,
                                       "tape_sha256": stamp, "results": results}
    print(json.dumps(output, indent=2, default=str))


if __name__ == "__main__":
    main()
