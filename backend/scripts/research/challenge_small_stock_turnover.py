"""Test one missed selection and the effect of leaving surviving stock lots unchanged."""

import argparse
import json
from collections import Counter, defaultdict
from decimal import Decimal as D
from functools import partial
from pathlib import Path
from statistics import mean

from scripts.research import (
    challenge_small_stock_drawdown as risk,
    challenge_small_stock_market_budget as market,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
    small_stock_account as small,
    small_stock_close_orders as locked,
)

HALF = D("0.50")
SLOTS = 8


def normal(inputs, s, d):
    bar = inputs.quotes.get((s, d))
    return bool(
        bar and not bar.is_suspended and bar.close > 0 and (s, d) not in inputs.marks
        and (s, d) not in inputs.suspended_days and inputs.audit.status.get((s, d)) == "normal"
    )


def select(current, history, positions, accepted, reverse=False, *, tie=None):
    """Only the last two *unmodified* top-eight sets may give a candidate priority."""
    if len(current) != SLOTS or len(history) > 2 or any(len(v) != SLOTS for v in history):
        raise ValueError("wrong selection history")
    held = {s for s, q in positions.items() if q}
    missed = (held & history[-1] & accepted)-current if history else set()
    continuing = current & held
    room = SLOTS-len(continuing)
    extra = set(sorted(missed, key=tie, reverse=reverse)[:room])
    entrants = sorted(current-continuing, key=tie, reverse=reverse)
    entrants.sort(key=lambda s: -sum(s in past for past in history))
    selected = continuing | extra | set(entrants[:room-len(extra)])
    if len(selected) != SLOTS:
        raise ValueError("oversubscribed buffer")
    return selected, extra, current-selected


def within_plan(requests, inputs, day, equity):
    """Target guard only. Unfilled exits still consume cash and industry room in Book.freeze."""
    totals = defaultdict(D)
    for symbol, qty in requests.items():
        if not qty:
            continue
        if qty < 0 or not normal(inputs, symbol, day):
            return False
        amount = qty*inputs.quotes[symbol, day].close
        if amount > equity*small.SETTINGS["max_symbol_weight"]:
            return False
        industry = inputs.industries[day].get(symbol, "unknown")
        totals[industry] += amount
    return sum(totals.values(), D()) <= HALF*equity and all(
        gross <= equity*small.SETTINGS["max_industry_weight"] for gross in totals.values()
    )


class Buffered(locked.Book):
    delay = True
    unchanged = False
    reverse = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.history = []
        self.swaps = []
        self.kept = set()
        self.survivors = set()

    def tie_key(self, d):
        return None

    def allocate(self, d, inputs, weights, guard):
        if (
            guard or len(weights) != SLOTS or set(weights.values()) != {HALF/SLOTS}
            or not all(normal(inputs, s, d) for s in weights)
        ):
            raise ValueError("expected an eligible, equal-weight reference basket")
        original = set(weights)
        chosen = original
        self.kept = set()
        held = {s for s, q in self.positions.items() if q}
        if self.delay:
            eligible = {s for s in held if normal(inputs, s, d)}
            chosen, self.kept, displaced = select(
                original, self.history, self.positions, eligible, self.reverse,
                tie=self.tie_key(d),
            )
            if self.kept:
                self.swaps.append((d, sorted(self.kept), sorted(displaced)))
        self.survivors = original & held
        self.history = [*self.history[-1:], original]
        super().allocate(d, inputs, dict.fromkeys(sorted(chosen), HALF/SLOTS), False)

    def freeze(self, d, inputs, requests, *, second=False):
        orders = dict(requests)
        for s in self.kept & requests.keys():
            # A missed name can only be retained or reduced. Never replenish a former holding.
            orders[s] = min(orders[s], self.positions.get(s, 0))
        if self.unchanged and not second:
            unchanged = {
                s: self.positions[s] for s in self.survivors
                if orders.get(s, 0) > 0 and orders[s] != self.positions[s]
            }
            equity = self.daily[-1].total_equity
            if unchanged and within_plan(orders | unchanged, inputs, d, equity):
                orders.update(unchanged)
                self.counts["unchanged_lot"] += len(unchanged)
            elif unchanged:
                self.counts["keep_rebalancing"] += 1
        super().freeze(d, inputs, orders, second=second)


