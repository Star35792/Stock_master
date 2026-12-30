"""Apply the two-close income risk review to the verified pure-stock account ledger."""

from collections import deque
from dataclasses import asdict

from app.strategies.income_risk import SEPARATION, Decision, Entry, Mark, review
from scripts.research import mixed_cash_orders as orders
from scripts.research.pure_stock_signals import Signals

NAME = "exit_income_risk"


def _terms(menu, symbol):
    row = menu.close.watch.get(symbol)
    return (row.volatility, row.yield_score) if row is not None else (None, None)


class RiskExit(Signals):
    """Use H for all entries, even when the stock has just been sold."""

    def __init__(self):
        super().__init__("exit_daily")
        self._proposed = {}
        self._submitted = {}
        self._held = {}
        self._seen = set()
        self.anchors = []

    def _check_orders(self, book):
        actual = tuple(order for order in book.pending if order.quantity > 0)
        if self._proposed or actual != tuple(order for order, _ in self._submitted.values()):
            raise ValueError("risk purchases changed after reservation")

    def opened(self, book, market, buys, sells, first):
        self._check_orders(book)
        before = len(self.entries)
        super().opened(book, market, buys, sells, first)
        for symbol in sells:
            del self._held[symbol]
        for signal, opened, symbol, n, _ in self.entries[before:]:
            order, terms = self._submitted[symbol]
            if (
                order.signal != signal
                or order.quantity != n
                or buys[symbol] != n
                or book.holdings[symbol] != n
                or symbol in self._held
            ):
                raise ValueError("risk entry does not match the frozen purchase")
            entry = Entry(symbol, signal, opened, self.budget.weight, *terms)
            self._held[symbol] = (entry, deque(maxlen=SEPARATION))
            self.anchors.append(asdict(entry))
            book.audit["risk_reentries"] += symbol in self._seen
            book.audit["risk_missing_anchors"] += entry.limits is None
            self._seen.add(symbol)
        # Rejected orders never create anchors. A later purchase will have its own terms.
        self._submitted = {}

    def decide(self, book, market, menu, equity):
        day = market.day
        if day != menu.day or day != book.days[-1] or book.tariffs != orders.HUAXIN:
            raise ValueError("unmatched risk session or fee basis")
        if self._held.keys() != book.holdings.keys() or self._proposed or self._submitted:
            raise ValueError("unreconciled risk holdings or pending purchases")
        session = len(book.days) - 1
        for symbol in sorted(book.holdings):
            if symbol in self.live:
                continue
            entry, history = self._held[symbol]
            if history:
                if history[-1].session + 1 != session or history[-1].day >= day:
                    raise ValueError("missing or repeated holding close")
            elif day != entry.opened:
                raise ValueError("missing or repeated holding close")
            current = Mark(
                symbol,
                session,
                day,
                book.holdings[symbol],
                book.prices[symbol],
                equity,
                *_terms(menu, symbol),
            )
            previous = history[0] if len(history) == SEPARATION else None
            decision = review(entry, current, previous)
            history.append(current)
            if decision == Decision.MISSING:
                book.audit["risk_missing_observations"] += 1
                continue
            book.audit["risk_evaluated"] += 1
            if decision in (Decision.WATCH, Decision.EXIT):
                book.audit["risk_breaches"] += 1
            if decision == Decision.EXIT:
                self._start(
                    book,
                    day,
                    symbol,
                    "risk_budget",
                    dict(anchor=asdict(entry), previous=asdict(previous), current=asdict(current)),
                    (session - book.setup.offset) % book.setup.interval == 0,
                )
        plan = super().decide(book, market, menu, equity)
        if plan:
            self._proposed = {s: _terms(menu, s) for s in plan if s not in book.holdings}
        return plan

    def frozen(self, book, market):
        super().frozen(book, market)
        self._submitted = {
            order.symbol: (order, self._proposed[order.symbol])
            for order in book.pending
            if order.quantity > 0
        }
        self._proposed = {}

    def finish(self, book):
        self._check_orders(book)
        journal = super().finish(book)
        if (
            len(self.anchors) != len(self.entries)
            or len(self.anchors) != len(self._held) + book.audit["exit_fills"]
            or self._held.keys() != book.holdings.keys()
        ):
            raise ValueError("incomplete risk entry journal")
        return dict(journal, anchors=self.anchors)


def policy() -> RiskExit:
    return RiskExit()
