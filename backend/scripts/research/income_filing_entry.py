"""Research-only entry screens using original annual announcements known before each close."""

import re
from collections import Counter
from datetime import date
from types import SimpleNamespace
from typing import NamedTuple

from scripts.research import (
    bank_stock_policy as banks,
    disclosed_stock_policy as annual,
    mixed_candidate_queue as rank,
    pure_stock_signals as signals,
)

ORDINARY = "income_ordinary_weak"
ORDINARY_CONTROL = "income_ordinary_count"
BANK = "income_bank_weak"
BANK_CONTROL = "income_bank_count"
ARMS = (ORDINARY, ORDINARY_CONTROL, BANK, BANK_CONTROL)


class Screen(NamedTuple):
    main: tuple[rank.Pick, ...]
    control: tuple[rank.Pick, ...]
    valid: int
    missing: int
    invalid: int
    profit_down: int


def _usable(item, symbol, day, sector):
    return (
        item.symbol == symbol
        and item.sector == sector
        and type(item.day) is date
        and item.day < day
        and type(item.year) is int
        and (item.year == day.year - 1 or day.month <= 4 and item.year == day.year - 2)
        and item.day.year > item.year
        and type(item.batch_id) is int
        and item.batch_id > 0
        and isinstance(item.sha256, str)
        and re.fullmatch("[0-9a-f]{64}", item.sha256)
        and type(item.profit_down) is bool
        and type(item.confirmed) is bool
        and (not item.confirmed or item.profit_down)
    )


def screen(menu, sector: str) -> Screen:
    """Match the number removed within each industry before holdings or budget checks."""
    if sector not in ("ordinary", "bank"):
        raise ValueError("unknown filing sector")
    industries = banks.BANKS if sector == "bank" else annual.ORDINARY
    queue = menu.close["income"]
    if len(queue) > rank.KEEP or len({p.symbol for p in queue}) != len(queue):
        raise ValueError("expected a unique top-16 income shortlist")
    groups, weak, quotas = {}, set(), Counter()
    missing = invalid = profit_down = 0
    for pick in queue:
        if pick.source != "income":
            raise ValueError("unexpected filing screen source")
        if pick.industry not in industries:
            continue
        s = pick.symbol
        item = menu.filings.get(s)
        if item is None:
            missing += 1
        elif not _usable(item, s, menu.day, sector):
            invalid += 1
        else:
            groups[s] = "bank" if sector == "bank" else pick.industry
            profit_down += item.profit_down
            if item.confirmed:
                weak.add(s)
                quotas[groups[s]] += 1

    tail = set()
    for s, group in reversed(groups.items()):
        if quotas[group]:
            tail.add(s)
            quotas[group] -= 1
    return Screen(
        tuple(p for p in queue if p.symbol not in weak),
        tuple(p for p in queue if p.symbol not in tail),
        len(groups),
        missing,
        invalid,
        profit_down,
    )


class _Entry(signals.Signals):
    def __init__(self, name):
        super().__init__("exit_daily")
        self.sector = "ordinary" if name in (ORDINARY, ORDINARY_CONTROL) else "bank"
        self.control = name in (ORDINARY_CONTROL, BANK_CONTROL)
        self.added = set()

    def decide(self, book, market, menu, equity):
        if len(book.days) <= book.setup.offset or len(book.holdings) >= self.budget.seats:
            return super().decide(book, market, menu, equity)

        result = screen(menu, self.sector)
        actual, peer = result.main, result.control
        if self.control:
            actual, peer = peer, actual
        view = SimpleNamespace(day=menu.day, close={"income": actual})
        plan = super().decide(book, market, view, equity)

        # Compare ordered fresh targets under this account's exact close state.
        original = menu.close["income"]
        removed = len(original) - len(actual)
        a = book.audit
        a["filing_closes"] += 1
        a["filing_valid"] += result.valid
        a["filing_missing"] += result.missing
        a["filing_invalid"] += result.invalid
        a["filing_profit_down"] += result.profit_down
        a["filing_removed"] += removed
        a["filing_filter_closes"] += bool(removed)
        a["filing_pair_queue_changed"] += actual != peer
        h_changed = pair_changed = False
        if removed:
            new = {s: t for s, t in (plan or {}).items() if s not in book.holdings}
            baseline = signals._entries(book, market, equity, original, budget=self.budget)
            h_changed = tuple(new.items()) != tuple(baseline.items())
            self.added.update((menu.day, s) for s in new if s not in baseline)
            if actual != peer:
                other = signals._entries(book, market, equity, peer, budget=self.budget)
                pair_changed = tuple(new.items()) != tuple(other.items())
        a["filing_h_targets_changed"] += h_changed
        a["filing_pair_targets_changed"] += pair_changed
        return plan

    def finish(self, book):
        journal = super().finish(book)
        # Only newly selected names relative to H on this close, never resized common names.
        sent = sum((d, s) in self.added for d, _, s, *_ in book.log)
        pending = sum((o.signal, o.symbol) in self.added for o in book.pending)
        filled = sum((d, s) in self.added for d, _, s, *_ in self.entries)
        book.audit["filing_added_orders"] = sent + pending
        book.audit["filing_added_fills"] = filled
        book.audit["filing_added_rejects"] = sent - filled
        book.audit["filing_added_pending"] = pending
        return journal


def policy(name: str) -> signals.Signals:
    if name not in ARMS:
        raise ValueError("unknown filing entry policy")
    return _Entry(name)