class Reverse(Buffered):
    reverse = True


class Drift(Buffered):
    delay = False
    unchanged = True


class Both(Buffered):
    unchanged = True


BOOKS = {"buffer": Buffered, "reverse": Reverse, "drift": Drift, "both": Both}


def opportunity(days, inputs, day, old, new):
    """After the segment, score the entire pair only if both baskets have clean open prices."""
    if len(old) != len(new) or not old or len(set(old+new)) != 2*len(old):
        raise ValueError("unpaired substitution")
    i = days.index(day)
    span = days[i+1:i+carry.HOLD+2]
    if len(span) != carry.HOLD+1:
        return "boundary", None
    returns = {}
    for s in old+new:
        for d in span:
            if s in inputs.events.get(d, {}):
                return "action", None
            if (s, d) in inputs.suspended_days:
                return "suspended", None
            if not normal(inputs, s, d):
                return "missing_or_non_normal", None
            bar = inputs.quotes[s, d]
            if (
                bar.trade_date != d or bar.symbol != s or bar.adjust_type != "none"
                or bar.quality_status != "trusted" or bar.is_suspect
                or not bar.open or bar.open <= 0 or not bar.volume or bar.volume <= 0
                or not bar.amount or bar.amount <= 0
            ):
                return "ineligible", None
        returns[s] = inputs.quotes[s, span[-1]].open/inputs.quotes[s, span[0]].open-1
    diff = mean(returns[s] for s in old)-mean(returns[s] for s in new)
    return "paired", diff


class Turnover(carry.Account):
    def __init__(self, mode, *, kind):
        super().__init__(mode)
        self.book = kind(self.book.costs, None)
        self.observations = []

    def apply(self, con, market_inputs, days, weights, guard, prefix=None):
        start = len(self.book.swaps)
        super().apply(con, market_inputs, days, weights, guard, prefix)
        if not self.failure:
            for d, old, new in self.book.swaps[start:]:
                why, delta = opportunity(days, market_inputs[0], d, old, new)
                # The trading book has no reference to the ex-post diagnostics.
                self.observations.append((d, len(old), why, delta))

    def summary(self, days, grid, ends):
        row = super().summary(days, grid, ends)
        if "total" not in row:
            return row
        z = self.observations
        if [v[0] for v in z] != [d for d, _, _ in self.book.swaps]:
            raise ValueError("incomplete opportunity audit")
        pairs = [(count, gap) for d, count, reason, gap in z if reason == "paired"]
        row["substitutions"] = dict(
            events=len(z), slots=sum(v[1] for v in z), reasons=Counter(v[2] for v in z),
            paired_slots=sum(n for n, gap in pairs), earlier_ahead=sum(g > 0 for n, g in pairs),
            mean_gap=mean(g for n, g in pairs) if pairs else None,
            selections_sha256=replay.digest(self.book.swaps), audit_sha256=replay.digest(z),
        )
        return row


def run(decisions, study, reference):
    frozen = risk.read_archive(reference, market.ARCHIVE)
    days = carry.verify_status()
    budgets = dict.fromkeys(days, HALF)
    report = carry.run(
        decisions, study, names=(carry.BASE, *BOOKS),
        extra=dict.fromkeys(BOOKS, budgets),
        variants={k: partial(Turnover, kind=cls) for k, cls in BOOKS.items()},
    )
    market.verify_control(report, frozen)
    prices, totals = market.controls(after_replay=True)
    if list(prices) != days or list(totals) != days:
        raise ValueError("reference dates differ")
    levels = [totals[days[0]], *(totals[d] for d in report["months"])]
    for x in report["phases"]:
        x["monthly"] = {}
        for mode, accounts in x["accounts"].items():
            x["monthly"][mode] = {
                k: market.monthly(row, levels) for k, row in accounts.items()
            }
            accounts.pop(carry.BASE)
    report.update(
        reference_sha256=market.ARCHIVE, budget=HALF, total_sha256=market.index.LEVEL_HASH,
        sources_sha256=market.index.HISTORY_HASH,
    )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decisions", type=Path, required=True)
    parser.add_argument("--study", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(
        run(args.decisions.read_bytes(), args.study.read_bytes(), args.reference.read_bytes()),
        default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ))
