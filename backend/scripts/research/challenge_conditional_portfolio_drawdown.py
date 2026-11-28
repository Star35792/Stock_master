"""Stress a frozen stock portfolio's exit with one order slot. No database writes."""

from __future__ import annotations

import json
import sys
from collections import deque
from dataclasses import asdict, dataclass
from decimal import Decimal
from fractions import Fraction
from itertools import permutations

from app.backtest import build_fee_model
from app.market.price_limit import derive_price_limits
from app.market.stock_board import StockBoard, stock_board

CENT = Decimal("0.01")
MAX_DRAWDOWN = Decimal("0.30")


@dataclass(frozen=True)
class Position:
    symbol: str
    quantity: int
    close: Decimal

    def __post_init__(self) -> None:
        if stock_board(self.symbol) not in (StockBoard.SH_MAIN, StockBoard.SZ_MAIN):
            raise ValueError(f"expected a main-board stock: {self.symbol}")
        if type(self.quantity) is not int or self.quantity <= 0:
            raise ValueError("expected a positive integer position")
        if not self.close.is_finite() or self.close < CENT or self.close % CENT:
            raise ValueError("expected a positive, unadjusted close in whole cents")


@dataclass(frozen=True)
class ExitSlot:
    symbol: str
    last_open: int
    maximum_price: Decimal
    maximum_value: Decimal


@dataclass(frozen=True)
class Envelope:
    slots: tuple[ExitSlot, ...]
    peak_ceiling: Decimal
    equity_floor: Decimal
    drawdown_ceiling: Decimal


@dataclass(frozen=True)
class BlockedExitWitness:
    first_symbol: str
    rises_before_reversal: int
    refused_openings: int
    peak_equity: Decimal
    equity_at_breach: Decimal
    drawdown: Decimal


@dataclass(frozen=True)
class StressSale:
    opening: int
    symbol: str
    quantity: int
    price: Decimal
    fee: Decimal
    cash_after: Decimal


@dataclass(frozen=True)
class RotationResult:
    drawdown: Decimal
    sells: tuple[StressSale, ...]
    still_held: tuple[str, ...]


def price_step(symbol: str, close: Decimal, *, rising: bool) -> Decimal:
    if stock_board(symbol) not in (StockBoard.SH_MAIN, StockBoard.SZ_MAIN):
        raise ValueError(f"expected a main-board stock: {symbol}")
    if not close.is_finite() or close < CENT or close % CENT:
        raise ValueError("expected a positive, unadjusted close in whole cents")
    upper, lower = derive_price_limits(close, symbol=symbol, security_type="stock",
                                       special_treatment_status="normal")
    if upper is None or lower is None:
        raise ValueError(f"missing ordinary price band for {symbol}")
    return upper if rising else lower


