"""Independent historical-yield selection and sell-side price impact experiments."""

from dataclasses import dataclass
from types import MappingProxyType, SimpleNamespace

from scripts.research import (
    income_impact as impact,
    income_valuation as valuation,
    pure_stock_signals as signals,
    replay_pure_stock as pure,
)

ARMS = (*valuation.ARMS, *impact.ARMS)


@dataclass(frozen=True, slots=True)
class Menu(pure.Menu):
    valuation: valuation.ValuationDay
    impact: impact.ImpactDay

    def values(self):
        # Upstream execution needs every potentially held name to request its daily bars.
        return (*pure.Menu.values(self), *(self.valuation.queues[k] for k in valuation.ARMS))


class Selection(signals.Signals):
    """Original daily vacancy policy, also tracking fills without valid year-end evidence."""

    def __init__(self, name):
        if name not in valuation.ARMS:
            raise ValueError("unknown valuation policy")
        super().__init__("exit_daily")
        self.name = name
        self._missing = ()
        self.unvalued = []

    def decide(self, book, market, menu, equity):
        if menu.valuation.day != market.day or self._missing:
            raise ValueError("misaligned valuation session")
        view = SimpleNamespace(day=menu.day, close={"income": menu.valuation.queues[self.name]})
        targets = super().decide(book, market, view, equity)
        if targets:
            self._missing = tuple(
                s
                for s in menu.valuation.missing[self.name]
                if s in targets and s not in book.holdings
            )
        return targets

    def opened(self, book, market, buys, sells, first):
        before = len(self.entries)
        super().opened(book, market, buys, sells, first)
        for signal, _, symbol, *_ in self.entries[before:]:
            if symbol in self._missing:
                self.unvalued.append((signal, symbol))
                book.audit["unvalued_entries"] += 1
        self._missing = ()

    def finish(self, book):
        journal = super().finish(book)
        return dict(journal, unvalued=self.unvalued)


def policy(name):
    return impact.policy(name) if name in impact.ARMS else Selection(name)


def verify(menus, proof):
    if not menus or any(
        day != m.day or day != m.valuation.day or day != m.impact.day for day, m in menus.items()
    ):
        raise ValueError("wrong date for valuation or price impact")
    if any(
        m.valuation.original != tuple(p.symbol for p in m.close["income"]) for m in menus.values()
    ):
        raise ValueError("reconstructed income queue changed")
    valuation.verify({day: m.valuation for day, m in menus.items()}, proof["valuation"])
    impact.verify({day: m.impact for day, m in menus.items()}, proof["impact"], menus)


def validate_proof(proof):
    if set(proof) != {"valuation", "impact"}:
        raise ValueError("unexpected valuation or price impact evidence")
    valuation.validate_proof(proof["valuation"])
    impact.validate_proof(proof["impact"])


def combine(menus, prices, moves):
    ranks, price_proof = prices
    risks, risk_proof = moves
    if list(ranks) != list(menus) or list(risks) != list(menus):
        raise ValueError("different source and candidate calendars")
    joint = MappingProxyType(
        {d: Menu(m.day, m.old, m.close, m.previous, ranks[d], risks[d]) for d, m in menus.items()}
    )
    proof = dict(valuation=price_proof, impact=risk_proof)
    verify(joint, proof)
    return joint, proof


def prepare(history, menus):
    prices = valuation.prepare(history, progress=pure._progress("valuation"))
    return combine(menus, prices, impact.prepare(history, menus))
