"""Causal timing overlays for one close. No order, holding or market access."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from math import gcd
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from scripts.research.main_board_price_panel import Stock

VERSION = "mixed_timing_policy_v1"
REVIEW = 20


@dataclass(frozen=True, slots=True)
class Signal:
    day: date
    n: int
    up20: int
    up60: int
    paired: int
    prior_up: int
    current_up: int

    def __post_init__(self):
        counts = (self.n, self.up20, self.up60, self.paired, self.prior_up, self.current_up)
        if (
            type(self.day) is not date or any(type(x) is not int or x < 0 for x in counts)
            or max(self.up20, self.up60, self.paired) > self.n
            or max(self.prior_up, self.current_up) > self.paired
            or self.current_up > self.up60 or self.paired-self.current_up > self.n-self.up60
        ):
            raise ValueError("inconsistent timing counts or close date")


def observe(day: date, stocks: Iterable["Stock"]) -> Signal:
    """Compress just today's main-board panel before ranking or selecting any holdings."""
    n = up20 = up60 = paired = prior_up = current_up = 0
    seen = set()
    for stock in stocks:
        symbol = stock.symbol
        if (
            not isinstance(symbol, str) or not symbol.strip() or symbol in seen
            or type(stock.liquid) is not bool
        ):
            raise ValueError("invalid or duplicate timing observation")
        seen.add(symbol)
        if not stock.liquid:
            continue
        fast, slow, prior = stock.momentum_20, stock.momentum_60, stock.lagged_60
        if any(v is not None and (not isinstance(v, Decimal) or not v.is_finite())
               for v in (fast, slow, prior)):
            raise ValueError("non-decimal or invalid trailing return")
        if fast is None or slow is None:
            if prior is not None:
                raise ValueError("lagged return without a complete current window")
            continue
        n += 1
        up20 += fast > 0
        up60 += slow > 0
        if prior is not None:
            paired += 1
            prior_up += prior > 0
            current_up += slow > 0
    return Signal(day, n, up20, up60, paired, prior_up, current_up)


@dataclass(frozen=True, slots=True)
class Decision:
    refresh: bool
    multiplier: Decimal | None
    reason: str
    numerator: int | None
    denominator: int | None


def _ratio(num, den):
    with localcontext(prec=28, rounding=ROUND_HALF_EVEN):
        return Decimal(num)/den


def _refresh(reason, num=1, den=1):
    factor = gcd(num, den)
    num, den = num//factor, den//factor
    return Decision(True, _ratio(num, den), reason, num, den)


def _prior(previous, mode):
    if not isinstance(previous, Decision) or previous.refresh is not True:
        raise ValueError("expected the previous refresh for this account")
    p, q = previous.numerator, previous.denominator
    if (
        type(p) is not int or type(q) is not int or q <= 0 or not 0 <= p <= q
        or not isinstance(previous.multiplier, Decimal) or previous.multiplier != _ratio(p, q)
        or mode != "breadth" and p != q
    ):
        raise ValueError("invalid previous timing ratio")
    return p, q


def decide(
    signal: Signal, *, mode: str, elapsed: int, interval: int, previous: Decision | None,
) -> Decision:
    """Elapsed is measured from the original offset, never from an early refresh."""
    if (
        not isinstance(signal, Signal) or mode not in ("base", "breadth", "turn")
        or type(elapsed) is not int or type(interval) is not int or interval not in (20, 60)
    ):
        raise ValueError("invalid timing setup")
    if elapsed < 0:
        if previous is not None:
            raise ValueError("prior exposure before the start offset")
        return Decision(False, None, "waiting", None, None)
    if elapsed == 0 and previous is not None:
        raise ValueError("initial decision cannot inherit another account")
    scheduled = elapsed % interval == 0
    if scheduled and mode != "breadth":
        return _refresh("scheduled")
    if not scheduled:
        p, q = _prior(previous, mode)
        hold = replace(previous, refresh=False, reason="hold")
        if mode == "base" or elapsed % REVIEW:
            return hold
    if mode == "turn":
        if not signal.paired:
            raise ValueError("missing paired stock breadth")
        then = 2*signal.prior_up > signal.paired
        now = 2*signal.current_up > signal.paired
        if then != now:
            return _refresh("turn_up" if now else "turn_down")
        return hold

    den = signal.n
    if not den:
        raise ValueError("missing common stock breadth")
    num = min(den, 2*max(signal.up20, signal.up60))
    if scheduled:
        return _refresh("scheduled", num, den)
    if num == 0 and p:
        return _refresh("zero", num, den)
    if num == den and p < q:
        return _refresh("recovery")
    if 8*abs(num*q-p*den) >= q*den:
        return _refresh("one_seat", num, den)
    return hold
