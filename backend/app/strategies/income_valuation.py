"""Ex-post research. Compare a current dividend yield to its own historical level."""

from collections.abc import Mapping
from decimal import Decimal
from fractions import Fraction
from heapq import nsmallest
from statistics import median
from typing import NamedTuple


class Basis(NamedTuple):
    """Numerators for Q, N, P and Y. They stay fixed while the three years stay fixed."""

    relative: Fraction
    average: Fraction
    price: Fraction
    latest: Fraction

    def at(self, close: Decimal) -> tuple[Fraction, ...]:
        if not isinstance(close, Decimal) or not close.is_finite() or close <= 0:
            raise ValueError("invalid current raw close")
        price = Fraction(close)
        return tuple(value / price for value in self)


def basis(annual: tuple[Decimal, ...], prices_fen: tuple[int, ...]) -> Basis:
    """Three closed calendar years, oldest first, on the same per-share basis."""
    if (
        len(annual) != 3
        or len(prices_fen) != 3
        or any(not isinstance(d, Decimal) or not d.is_finite() or d <= 0 for d in annual)
        or any(type(p) is not int or p <= 0 for p in prices_fen)
    ):
        raise ValueError("expected three positive payouts and three year-end closes in fen")
    cash = tuple(map(Fraction, annual))
    prices = tuple(Fraction(p, 100) for p in prices_fen)
    normal = median(d / p for d, p in zip(cash, prices, strict=True))
    return Basis(cash[-1] / normal, sum(cash) / 3, median(prices), cash[-1])


def shortlist(
    risk_and_liquidity: Mapping[str, int], valuation: Mapping[str, int], positive: set[str]
) -> tuple[str, ...]:
    """All inputs are twice-ranks. A missing third term gets the full pool's last place."""
    last = 2 * (len(risk_and_liquidity) - 1)
    head = nsmallest(
        16,
        risk_and_liquidity,
        key=lambda s: (risk_and_liquidity[s] + valuation.get(s, last), s),
    )
    return tuple(s for s in head if s in positive)