def serial_exit_envelope(
    positions: tuple[Position, ...], *, cash: Decimal, peak: Decimal,
    wait: int, refusals: int, exit_cash_debit_cap: Decimal,
    shared_refusal_budget: bool = False,
) -> Envelope:
    """Apply a conditional upper bound from a close, for a sells-only plan.

    With per-position refusals, finish each position before attempting the
    next. With shared refusals, list positions in completion order; all
    openings without a full exit after the wait use the same refusal budget.
    Cash may decrease by at most the supplied cumulative net exit debit.
    No external flows, price-band resets, or purchases are included.
    """
    if type(wait) is not int or type(refusals) is not int or min(wait, refusals) < 0:
        raise ValueError("expected nonnegative opening counts")
    if not all(value.is_finite() for value in (cash, peak, exit_cash_debit_cap)):
        raise ValueError("expected finite cash, peak, and debit cap")
    if not 0 <= exit_cash_debit_cap <= cash:
        raise ValueError("expected nonnegative free cash after the debit cap")
    if len({position.symbol for position in positions}) != len(positions):
        raise ValueError("expected distinct positions")
    if peak <= 0 or peak < cash + sum(p.close * p.quantity for p in positions):
        raise ValueError("peak must include the portfolio's current equity")

    slots = []
    for index, position in enumerate(positions, start=1):
        refusal_openings = refusals if shared_refusal_budget else index * refusals
        last_open = wait + index + refusal_openings
        price = position.close
        for _ in range(last_open):
            price = price_step(position.symbol, price, rising=True)
        slots.append(ExitSlot(position.symbol, last_open, price, position.quantity * price))
    ceiling = max(peak, cash + sum(slot.maximum_value for slot in slots))
    floor = cash - exit_cash_debit_cap
    ratio = (1 - Fraction(floor) / Fraction(ceiling)) * 10**12
    drawdown = Decimal(-(-ratio.numerator // ratio.denominator)).scaleb(-12)
    return Envelope(tuple(slots), ceiling, floor, drawdown)


def _witness_prices(
    positions: tuple[Position, ...], prices: list[Decimal], day: int, rise_days: int,
) -> list[Decimal]:
    return [price_step(p.symbol, price, rising=index > 0 and day <= rise_days)
            for index, (p, price) in enumerate(zip(positions, prices, strict=True))]


def pending_buy_envelope(
    positions: tuple[Position, ...], candidate: Position, *, cash: Decimal, peak: Decimal,
    reserved_cash: Decimal, wait: int, refusals: int, exit_cash_debit_cap: Decimal,
) -> Envelope:
    """Stress the unfilled and filled branches without assuming cash from a sale.

    The candidate mark must bound its value at submission (use at least the
    larger of the known close and limit). The wait must cover the latest
    start of liquidation, including expiry, holding policy and reporting lag.
    """
    if not reserved_cash.is_finite() or reserved_cash <= 0:
        raise ValueError("expected a positive maximum buy debit including fees")
    if not peak.is_finite() or peak < cash + sum(p.close * p.quantity for p in positions):
        raise ValueError("peak must include the portfolio's current equity before the buy")
    with_buy = (*positions, candidate)
    # Keep pre-buy cash in the upper bound even if shares become visible later.
    peak_with_buy = cash + sum(p.close * p.quantity for p in with_buy)
    return serial_exit_envelope(
        with_buy, cash=cash, peak=max(peak, peak_with_buy), wait=wait, refusals=refusals,
        exit_cash_debit_cap=exit_cash_debit_cap + reserved_cash,
    )


def blocked_exit_witness(
    positions: tuple[Position, ...], *, cash: Decimal, peak: Decimal, horizon: int,
) -> BlockedExitWitness | None:
    """Find a breach when one lock-down stock occupies the sole sell slot."""
    if not positions or not 1 <= horizon <= 60:
        raise ValueError("expected a portfolio and one to sixty refused openings")
    serial_exit_envelope(positions, cash=cash, peak=peak, wait=0, refusals=0,
                         exit_cash_debit_cap=Decimal(0))
    first = positions[0].symbol
    breaches = []
    for rise_days in range(horizon):
        prices = [position.close for position in positions]
        high = peak
        for day in range(1, horizon + 1):
            prices = _witness_prices(positions, prices, day, rise_days)
            equity = cash + sum(p.quantity * px for p, px in zip(positions, prices, strict=True))
            high = max(high, equity)
            if equity < high * (1 - MAX_DRAWDOWN):
                breaches.append(BlockedExitWitness(first, rise_days, day, high, equity,
                                                   1 - equity / high))
                break
    return min(breaches, key=lambda row: (row.refused_openings, row.rises_before_reversal),
               default=None)


def rotate_after_refusal(
    positions: tuple[Position, ...], *, cash: Decimal, peak: Decimal, witness: BlockedExitWitness,
) -> RotationResult:
    """Retry the same synthetic tape while rotating the one sell slot after refusals."""
    if not positions or positions[0].symbol != witness.first_symbol:
        raise ValueError("the initial order must match the blocked-exit witness")
    remaining = deque(range(len(positions)))
    prices = [p.close for p in positions]
    fees = build_fee_model(fee_model_version="a_share_cost_v1", slippage_bps=Decimal(0))
    sells = []
    drawdown = Decimal(0)
    for day in range(1, witness.refused_openings + 1):
        active = remaining.popleft()  # Chosen before observing this opening.
        prices = _witness_prices(positions, prices, day, witness.rises_before_reversal)
        before = cash + sum(positions[i].quantity * prices[i] for i in (*remaining, active))
        peak = max(peak, before)
        drawdown = max(drawdown, 1 - before / peak)
        if active and day <= witness.rises_before_reversal:
            p, price = positions[active], prices[active]
            quote = fees.apply(reference_price=price, quantity=p.quantity, side="sell",
                               symbol=p.symbol, security_type="stock")
            cash += price * p.quantity - quote.total_fee
            drawdown = max(drawdown, 1 - (before - quote.total_fee) / peak)
            sells.append(StressSale(day, p.symbol, p.quantity, price, quote.total_fee, cash))
        else:
            remaining.append(active)
    return RotationResult(drawdown, tuple(sells), tuple(positions[i].symbol for i in remaining))


def compare(positions: tuple[Position, ...], cash: Decimal, peak: Decimal) -> list[dict]:
    """Compare orders for the small portfolio used in this research."""
    if not 1 <= len(positions) <= 4:
        raise ValueError("the order comparison requires one to four stocks")
    plan = []
    for wait, refusals in ((0, 0), (1, 1), (1, 3), (3, 3), (1, 5), (1, 30)):
        settings = dict(cash=cash, peak=peak, wait=wait, refusals=refusals,
                        exit_cash_debit_cap=Decimal("5.01") * len(positions))
        listed = serial_exit_envelope(positions, **settings)
        best = min(
            (serial_exit_envelope(order, **settings) for order in permutations(positions)),
            key=lambda row: (row.peak_ceiling, tuple(slot.symbol for slot in row.slots)),
        )
        plan.append({
            "wait": wait, "refusals_per_stock": refusals,
            "as_listed": asdict(listed), "best_order": asdict(best),
            "inside_limit_under_assumptions": best.drawdown_ceiling < MAX_DRAWDOWN,
        })
    return plan


def main() -> None:
    payload = json.load(sys.stdin, parse_float=Decimal)
    positions = tuple(Position(row["symbol"], row["quantity"], Decimal(row["close"]))
                      for row in payload["positions"])
    cash, peak = Decimal(payload["cash"]), Decimal(payload["peak"])
    envelopes = compare(positions, cash, peak)
    stresses = {}
    for p in positions:
        order = (p, *(other for other in positions if other != p))
        witness = blocked_exit_witness(order, cash=cash, peak=peak, horizon=35)
        if witness:
            rotation = rotate_after_refusal(order, cash=cash, peak=peak, witness=witness)
            stresses[p.symbol] = {"keep_retrying": asdict(witness), "rotate": asdict(rotation)}
    result = {"envelopes": envelopes, "witness_by_first_symbol": stresses}
    print(json.dumps(result, default=str, indent=2))


if __name__ == "__main__":
    main()
