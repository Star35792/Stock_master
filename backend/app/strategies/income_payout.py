"""One-lot cash-income comparisons using synchronized historical stock returns."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from itertools import pairwise
from typing import NamedTuple

from app.strategies.income_impact import Quote

WINDOW = 60
SCALE = 10**8


def _rate(previous: Quote, today: Quote) -> int:
    """Half up, including negative ties. Both stock prices are in fen, cash in CNY."""
    n, d = today.cash_per_share.as_integer_ratio()
    raw = ((today.close_fen - previous.close_fen) * d + 100 * n) * SCALE
    divisor = previous.close_fen * d
    rounded = (2 * abs(raw) + divisor) // (2 * divisor)
    return -rounded if raw < 0 else rounded


@dataclass(frozen=True, slots=True)
class Position:
    shares: int
    close_fen: int
    annual: Fraction  # Three-year mean per share, in CNY.
    rates: tuple[int, ...]

    @classmethod
    def observe(
        cls,
        shares: int,
        cash: Sequence[Decimal] | None,
        quotes: Sequence[Quote | None],
    ):
        if type(shares) is not int or shares <= 0:
            raise ValueError("expected a positive holding")
        if (
            not cash
            or len(cash) != 3
            or any(not isinstance(x, Decimal) or not x.is_finite() or x <= 0 for x in cash)
            or len(quotes) != WINDOW + 1
            or quotes[0] is None
            or any(q is None or q.amount_fen is None for q in quotes[1:])
        ):
            return None
        rates = tuple(_rate(a, b) for a, b in pairwise(quotes))
        return cls(shares, quotes[-1].close_fen, sum(map(Fraction, cash)) / 3, rates)


class Choice(NamedTuple):
    symbol: str
    annual: Fraction
    loss: int


class Review(NamedTuple):
    annual: Fraction
    loss: int
    zero_candidates: int
    rejected: int
    best: Choice | None


def review(
    holdings: Mapping[str, Position], funded: Collection[str], lot: int, *, control: bool
) -> Review:
    """Loss is in units of 10^-20 CNY². The only rounding is in each stock return."""
    if not holdings or type(lot) is not int or lot <= 0 or not holdings.keys() >= set(funded):
        raise ValueError("expected funded lots in an existing portfolio")
    portfolio = [0] * WINDOW
    income = Fraction()
    for position in holdings.values():
        income += position.annual * position.shares
        value = position.shares * position.close_fen
        for i, rate in zip(range(WINDOW), position.rates, strict=True):
            portfolio[i] += value * rate
    loss = sum(p * p for p in portfolio if p < 0)
    best, score = None, None
    zero = rejected = 0
    if loss:
        for symbol in sorted(funded):
            pos = holdings[symbol]
            new_income = income + lot * pos.annual
            added = lot * pos.close_fen
            new_loss = sum(
                q * q for p, r in zip(portfolio, pos.rates, strict=True) if (q := p + added * r) < 0
            )
            if not new_loss:
                zero += 1
                continue
            if not control and new_income**2 * loss <= income**2 * new_loss:
                rejected += 1
                continue
            # RC ranks on the stock's cash yield. A common fen-to-CNY factor cancels.
            candidate = pos.annual / pos.close_fen if control else new_income**2 / new_loss
            if score is None or candidate > score:
                best, score = Choice(symbol, new_income, new_loss), candidate
    return Review(income, loss, zero, rejected, best)
