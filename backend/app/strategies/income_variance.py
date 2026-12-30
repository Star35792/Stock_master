"""One-lot sizing against whole-account variance or a fixed invested fraction."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from functools import lru_cache
from itertools import chain, pairwise
from math import sumprod
from typing import NamedTuple, Self

from app.market.cash_trading import LOT
from app.strategies.income_impact import Quote
from app.strategies.income_payout import SCALE, WINDOW, _rate

SEATS = 8
YEAR = 240
FEN = 100


@dataclass(frozen=True, slots=True)
class Series:
    close_fen: int
    rates: tuple[int, ...]

    def __post_init__(self):
        if (
            type(self.close_fen) is not int
            or self.close_fen <= 0
            or not isinstance(self.rates, tuple)
            or len(self.rates) != WINDOW
            or any(type(r) is not int for r in self.rates)
        ):
            raise ValueError("expected a positive close and 60 fixed-point returns")

    @classmethod
    def observe(cls, quotes: Sequence[Quote | None]) -> Self | None:
        if (
            len(quotes) != WINDOW + 1
            or quotes[0] is None
            or any(q is None or q.amount_fen is None for q in quotes[1:])
        ):
            return None
        return cls(quotes[-1].close_fen, tuple(_rate(a, b) for a, b in pairwise(quotes)))


class Assessment(NamedTuple):
    side: str
    before: Fraction
    after: Fraction | None
    symbol: str | None


@lru_cache(maxsize=2048)
def _risk(positions: tuple[tuple[int, Series], ...]):
    """Return N² times population variance and its one-lot linear and quadratic terms."""
    values = tuple(n * s.close_fen for n, s in positions)
    scenarios = zip(*(s.rates for _, s in positions), strict=True)
    pnl = tuple(sumprod(values, rates) for rates in scenarios)
    total = sum(pnl)
    centered = tuple(WINDOW * x - total for x in pnl)
    base = sumprod(pnl, centered)
    changes = []
    for _, s in positions:
        # Var(P ± L) = Var(P) ± 2 Cov(P, L) + Var(L). All terms share one denominator.
        lot = LOT * s.close_fen
        linear = 2 * lot * sumprod(centered, s.rates)
        square = lot**2 * (WINDOW * sumprod(s.rates, s.rates) - sum(s.rates) ** 2)
        changes.append((linear, square))
    return base, tuple(changes)


def assess(
    equity: Decimal,
    holdings: Mapping[str, int],
    series: Mapping[str, Series],
    buys: set[str],
    cuts: set[str],
    *,
    cash_control: bool,
) -> Assessment:
    """Use the current equity for both sides of the comparison, before execution costs."""
    if (
        not isinstance(equity, Decimal)
        or not equity.is_finite()
        or equity <= 0
        or type(cash_control) is not bool
        or len(holdings) != SEATS
        or holdings.keys() != series.keys()
        or any(type(n) is not int or n <= 0 for n in holdings.values())
        or any(not isinstance(s, Series) for s in series.values())
        or any(k not in holdings for k in chain(buys, cuts))
    ):
        raise ValueError("expected positive equity, eight complete positions and eligible subsets")
    names = sorted(holdings)
    positions = tuple((holdings[k], series[k]) for k in names)
    num, den = equity.as_integer_ratio()
    if cash_control:
        base = sum(n * s.close_fen for n, s in positions)
        changes = tuple((LOT * s.close_fen, 0) for _, s in positions)
        multiplier, divisor = den, FEN * num
        lower, goal, upper, units = 70, 80, 90, 100
    else:
        base, changes = _risk(positions)
        multiplier, divisor = YEAR * den**2, (WINDOW * SCALE * FEN * num) ** 2
        lower, goal, upper, units = 8**2, 10**2, 12**2, 100**2

    before = Fraction(base * multiplier, divisor)
    # Compare all distances at the same scale. Reduce fractions only for reported values.
    value = base * multiplier * units
    if lower * divisor <= value <= upper * divisor:
        return Assessment("hold", before, None, None)
    side, sign, allowed = ("add", 1, buys) if value < lower * divisor else ("cut", -1, cuts)
    best = abs(value - goal * divisor)
    chosen = after = None
    for symbol, (linear, square) in zip(names, changes, strict=True):
        if symbol not in allowed or (sign < 0 and holdings[symbol] < 2 * LOT):
            continue
        candidate = (base + sign * linear + square) * multiplier
        distance = abs(candidate * units - goal * divisor)
        if distance < best:
            best, chosen, after = distance, symbol, candidate
    return Assessment(side, before, None if after is None else Fraction(after, divisor), chosen)
