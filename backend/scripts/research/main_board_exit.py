"""Compare an interim exit with the same 60-session entry and selection policy."""

from collections import Counter
from decimal import Decimal as D
from types import MappingProxyType

from scripts.research import (
    main_board_account as regular,
    match_main_board_starts as paired,
    replay_dynamic_stock_pool as replay,
)


def observations(con, portion):
    """Keep the sign at its observation date, including names outside today's band."""
    days = [d for d, _ in portion]
    if not days or days != sorted(set(days)):
        raise ValueError("unexpected dates")
    source = con.execute("""
        SELECT trade_date, symbol, momentum_60 FROM panel
        WHERE trade_date BETWEEN ? AND ? ORDER BY trade_date,symbol
    """, [days[0], days[-1]])
    seen = {}
    for day, symbol, momentum in source.fetchall():
        if (day, symbol) in seen or (momentum is not None and (
            not isinstance(momentum, D) or not momentum.is_finite()
        )):
            raise ValueError("duplicate or nondecimal factor")
        seen[day, symbol] = None if momentum is None else int(momentum > 0)
    if any(seen.get((d, s), -1) != flag for d, entries in portion for s, flag in entries):
        raise ValueError("changed main-board momentum sign")
    return MappingProxyType(seen), dict(
        start=days[0], end=days[-1], observations=len(seen),
        sha256=replay.digest([(d, s, v) for (d, s), v in seen.items()]),
    )


class Interim:
    """Only generate exits at an observed close. Let the existing order ledger do the rest."""

    def __init__(self, universe, charges):
        super().__init__(universe, charges)
        self.signs = None
        self.started = None
        self.original = set()
        self.exiting = set()
        self.checks = Counter()
        self.events = []

    def allocate(self, d, inputs, weights, guard):
        # A previous signal expires at the next regular decision, after that morning's fills.
        self.checks["replaced"] += sum(self.positions.get(s, 0) > 0 for s in self.exiting)
        self.started = len(self.daily)
        self.original = set(weights)
        self.exiting.clear()
        super().allocate(d, inputs, weights, guard)

    def opening(self, d, inputs, scenario):
        n = len(self.trades)
        super().opening(d, inputs, scenario)
        for trade in self.trades[n:]:
            if trade.symbol not in self.exiting:
                continue
            if (
                trade.side != "sell" or self.positions[trade.symbol] != 0
                or trade.signal_date >= d
            ):
                raise ValueError("interim instruction reopened or failed to liquidate")
            self.checks["sold"] += 1

    def mark(self, d, inputs):
        super().mark(d, inputs)
        if self.started is not None:
            elapsed = len(self.daily)-self.started
            if elapsed in (20, 40):
                self.review(d, inputs, elapsed)

    def review(self, d, inputs, elapsed):
        if self.signs is None or self.pending or elapsed not in (20, 40):
            raise ValueError("unverified review clock or open batch")
        self.checks["review_dates"] += 1
        for s in sorted(self.original - self.exiting):
            if self.positions.get(s, 0) <= 0:
                continue
            self.checks["inspected"] += 1
            key = s, d
            bar = inputs.quotes.get(key)
            sign = self.signs.get((d, s))
            if not bar or key in inputs.marks or key in inputs.suspended_days or bar.is_suspended:
                sign = None
            if sign is None:
                self.checks["unknown"] += 1
            elif sign == 1:
                self.checks["positive"] += 1
            elif sign == 0:
                self.checks["triggered"] += 1
                self.exiting.add(s)
                self.deferred_buys.pop(s, None)
                self.retry_sells[s] = 0
            else:
                raise ValueError("unknown sign")
            self.events.append((d, elapsed, s, sign))

    def verification(self):
        counts = self.checks.copy()
        counts["outstanding"] = sum(self.positions.get(s, 0) > 0 for s in self.exiting)
        if (
            counts["triggered"] != counts["sold"]+counts["replaced"]+counts["outstanding"]
            or counts["inspected"] != counts["unknown"]+counts["positive"]+counts["triggered"]
            or counts["inspected"] != len(self.events)
        ):
            raise ValueError("unreconciled interim decisions")
        return counts


class Basic(Interim, regular.Book):
    pass


class Estimated(Interim, paired.Deferred):
    pass


def account(mode, catalog):
    state = paired.Account(mode, catalog)
    book = Estimated if isinstance(state.book, paired.Deferred) else Basic
    state.book = book(catalog, state.book.costs)
    return state
