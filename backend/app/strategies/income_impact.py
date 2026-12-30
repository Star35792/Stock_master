"""Compare down-day and up-day price moves, with and without turnover normalization."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from math import prod
from statistics import median
from typing import NamedTuple

BLOCK = 20
WINDOW = 3 * BLOCK


@dataclass(frozen=True, slots=True)
class Quote:
    """One verified close. The first of 61 closes need not supply turnover."""

    close_fen: int
    amount_fen: int | None
    cash_per_share: Decimal = Decimal()

    def __post_init__(self):
        if (
            type(self.close_fen) is not int
            or self.close_fen <= 0
            or (
                self.amount_fen is not None
                and (type(self.amount_fen) is not int or self.amount_fen <= 0)
            )
            or not isinstance(self.cash_per_share, Decimal)
            or not self.cash_per_share.is_finite()
            or self.cash_per_share < 0
        ):
            raise ValueError("invalid impact price, turnover or cash dividend")


class Gap(StrEnum):
    WARMUP = "warmup"
    MISSING = "missing"
    ONE_SIDED = "one_sided"


class Comparison(NamedTuple):
    down_days: int
    up_days: int
    down_impact: Fraction
    up_impact: Fraction
    down_move: Fraction
    up_move: Fraction


class Review(NamedTuple):
    gross: Fraction
    blocks: tuple[Comparison, ...]
    impact: bool
    move: bool

    @classmethod
    def combine(cls, parts):
        # All accounts looking at this symbol and date share the exact comparison.
        gross = prod(p[0] for p in parts)
        blocks = tuple(p[1] for p in parts)
        return cls(
            gross,
            blocks,
            gross < 1 and all(b.down_impact > b.up_impact for b in blocks),
            gross < 1 and all(b.down_move > b.up_move for b in blocks),
        )

    def exit(self, *, control: bool) -> bool:
        return self.move if control else self.impact


def _move(previous: Quote | None, today: Quote | None):
    if previous is None or today is None or today.amount_fen is None:
        return None
    # Fen for both prices, CNY for the cash per share and the impact denominator.
    gross = (today.close_fen + 100 * Fraction(today.cash_per_share)) / previous.close_fen
    size = abs(gross - 1)
    return gross, size, size * 100 / today.amount_fen


def _block(moves):
    if None in moves:
        return Gap.MISSING
    down = [m for m in moves if m[0] < 1]
    up = [m for m in moves if m[0] > 1]
    if not down or not up:
        return Gap.ONE_SIDED
    comparison = Comparison(
        len(down),
        len(up),
        median(m[2] for m in down),
        median(m[2] for m in up),
        median(m[1] for m in down),
        median(m[1] for m in up),
    )
    return prod(m[0] for m in moves), comparison


def reviews(quotes: Sequence[Quote | None]) -> Iterator[Review | Gap]:
    """One output per opening session. Never compress missing days or reuse future prices."""
    moves, blocks = [], []
    for i, quote in enumerate(quotes):
        if i:
            moves.append(_move(quotes[i - 1], quote))
        if i >= BLOCK:
            blocks.append(_block(moves[-BLOCK:]))
        if i < WINDOW:
            yield Gap.WARMUP
            continue
        # Each twenty-return block is computed once, then shared by adjacent windows.
        parts = blocks[-2 * BLOCK - 1], blocks[-BLOCK - 1], blocks[-1]
        if Gap.MISSING in parts:
            yield Gap.MISSING
        elif Gap.ONE_SIDED in parts:
            yield Gap.ONE_SIDED
        else:
            yield Review.combine(parts)
