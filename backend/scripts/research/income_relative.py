"""Independent relative-entry and cash-payout policies on the original income universe."""

from dataclasses import dataclass
from types import MappingProxyType, SimpleNamespace

from scripts.research import (
    income_beta as beta,
    income_impact as impact,
    income_payout as payout,
    pure_stock_signals as signals,
    replay_pure_stock as pure,
)

ARMS = (*beta.ARMS, *payout.ARMS)


@dataclass(frozen=True, slots=True)
class Menu(pure.Menu):
    market_gate: beta.BetaDay
    impact_window: tuple[impact.ImpactDay, ...]

    @property
    def impact(self):
        return self.impact_window[-1]

    def values(self):
        # A stock can pass the new gate despite a negative absolute return.
        return (*pure.Menu.values(self), *(self.market_gate.queues[k] for k in beta.ARMS))


class Relative(signals.Signals):
    """Apply the alternative gate only while buying a new position."""

    def __init__(self, name):
        if name not in beta.ARMS:
            raise ValueError("unknown market gate")
        super().__init__("exit_daily")
        self.name = name

    def decide(self, book, market, menu, equity):
        if menu.market_gate.day != market.day:
            raise ValueError("wrong date for 60-session comparison")
        queue = menu.market_gate.queues[self.name]
        view = SimpleNamespace(day=menu.day, close={"income": queue})
        return super().decide(book, market, view, equity)


def policy(name):
    return payout.policy(name) if name in payout.ARMS else Relative(name)


def validate_proof(proof):
    if set(proof) != {"beta", "impact"}:
        raise ValueError("unexpected relative-entry or dividend inputs")
    beta.validate_proof(proof["beta"])
    impact.validate_proof(proof["impact"])


def verify(menus, proof):
    daily, prices = {}, {}
    prior = ()
    for day, menu in menus.items():
        if (
            not menu.impact_window
            or menu.day != day
            or menu.market_gate.day != day
            or menu.impact.day != day
            or menu.impact_window[:-1] != prior
        ):
            raise ValueError("misaligned relative gate or dividend history")
        daily[day] = menu.market_gate
        prices[day] = menu.impact
        prior = menu.impact_window[-impact.WINDOW :]
    beta.verify(daily, menus, proof["beta"])
    impact.verify(prices, proof["impact"], menus)


def combine(menus, ranks, moves):
    gates, gate_proof = ranks
    prices, prices_proof = moves
    if not menus or list(gates) != list(menus) or list(prices) != list(menus):
        raise ValueError("different relative-entry and price calendars")
    # A reset changes the account, never the availability of past closing quotations.
    sessions = tuple(prices.values())
    joined = MappingProxyType(
        {
            d: Menu(
                d, m.old, m.close, m.previous, gates[d], sessions[max(0, i - impact.WINDOW) : i + 1]
            )
            for i, (d, m) in enumerate(menus.items())
        }
    )
    proof = dict(beta=gate_proof, impact=prices_proof)
    verify(joined, proof)
    return joined, proof


def prepare(history, menus):
    ranks = beta.prepare(history, menus, progress=pure._progress("relative"))
    return combine(menus, ranks, impact.prepare(history, menus))
