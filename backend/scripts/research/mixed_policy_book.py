"""Frozen mixed-account selection, timing and position policies. Research only."""

from collections import Counter
from dataclasses import asdict, dataclass
from decimal import Decimal as D
from types import MappingProxyType
from typing import NamedTuple

from scripts.research import (
    mixed_cash_account as ledger,
    mixed_policy_panel as panel,
    mixed_position_policy as positions,
    mixed_timing_policy as timing,
)

VERSION = "mixed_three_policies_v1"
PLAN = "51af80f"
COST_PLAN = "2a503ed"
BASELINE = "inc_combo"
PRIMARY = "round_turn_fee"
orders, prior, digest = ledger.orders, panel.prior, panel.digest


class Policy(NamedTuple):
    stock: str = "income"
    clock: str = "base"
    size: str = "base"


POLICIES = MappingProxyType(dict(
    old=Policy("old"), inc_combo=Policy(),
    inc_round=Policy("inc_round"), turn=Policy(clock="turn"), fee=Policy(size="fee"),
    round_turn=Policy("inc_round", "turn"), round_fee=Policy("inc_round", size="fee"),
    turn_fee=Policy(clock="turn", size="fee"),
    round_turn_fee=Policy("inc_round", "turn", "fee"),
    steady=Policy("steady"), breadth=Policy(clock="breadth"), industry=Policy(size="industry"),
    steady_breadth_industry=Policy("steady", "breadth", "industry"),
))
NAMES = tuple(POLICIES)


@dataclass(frozen=True, slots=True)
class Menu:
    signal: timing.Signal
    choice: prior.second.Choices


def queues(rows, ids, funds, close):
    """Only today's stock ordering varies. Preserve the incumbent ETFs and budgets."""
    groups = prior.queues(rows, ids, funds, close.original)
    combo = groups[BASELINE]
    etfs = tuple(p for p in combo.picks if p.source == "fund")
    if combo.picks != close.original["income"]+etfs:
        raise ValueError("different income or fund control")
    source = {"old": groups["old"], "income": combo}
    for name, picks in close.alternatives.items():
        source[name] = prior.second.Choices(picks+etfs, combo.multipliers)
    return {key: Menu(close.signal, source[spec.stock]) for key, spec in POLICIES.items()}


def scaled(choice, ratio):
    if not isinstance(ratio, D) or not ratio.is_finite() or not 0 <= ratio <= 1:
        raise ValueError("invalid timing multiplier")
    if ratio == 1:
        return choice
    if not ratio:
        return prior.second.Choices(())
    base = choice.multipliers or {}
    return prior.second.Choices(
        choice.picks, {p.symbol: ratio*base.get(p.symbol, D(1)) for p in choice.picks},
    )


class Book(ledger.Book):
    """Orders, cash and actions follow the common ledger. No conditional exits."""

    policies = POLICIES

    def __init__(self, setup, market, *, trace=False):
        super().__init__(setup, market, trace=trace)
        self.spec = self.policies[setup.name]
        self.previous = None

    def rights_prefix(self):
        # Preserve the previous target even when an extra adjustment changed no trades.
        if self.spec.clock == "base" or self.previous is None:
            return None
        return asdict(self.previous)

    def decision(self, market, candidates, equity):
        cfg = self.setup
        menu = candidates[cfg.name]
        if menu.signal.day != market.day:
            raise ValueError("timing and order date mismatch")
        elapsed = len(self.days)-1-cfg.offset
        if elapsed < 0 or elapsed % timing.REVIEW:
            return None
        tick = timing.decide(
            menu.signal, mode=self.spec.clock, elapsed=elapsed,
            interval=cfg.interval, previous=self.previous,
        )
        if not tick.refresh:
            return None
        self.previous = tick
        choice = scaled(menu.choice, tick.multiplier)
        scheduled = elapsed % cfg.interval == 0
        if scheduled != (tick.reason == "scheduled"):
            raise ValueError("timing shifted the account calendar")
        counts = self.audit if scheduled else Counter()
        plan = positions.targets(
            self.spec.size, choice.picks, choice.multipliers,
            market, self.holdings, equity, cfg.stress, counts, tariffs=self.tariffs,
        )
        if not scheduled:
            # Keep the parent ledger's exact periodic count. Extra orders and quantities
            # still run through the very same reservation, fill and tax checks.
            if counts.pop("decisions") != 1:
                raise ValueError("missing or duplicate interim adjustment")
            self.audit.update(counts)
            self.audit["interim_decisions"] += 1
            self.audit["interim_"+tick.reason] += 1
        if tick.multiplier < 1:
            self.audit["reduced_budget"] += 1
        return plan

    def outcome(self, expected):
        row = super().outcome(expected)
        if "blocked" not in row:
            # Orders and full fill hashes include the fee. Keep separate trade/holding
            # identities to compare the two broker contracts without counting the fee twice.
            row["execution_sha256"] = digest(sorted(
                (str(day), symbol, qty, price.quantize(D(".001")))
                for _, day, symbol, qty, _, price, *_ in self.fills
            ))
            row["holdings_sha256"] = digest(sorted(self.holdings.items()))
        return row


class Personal(Book):
    tariffs = orders.HUAXIN


BOOKS = MappingProxyType(dict(legacy=Book, huaxin=Personal))
