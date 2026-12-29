"""Scheduled pure-stock decisions from one frozen close and the actual account.

Only the returned target goes to the shared reservation and execution ledger.
Counterfactual plans use this book's holdings and equity, with isolated counters.
"""

from collections import Counter
from decimal import Decimal as D

from app.market.stock_board import StockBoard, stock_board
from scripts.research import mixed_cash_orders as orders

VERSION = "pure_stock_positions_v1"
NAMES = (
    "old", "inc_stocks", "floor", "retain8", "floor_retain8",
    "cut", "volume", "jump_half", "uniform", "starter",
)
_SOURCE = {"floor": "floor", "floor_retain8": "floor", "cut": "cut", "volume": "volume"}
_HALF = D("0.5")


def _picks(menu, source):
    picks = menu.old if source == "old" else menu.close[source]
    if (
        not isinstance(picks, tuple) or len(picks) > 16
        or any(
            not isinstance(p, orders.rank.Pick) or p.source != source
            or not isinstance(p.symbol, str) or p.symbol != p.symbol.upper()
            or stock_board(p.symbol) not in (StockBoard.SH_MAIN, StockBoard.SZ_MAIN)
            for p in picks
        )
        or len({p.symbol for p in picks}) != len(picks)
    ):
        raise ValueError("unexpected pure-stock shortlist")
    return picks


def _scale(picks, fragile, uniform):
    """Match total nominal budgets on the complete positive list, before seat limits."""
    if not isinstance(fragile, tuple) or fragile != tuple(p for p in picks if p in fragile):
        raise ValueError("fragile stocks must be an ordered subset of income")
    if not fragile:
        return {}
    if not uniform:
        return {p.symbol: _HALF for p in fragile}
    n = len(picks)
    factor = D(2*n-len(fragile))/(2*n)
    return {p.symbol: factor for p in picks}


def _starter(book, market, equity, previous, baseline):
    """Cap new positions after the original selection. Never spend a freed seat here."""
    if previous is None:
        if len(book.days) > 20:
            raise ValueError("missing lagged income shortlist")
        return baseline
    if not isinstance(previous, frozenset):
        raise ValueError("expected frozen historical income symbols")
    book.audit["starter_history"] += 1
    plan = baseline.copy()
    for s, target in baseline.items():
        if book.holdings.get(s, 0):
            continue
        book.audit["starter_new"] += 1
        if s in previous:
            continue
        up, _ = market.reservation(s)
        if up is None:
            raise ValueError("missing original purchase limit")
        weight = target.weight*_HALF
        n, _ = orders.buy(
            book.setup.stress, s, market.day, up, equity*weight, cap=target.shares,
            tariffs=book.tariffs,
        )
        book.audit["starter_half"] += 1
        if n:
            plan[s] = orders.Target(n, weight)
            book.audit["starter_shrunk"] += n < target.shares
        else:
            del plan[s]
            book.audit["starter_removed"] += 1
            book.audit["selected"] -= 1
    return plan


def _changes(audit, plan, reference):
    audit["targets_changed"] += plan != reference
    audit["target_names_changed"] += plan.keys() != reference.keys()
    audit["target_shares_changed"] += (
        plan.keys() != reference.keys() or any(plan[s].shares != reference[s].shares for s in plan)
    )
    audit["target_order_only"] += plan == reference and tuple(plan) != tuple(reference)


def decision(book, market, menu, equity):
    """Preserve the original clock and distinguish a waiting day from an exit to cash."""
    cfg, held, audit = book.setup, book.holdings, book.audit
    name = cfg.name
    if (
        name not in NAMES or menu.day != market.day or not book.days or book.days[-1] != menu.day
        or type(cfg.interval) is not int or cfg.interval not in (20, 60)
        or book.tariffs not in (orders.HUAXIN, orders.TARIFFS)
        or name not in ("old", "inc_stocks") and book.tariffs != orders.HUAXIN
    ):
        raise ValueError("unexpected pure-stock policy, close or brokerage")
    elapsed = len(book.days)-1-cfg.offset
    if elapsed < 0 or elapsed % cfg.interval:
        return None

    def targets(picks, counts, *, priority="blend", multipliers=None):
        return orders.targets(
            market, priority, picks, held, equity, cfg.stress, counts,
            multipliers=multipliers, tariffs=book.tariffs,
        )

    base = _picks(menu, "old" if name == "old" else "income")
    if name in ("old", "inc_stocks"):
        return targets(base, audit)

    chosen = _picks(menu, _SOURCE[name]) if name in _SOURCE else base
    audit["candidate_changes"] += tuple(p.symbol for p in chosen) != tuple(p.symbol for p in base)
    reference = targets(base, audit if name == "starter" else Counter())
    if name in ("retain8", "floor_retain8"):
        original = orders.rank.prioritize("blend", chosen, held)
        ordered = orders.rank.prioritize("blend", chosen[:8], held) + chosen[8:]
        # Retention has run. Applying it again across the full queue would undo the change.
        plan = targets(ordered, audit, priority="immediate")
        before = reference if name == "retain8" else targets(chosen, Counter())
        audit["retention_reordered"] += original != ordered
        audit["retention_targets_changed"] += before != plan
    elif name in ("jump_half", "uniform"):
        fragile = menu.close["fragile"]
        scaled = _scale(base, fragile, name == "uniform")
        plan = targets(base, audit, multipliers=scaled)
        audit["fragile_names"] += len(fragile)
        audit["sized_names"] += len(scaled)
        if name == "jump_half":
            other = targets(base, Counter(), multipliers=_scale(base, fragile, True))
            audit["vs_uniform_names_changed"] += plan.keys() != other.keys()
            audit["vs_uniform_targets_changed"] += plan != other
    elif name == "starter":
        plan = _starter(book, market, equity, menu.previous, reference)
    else:
        plan = targets(chosen, audit)
    _changes(audit, plan, reference)
    return plan
