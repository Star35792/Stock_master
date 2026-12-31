"""Two isolated deviations from H, registered before replay in 20261229-0705."""

from dataclasses import replace
from types import MappingProxyType

from scripts.research import lake_replay_audit as audit

HOLD = "review_cash"
SELECT = "stable_priority"
NAMES = (*audit.CONTROL, HOLD, SELECT)
PLAN = "20261229-0705-lake-pure-freeze"
VERSION = "pure_cash_review_v1"


def reorder(menu):
    """Stable partition, using only the two frozen closes and completed cash years."""
    original = menu.close["income"]
    if menu.previous is None:
        return original
    preferred, other = [], []
    for pick in original:
        row = menu.close.watch.get(pick.symbol)
        amounts = row.annual_cash if row else None
        if (
            pick.symbol in menu.previous
            and amounts is not None
            and amounts[0] <= amounts[1] <= amounts[2]
        ):
            preferred.append(pick)
        else:
            other.append(pick)
    return tuple(preferred + other)


class Review(audit.base.signals.Signals):
    def __init__(self):
        super().__init__("exit_daily")
        self.bought = {}
        self.exited = {}

    def opened(self, book, market, buys, sells, first):
        super().opened(book, market, buys, sells, first)
        for s in sells:
            self.exited[s] = market.day.year
            self.bought.pop(s)
        for s in buys:
            self.bought[s] = market.day.year

    def decide(self, book, market, menu, equity):
        day = market.day
        age = len(book.days) - 1 - book.setup.offset
        for s in sorted(book.holdings):
            if s in self.live or self.bought[s] >= day.year:
                continue
            row = menu.close.watch.get(s)
            if (
                not row
                or row.annual_cash is None
                or row.conservative is None
                or row.peer_yield is None
            ):
                book.audit["review_insufficient"] += 1
                continue
            book.audit["review_observed"] += 1
            if row.annual_cash[-1] < min(row.annual_cash[:2]) and row.conservative < row.peer_yield:
                self._start(
                    book,
                    day,
                    s,
                    "cash_below_peers",
                    dict(
                        annual_cash=row.annual_cash,
                        held_since_year=self.bought[s],
                        yield_ratio=str(row.conservative),
                        peers=str(row.peer_yield),
                    ),
                    age % book.setup.interval == 0,
                )
        queue = tuple(p for p in menu.close["income"] if self.exited.get(p.symbol) != day.year)
        book.audit["reentry_deferred"] += len(menu.close["income"]) - len(queue)
        return super().decide(book, market, with_queue(menu, queue), equity)


def with_queue(menu, queue):
    queues = MappingProxyType({**menu.close.queues, "income": queue})
    return replace(menu, close=replace(menu.close, queues=queues))


class Book(audit.AuditedBook):
    def __init__(self, setup, market, *, trace=False):
        super().__init__(setup, market, trace=trace)
        if setup.name == HOLD:
            self.active = Review()
        elif setup.name == SELECT:
            self.active = audit.base.signals.Signals("exit_daily")

    def decision(self, market, candidates, equity):
        if self.setup.name != SELECT:
            return super().decision(market, candidates, equity)
        menu = candidates[SELECT]
        if len(self.holdings) < audit.study.orders.SEATS and len(self.days) > self.setup.offset:
            queue = reorder(menu)
            self.audit["promoted_closes"] += queue != menu.close["income"]
            menu = with_queue(menu, queue)
        return self.active.decide(self, market, menu, equity)
