"""High dividend yield followed by a long or short cash-adjusted variance screen."""

from collections import deque
from collections.abc import Mapping, Sequence, Set
from fractions import Fraction
from heapq import nsmallest
from typing import NamedTuple

from app.strategies.income_impact import Quote

LONG = 240
SHORT = 20
HIGH_YIELD = 75
LOW_VARIANCE = 50
LIMIT = 16


class Risk(NamedTuple):
    long: Fraction
    short: Fraction


def high_yield(ranks: Mapping[str, int]) -> tuple[str, ...]:
    """Use only observed dividend ranks, zero best, before any history exclusions."""
    return tuple(nsmallest(HIGH_YIELD, ranks, key=lambda s: (ranks[s], s)))


class _Window:
    def __init__(self, size):
        self.size = size
        self.terms = deque()
        self.total = self.squares = Fraction()

    def add(self, move, square):
        if len(self.terms) == self.size:
            old, old_square = self.terms.popleft()
            self.total -= old
            self.squares -= old_square
        self.terms.append((move, square))
        self.total += move
        self.squares += square

    def variance(self):
        n = self.size
        return (n * self.squares - self.total * self.total) / (n * n)


def risks(quotes: Sequence[Quote | None], targets: set[int]) -> dict[int, Risk | None]:
    """Calculate both population variances only on requested closes of a dense calendar."""
    if any(type(i) is not int or not LONG <= i < len(quotes) for i in targets):
        raise ValueError("each target needs 241 consecutive calendar positions")
    result = {}
    long, short = _Window(LONG), _Window(SHORT)
    for i in range(1, len(quotes)):
        previous, today = quotes[i - 1], quotes[i]
        if previous is None or today is None or today.amount_fen is None:
            # A valid close without turnover may anchor the next return.
            long, short = _Window(LONG), _Window(SHORT)
        else:
            n, d = today.cash_per_share.as_integer_ratio()
            move = Fraction(
                (today.close_fen - previous.close_fen) * d + 100 * n,
                previous.close_fen * d,
            )
            square = move * move
            long.add(move, square)
            short.add(move, square)
        if i in targets:
            result[i] = Risk(long.variance(), short.variance()) if len(long.terms) == LONG else None
    return result


def select(
    ordered: tuple[str, ...], observed: Mapping[str, Risk], positive: Set[str]
) -> tuple[tuple[str, ...], ...]:
    """G, R and U use the same fully observed names and the same final trend gate."""
    if (
        len(ordered) > HIGH_YIELD
        or len(set(ordered)) != len(ordered)
        or not observed.keys() <= set(ordered)
        or any(
            not isinstance(risk, Risk) or any(not isinstance(x, Fraction) or x < 0 for x in risk)
            for risk in observed.values()
        )
    ):
        raise ValueError("invalid high-yield candidates or risk coverage")
    complete = [s for s in ordered if s in observed]

    def entries(window):
        names = complete
        if window is not None and len(complete) > LOW_VARIANCE:
            low = sorted(complete, key=lambda s: (observed[s][window], s))[:LOW_VARIANCE]
            kept = set(low)
            names = [s for s in complete if s in kept]
        return tuple(s for s in names[:LIMIT] if s in positive)

    return entries(0), entries(None), entries(1)
