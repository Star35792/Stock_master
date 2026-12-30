"""Prioritize the most balanced members of the frozen income shortlist."""

from dataclasses import replace
from fractions import Fraction
from types import MappingProxyType

from scripts.research import mixed_cash_orders as orders, pure_stock_signals as signals
from scripts.research.mixed_candidate_queue import Pick
from scripts.research.pure_stock_selection import Close

NAME = "balanced_income"


def _percentile(rank: int | None, size: int) -> Fraction:
    """Ranks are twice the zero-based mean rank. A singleton has no comparison."""
    last = 2 * (size - 1)
    if type(rank) is not int or not 0 <= rank <= last:
        raise ValueError("invalid income rank")
    return Fraction(rank, last) if last else Fraction(1)


def score(close: Close, symbol: str) -> Fraction:
    """Worst of the three close-time percentiles, with absent yield at the bottom."""
    if (
        type(close.eligible) is not int
        or type(close.dividends) is not int
        or not 0 <= close.dividends <= close.eligible
    ):
        raise ValueError("invalid income pool sizes")
    row = close.watch.get(symbol)
    if row is None or (row.yield_rank is None) != (row.yield_score is None):
        raise ValueError("inconsistent income observation")
    return max(
        _percentile(row.vol_rank, close.eligible),
        _percentile(row.liq_rank, close.eligible),
        _percentile(row.yield_rank, close.dividends) if row.yield_rank is not None else Fraction(1),
    )


def reorder(close: Close) -> tuple[Pick, ...]:
    """Sort only after the original cutoff and trend gate. Preserve H order on ties."""
    return tuple(sorted(close["income"], key=lambda pick: score(close, pick.symbol)))


class Selection(signals.Signals):
    def __init__(self):
        super().__init__("exit_daily")

    def decide(self, book, market, menu, equity):
        if len(book.days) <= book.setup.offset or len(book.holdings) >= orders.SEATS:
            return super().decide(book, market, menu, equity)

        close = menu.close
        original, queue = close["income"], reorder(close)
        changed = queue != original
        if changed:
            queues = MappingProxyType({**close.queues, "income": queue})
            menu = replace(menu, close=replace(close, queues=queues))
        plan = super().decide(book, market, menu, equity)

        # Compare only fresh targets on the same holdings and cash, before freezing orders.
        targets_changed = names_changed = False
        if changed:
            baseline = signals._entries(book, market, equity, original)
            actual = {s: t for s, t in (plan or {}).items() if s not in book.holdings}
            targets_changed = actual != baseline
            names_changed = actual.keys() != baseline.keys()
        audit = book.audit
        audit["balanced_closes"] += 1
        audit["balanced_candidates"] += len(queue)
        audit["balanced_missing_yield"] += sum(
            close.watch[pick.symbol].yield_rank is None for pick in queue
        )
        audit["balanced_thin_pool"] += close.dividends < 2
        audit["balanced_reordered"] += changed
        audit["balanced_targets_changed"] += targets_changed
        audit["balanced_names_changed"] += names_changed
        return plan
