"""Combine dated inputs, keeping each entry, exit and periodic control in its own book."""

import re
from dataclasses import dataclass
from types import MappingProxyType, SimpleNamespace

from scripts.research import (
    income_demand as demand,
    income_factor_panel as panel,
    income_risk as risk,
    mixed_cash_orders as orders,
    pure_stock_signals as signals,
    replay_pure_stock as pure,
)

ARMS = (panel.NAME, panel.CONTROL, panel.SCHEDULED, demand.NAME, demand.MATCHED, risk.NAME)


@dataclass(frozen=True, slots=True)
class Menu(pure.Menu):
    factors: panel.FactorDay
    demand: demand.Signal

    def values(self):
        return (*pure.Menu.values(self), self.factors.ranked, self.factors.control)


class Selection(signals.Signals):
    def __init__(self, name):
        super().__init__("exit_daily")
        self.control = name == panel.CONTROL

    def decide(self, book, market, menu, equity):
        if menu.factors.day != market.day:
            raise ValueError("stale stock scores")
        queue = menu.factors.control if self.control else menu.factors.ranked
        view = SimpleNamespace(day=menu.day, close={"income": queue})
        return super().decide(book, market, view, equity)


def policy(name):
    if name in (panel.NAME, panel.CONTROL):
        return Selection(name)
    if name in (demand.NAME, demand.MATCHED):
        return demand.policy(name)
    if name == risk.NAME:
        return risk.policy()
    if name == panel.SCHEDULED:
        return None  # The periodic B control retains its original two-stage reservation.
    raise ValueError("unknown multifactor rule")


def scheduled(book, market, menu, equity):
    """Same periodic engine as B. Only the ordering and membership change."""
    cfg = book.setup
    if (
        cfg.name != panel.SCHEDULED
        or menu.day != menu.factors.day
        or menu.day != market.day
        or menu.day != book.days[-1]
        or cfg.interval not in (20, 60)
        or book.tariffs != orders.HUAXIN
    ):
        raise ValueError("different periodic control, market or fee basis")
    elapsed = len(book.days) - 1 - cfg.offset
    if elapsed < 0 or elapsed % cfg.interval:
        return None
    return orders.targets(
        market,
        "blend",
        menu.factors.ranked,
        book.holdings,
        equity,
        cfg.stress,
        book.audit,
        tariffs=book.tariffs,
    )


def verify(menus, proof):
    if (
        not menus
        or any(d != m.day or d != m.factors.day for d, m in menus.items())
        or panel.evidence({d: m.factors for d, m in menus.items()}) != proof["factors"]
    ):
        raise ValueError("factor rankings changed")
    demand.verify({d: m.demand for d, m in menus.items()}, proof["demand"], menus)


def validate_proof(proof):
    """Check coverage identities on archive reads, without fetching market data."""
    f, k = proof["factors"], proof["demand"]
    c, days = f["counts"], pure.study.venue.SAMPLE
    volumes = ("candidates", "positive", "negative", "zero", "observed", "missing", "changed_days")
    totals = (
        *c.values(),
        *f["excluded"].values(),
        *k["reasons"].values(),
        *(k[x] for x in volumes),
    )
    if (
        set(proof) != {"factors", "demand"}
        or any(type(n) is not int or n < 0 for n in totals)
        or any(
            not re.fullmatch("[0-9a-f]{64}", h)
            for h in (f["inputs_sha256"], f["signal_sha256"], k["input_sha256"], k["signal_sha256"])
        )
        or f["version"] != panel.VERSION
        or f["groups_sha256"] != panel.digest(panel.model.GROUPS)
        or f["source"] != panel.reference.SOURCE
        or f["sessions"] != days
        or c["eligible"] != c["complete"] + sum(f["excluded"].values())
        or not c["different_members"] <= c["different_lists"] <= days
        or any(
            not (
                days - c[name + "_empty_days"]
                <= c[name]
                <= min(c["complete"], (days - c[name + "_empty_days"]) * 16)
            )
            for name in ("ranked", "control")
        )
        or k["version"] != demand.VERSION
        or k["snapshot"] != demand.SNAPSHOT
        or k["release"] != demand.lake_market.src.TAG
        or k["sessions"] != days
        or k["window"] != demand.WINDOW
        or k["research_only"] is not True
        or k["automatic_promotion"] is not False
        or k["pit_verified"] is not False
        or k["changed_days"] > min(days, k["positive"])
        or k["candidates"] > days * 16
        or k["candidates"] != k["observed"] + k["missing"]
        or k["observed"] != k["positive"] + k["negative"] + k["zero"]
        or k["missing"] != sum(k["reasons"].values())
    ):
        raise ValueError("inconsistent multifactor evidence")


def combine(menus, scores, confirmation):
    factors, factor_proof = scores
    decisions, demand_proof = confirmation
    if list(factors) != list(menus) or list(decisions) != list(menus):
        raise ValueError("different original and candidate sessions")
    result = MappingProxyType(
        {
            d: Menu(m.day, m.old, m.close, m.previous, factors[d], decisions[d])
            for d, m in menus.items()
        }
    )
    proof = dict(factors=factor_proof, demand=demand_proof)
    verify(result, proof)
    return result, proof


def prepare(history, menus):
    factors = panel.prepare(history, progress=pure._progress("multifactor"))
    return combine(menus, factors, demand.prepare(history, menus))
