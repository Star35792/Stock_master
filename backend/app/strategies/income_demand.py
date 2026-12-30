"""Research entry rule using the close relative to that session's traded average."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from itertools import groupby
from operator import itemgetter

WINDOW = 60


@dataclass(frozen=True, slots=True)
class DailyTrade:
    """One validated unadjusted close and the turnover of the same trading day."""

    close_fen: int
    shares: int
    amount_fen: int

    def __post_init__(self):
        if any(
            type(x) is not int or x <= 0 for x in (self.close_fen, self.shares, self.amount_fen)
        ):
            raise ValueError("expected positive whole fen and shares")

    @property
    def direction(self) -> int:
        gap = self.close_fen * self.shares - self.amount_fen
        return int(gap > 0) - int(gap < 0)


def demand_score(days: Sequence[date], trades: Mapping[date, DailyTrade]) -> int | None:
    """Use exactly the 60 supplied exchange sessions, including the signal close."""
    if (
        len(days) != WINDOW
        or any(type(d) is not date for d in days)
        or any(a >= b for a, b in zip(days[:-1], days[1:], strict=True))
    ):
        raise ValueError("expected a complete ordered exchange calendar")
    if any(day not in trades for day in days):
        return None
    rows = sorted((trades[d].amount_fen, trades[d].direction) for d in days)
    score = start = 0
    for _, ties in groupby(rows, key=itemgetter(0)):
        signs = [q for _, q in ties]
        # Twice the tied mean rank, minus the cross-day mean rank (59).
        score += (2 * start + len(signs) - WINDOW) * sum(signs)
        start += len(signs)
    return score


def entry_symbols(
    symbols: tuple[str, ...], scores: tuple[int | None, ...], *, matched: bool = False
) -> tuple[str, ...]:
    """Preserve input order. The count control takes the first k observable names."""
    if (
        type(matched) is not bool
        or len(symbols) != len(set(symbols))
        or len(symbols) != len(scores)
        or any(not isinstance(s, str) or not s.strip() for s in symbols)
        or any(k is not None and (type(k) is not int or abs(k) > WINDOW**2 // 2) for k in scores)
    ):
        raise ValueError("invalid demand shortlist")
    observed = [(s, k) for s, k in zip(symbols, scores, strict=True) if k is not None]
    positive = tuple(s for s, k in observed if k > 0)
    if matched:
        return tuple(s for s, _ in observed[: len(positive)])
    return positive
