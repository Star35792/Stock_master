"""Join low-volatility candidates without changing the H queue used to value replacements."""

from dataclasses import dataclass
from types import MappingProxyType, SimpleNamespace

from scripts.research import (
    income_lowvol as lowvol,
    income_opportunity as opportunity,
    pure_stock_signals as signals,
    replay_pure_stock as pure,
)

ARMS = (*lowvol.ARMS, *opportunity.ARMS)


@dataclass(frozen=True, slots=True)
class Menu(pure.Menu):
    selection: lowvol.LowVolDay

    def values(self):
        return (*pure.Menu.values(self), *(self.selection.queues[k] for k in lowvol.ARMS))


class Selection(signals.Signals):
    """Buy the sequential shortlist with the unchanged eight-seat vacancy policy."""

    def __init__(self, name):
        if name not in lowvol.ARMS:
            raise ValueError("unknown sequential income policy")
        super().__init__("exit_daily")
        self.name = name

    def decide(self, book, market, menu, equity):
        if menu.selection.day != market.day:
            raise ValueError("misaligned low-volatility session")
        queue = menu.selection.queues[self.name]
        view = SimpleNamespace(day=menu.day, close={"income": queue})
        return super().decide(book, market, view, equity)


def policy(name):
    return opportunity.policy(name) if name in opportunity.ARMS else Selection(name)


def verify(menus, proof):
    if not menus or any(
        day != menu.day
        or day != menu.selection.day
        or menu.selection.original != tuple(p.symbol for p in menu.close["income"])
        for day, menu in menus.items()
    ):
        raise ValueError("different trading day or original income shortlist")
    lowvol.verify({d: menu.selection for d, menu in menus.items()}, proof)


def validate_proof(proof):
    lowvol.validate_proof(proof)


def combine(menus, selection):
    ranks, proof = selection
    if list(ranks) != list(menus):
        raise ValueError("different sequential selection calendar")
    joint = MappingProxyType(
        {d: Menu(m.day, m.old, m.close, m.previous, ranks[d]) for d, m in menus.items()}
    )
    verify(joint, proof)
    return joint, proof


def prepare(history, menus):
    return combine(menus, lowvol.prepare(history, progress=pure._progress("lowvol")))
