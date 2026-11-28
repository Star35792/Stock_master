"""Challenge one-order portfolio exits with explicit auction acceptance scenarios."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from itertools import permutations

from app.market.price_limit import derive_price_limits
from scripts.research.challenge_conditional_fill_paths import FEES, INITIAL_CASH, Order, _fee
from scripts.research.challenge_conditional_portfolio_drawdown import (
    CENT,
    MAX_DRAWDOWN,
    Position,
    serial_exit_envelope,
)

D = Decimal
REFERENCE_DATE = date(2026, 11, 30)
WAIT = 7
REFUSALS = 30
FIRST = Position("600015.SH", 100, D("6.82"))
SECOND = Position("000883.SZ", 100, D("4.58"))
LIMITS = {FIRST.symbol: D("6.75"), SECOND.symbol: D("4.49")}


@dataclass(frozen=True)
class ExitAttempt:
    opening: int
    symbol: str
    shares: int
    ask: Decimal
    auction_price: Decimal
    outcome: str
    fee: Decimal
    cash_after: Decimal
    close_equity: Decimal
    peak: Decimal
    drawdown: Decimal
    remaining: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class ExitReplay:
    rises: int
    peak: Decimal
    max_drawdown: Decimal
    first_breach: int | None
    peak_opening: int | None
    worst_opening: int | None
    attempts: tuple[ExitAttempt, ...]


def replay_exit(
    positions: tuple[Position, ...], *, cash: Decimal, peak: Decimal,
    rises: int, refusals: int, rotate: bool, accepted_auction: bool,
    acceptance_gaps: Mapping[str, range] | None = None,
) -> ExitReplay:
    """Walk a legal price-band tape with at most one submitted order per opening.

    In the unavailable-auction branch, an unaccepted order is known terminal
    before the next attempt. In the accepted branch, the clearing price and
    strict priority are fixed to the stated hypothetical auction.
    """
    if not 1 <= len(positions) <= 4 or len({p.symbol for p in positions}) != len(positions):
        raise ValueError("expected one to four distinct positions")
    if not 0 <= refusals <= 30 or rises < 0:
        raise ValueError("invalid opening counts")
    if cash < 0 or peak < cash + sum(p.close * p.quantity for p in positions):
        raise ValueError("peak must include starting equity")
    remaining = deque(positions)
    closes = {p.symbol: p.close for p in positions}
    missed = dict.fromkeys(closes, 0)
    attempts = []
    max_drawdown = D(0)
    first_breach = peak_opening = worst_opening = None
    for step in range(1, len(positions) * (refusals + 1) + 1):
        active = remaining[0]  # Queue selection precedes every new auction observation.
        bands = {p.symbol: derive_price_limits(
            closes[p.symbol], symbol=p.symbol, security_type="stock",
            special_treatment_status="normal",
        ) for p in remaining}
        if any(up is None or down is None or not D(0) < down < up for up, down in bands.values()):
            raise ValueError("witness requires an ordinary, positive two-sided price band")
        opens = {symbol: up if step <= rises else min(up, down + CENT)
                 for symbol, (up, down) in bands.items()}
        ask = bands[active.symbol][1]
        clearing = opens[active.symbol]
        assert ask is not None and clearing > ask
        equity_at_open = cash + sum(p.quantity * opens[p.symbol] for p in remaining)
        if equity_at_open > peak:
            peak, peak_opening = equity_at_open, step
        fee = D(0)
        if acceptance_gaps is None:
            unavailable = missed[active.symbol] < refusals
        else:
            unavailable = step in acceptance_gaps[active.symbol]
        if accepted_auction or not unavailable:
            fee = FEES.apply(reference_price=clearing, quantity=active.quantity, side="sell",
                             symbol=active.symbol, trade_date=REFERENCE_DATE,
                             security_type="stock").total_fee
            remaining.popleft()
            cash += active.quantity * clearing - fee
            outcome = "filled"
        else:
            missed[active.symbol] += 1
            if missed[active.symbol] > refusals:
                raise ValueError("specified acceptance gap exceeds the per-stock refusal budget")
            if rotate:
                remaining.rotate(-1)
            outcome = "no_effective_auction_order"
        closes = {p.symbol: bands[p.symbol][0 if step <= rises else 1] for p in remaining}
        at_close = cash + sum(p.quantity * closes[p.symbol] for p in remaining)
        auction_drawdown = 1 - (equity_at_open - fee) / peak
        if at_close > peak:
            peak, peak_opening = at_close, step
        drawdown = max(auction_drawdown, 1 - at_close / peak)
        if drawdown > max_drawdown:
            max_drawdown, worst_opening = drawdown, step
        if first_breach is None and drawdown > MAX_DRAWDOWN:
            first_breach = step
        attempts.append(ExitAttempt(
            step, active.symbol, active.quantity, ask, clearing, outcome, fee, cash,
            at_close, peak, drawdown, tuple((p.symbol, p.quantity) for p in remaining),
        ))
        if not remaining:
            break
    return ExitReplay(
        rises, peak, max_drawdown, first_breach, peak_opening, worst_opening, tuple(attempts),
    )


def _buy_cost(position: Position) -> Decimal:
    limit = LIMITS[position.symbol]
    order = Order("buy", position.symbol, position.quantity, limit, None)
    return position.quantity * limit + _fee(order, REFERENCE_DATE, limit, position.quantity)


def _shared_budget(second: Position) -> list[dict]:
    positions = FIRST, second
    gross_mark = sum(p.close * p.quantity for p in positions)
    rows = []
    for total in (20, 25, 26, 28, 29, 30):
        # Partial fills may charge once at each opening, including failed attempts.
        exit_debit = D("5.01") * (total + len(positions))
        choices = []
        for held, pending in permutations(positions):
            cash = INITIAL_CASH - _buy_cost(held)
            peak = max(INITIAL_CASH, cash + gross_mark)
            debit = _buy_cost(pending) + exit_debit
            for exit_order in permutations(positions):
                bound = serial_exit_envelope(
                    exit_order, cash=cash, peak=peak, wait=WAIT, refusals=total,
                    exit_cash_debit_cap=debit, shared_refusal_budget=True,
                )
                choices.append((held.symbol, bound))
        held_symbol, worst = max(choices, key=lambda choice: choice[1].drawdown_ceiling)
        rows.append({"refusals": total, "held_symbol": held_symbol, **asdict(worst)})
    return rows


def _exit_study(positions: tuple[Position, Position]) -> dict:
    cash = INITIAL_CASH - sum(_buy_cost(p) for p in positions)
    peak = max(INITIAL_CASH, cash + sum(p.close * p.quantity for p in positions))
    witnesses = {}
    paired = {}
    without_witness = []
    for order in permutations(positions):
        for rotate in (False, True):
            cases = (
                replay_exit(order, cash=cash, peak=peak, rises=rises, refusals=REFUSALS,
                            rotate=rotate, accepted_auction=False)
                for rises in range(20, 2 * (REFUSALS + 1))
            )
            shortest = min((case for case in cases if case.first_breach is not None),
                           key=lambda case: (case.first_breach, case.rises), default=None)
            key = f"{order[0].symbol}_{'rotate' if rotate else 'serial'}"
            if shortest is None:
                without_witness.append(key)
                continue
            confirmed = replay_exit(
                order, cash=cash, peak=peak, rises=shortest.rises, refusals=REFUSALS,
                rotate=rotate, accepted_auction=True,
            )
            witnesses[key] = {"unavailable": asdict(shortest), "accepted": asdict(confirmed)}
            if not rotate:
                gaps = {order[0].symbol: range(1, REFUSALS + 1),
                        order[1].symbol: range(REFUSALS + 2, 2 * (REFUSALS + 1))}
                paired[order[0].symbol] = {
                    "gaps": {symbol: (days.start, days.stop - 1)
                             for symbol, days in gaps.items()},
                    **{
                        policy: asdict(replay_exit(
                            order, cash=cash, peak=peak, rises=shortest.rises,
                            refusals=REFUSALS, rotate=rotation, accepted_auction=False,
                            acceptance_gaps=gaps,
                        )) for policy, rotation in (("serial", False), ("rotate", True))
                    },
                }
    return {"cash_after_assumed_buys": cash, "opening_positions": [asdict(p) for p in positions],
            "rising_openings_tested": [20, 2 * (REFUSALS + 1) - 1],
            "witnesses": witnesses, "without_witness": without_witness,
            "paired_availability": paired}


def challenge() -> dict:
    larger = Position(SECOND.symbol, 200, SECOND.close)
    return {"one_lot_each": _exit_study((FIRST, SECOND)),
            "two_plus_one_lot": _exit_study((FIRST, larger)),
            "shared_budget_one_lot_each": _shared_budget(SECOND),
            "shared_budget_two_plus_one_lot": _shared_budget(larger)}


if __name__ == "__main__":
    print(json.dumps(challenge(), default=str, indent=2))
