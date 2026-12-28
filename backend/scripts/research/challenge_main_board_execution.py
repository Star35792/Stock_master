"""Precommitted main-board comparisons of whole-lot substitutes and dividend cancellations."""

import json
from collections import Counter, defaultdict
from decimal import Decimal as D

from scripts.research import (
    freeze_main_board as ranks,
    main_board_variants as experiment,
    match_main_board_starts as paired,
    replay_dynamic_stock_pool as replay,
    small_stock_account as small,
)

ARMS = ("trend", "substitute", "retry", "both")
UNIT = D("0.125")


def pure_cash(records):
    """Only the complete, unique dated market record can establish the distribution terms."""
    if len(records) != 1:
        return None
    row = records[0]
    amount = row["cash_dividend"]
    if (
        row["action_type"] != "cash_dividend" or not (row["source_name"] or "").strip()
        or not row["id"] or row["id"] < 1
        or not isinstance(amount, D) or not amount.is_finite() or amount <= 0
        or any(row[key] not in (None, D()) for key in (
            "bonus_share_ratio", "transfer_share_ratio", "rights_issue_ratio",
            "rights_issue_price", "split_ratio",
        ))
    ):
        return None
    return amount


def dividends(con, days, events):
    rows = con.execute("""
        SELECT symbol,ex_date,action_type,cash_dividend,bonus_share_ratio,
               transfer_share_ratio,rights_issue_ratio,rights_issue_price,split_ratio,
               source_name,id
        FROM actions WHERE ex_date BETWEEN ? AND ? ORDER BY ALL
    """, [days[0], days[-1]])
    keys, data = [col[0] for col in rows.description], rows.fetchall()
    terms = defaultdict(list)
    for row in data:
        s, d = row[:2]
        if s in events.get(d, {}):
            terms[s, d].append(dict(zip(keys, row, strict=True)))
    return {
        k: value for k, records in terms.items() if (value := pure_cash(records)) is not None
    }, replay.digest(data)


def substitute(entries, weights, closes, equity):
    """Keep the raw aggregate budget unchanged. T+1 cash and industry checks remain downstream."""
    flags = dict(entries)
    if (
        not equity.is_finite() or equity <= 0 or len(weights) > ranks.SEATS
        or len(entries) != len(flags) or len(entries) > ranks.BAND
        or any(flags.get(s) != 1 or w != UNIT for s, w in weights.items())
        or any(
            not p.is_finite() or p <= 0 or flags.get(s) != 1 for s, p in closes.items()
        )
        or not weights.keys() <= closes.keys()
    ):
        raise ValueError("invalid dated substitution inputs")
    budget = UNIT*equity
    waiting = [s for s, _ in entries if s in weights and closes[s]*small.LOT > budget]
    spare = [
        s for s, flag in entries if flag == 1 and s not in weights and s in closes
        and closes[s]*small.LOT <= budget
    ]
    swaps = dict(zip(waiting, spare, strict=False))
    changed = {swaps.get(s, s): w for s, w in weights.items()}
    if len(changed) != len(weights) or sum(changed.values()) != sum(weights.values()):
        raise ValueError("substitution changed raw exposure")
    return changed, swaps, len(waiting)


class Adjustments:
    def __init__(self, universe, charges):
        super().__init__(universe, charges)
        self.stats = Counter()
        self.recheck = {}
        self.interventions = {}
        self.proof = []
        self.phase = None
        self.later = set()

    def attach(self, name, entries, receipts):
        if name not in ARMS or self.phase not in (None, name) or self.recheck:
            raise ValueError("changed arm or stale recheck")
        self.phase = name
        self.tape, self.receipts = entries, receipts

    def price(self, s, d, inputs):
        key = s, d
        bar = inputs.quotes.get(key)
        if (
            bar is None or key in inputs.suspended_days or key in inputs.marks
            or bar.is_suspended or not self.eligible(s, d)
            or not isinstance(bar.close, D) or not bar.close.is_finite() or bar.close <= 0
        ):
            return None
        return bar.close

    def allocate(self, d, inputs, weights, guard):
        self.later.clear()
        if self.recheck:
            self.stats["superseded_review"] += len(self.recheck)
            self.recheck.clear()
        if self.phase in ("substitute", "both") and weights:
            entries = self.tape[d]
            closes = {
                s: p for s, flag in entries
                if flag == 1 and (p := self.price(s, d, inputs)) is not None
            }
            weights, swaps, count = substitute(
                entries, weights, closes, self.daily[-1].total_equity,
            )
            self.stats["unaffordable"] += count
            self.stats["substituted"] += len(swaps)
            for s, t in swaps.items():
                self.interventions[d, t] = "substitute"
                self.proof.append(("substitute", d, s, t, closes[s], closes[t]))
        super().allocate(d, inputs, weights, guard)

    def check_open(self, inputs, scenario, d, order):
        reason = super().check_open(inputs, scenario, d, order)
        if (
            self.phase in ("retry", "both") and order.quantity > 0
            and reason == "corporate_action" and self.budgets
            and order.decision == self.budgets[-1][0]
        ):
            # Save an intent only. Never inspect the close or change the rejected opening order.
            self.stats["action_veto"] += 1
            self.recheck[order.symbol] = (d, order)
        return reason

    def follow_up_buys(self, d, inputs):
        requests = {}
        for s, (day, order) in self.recheck.items():
            if day != d or order.decision >= d or order.symbol != s or order.quantity <= 0:
                raise ValueError("stale or invalid dividend review")
            action = inputs.events.get(d, {}).get(s)
            amount = self.receipts.get((s, d))
            price = self.price(s, d, inputs)
            held = self.positions.get(s, 0)
            if (
                price is None or amount is None or held != order.previous
                or action is None or action.kind != "cash_dividend"
                or action.extra_shares or action.cash_per_share != amount
            ):
                self.stats["recheck_ineligible"] += 1
                continue
            latest = int(self.daily[-1].total_equity*UNIT/price)//small.LOT*small.LOT
            upper = min(order.target, order.previous+order.quantity, latest)
            q = (upper-held)//small.LOT*small.LOT
            if q <= 0:
                self.stats["recheck_sub_lot"] += 1
                continue
            if s in self.deferred_buys or s in self.retry_sells:
                raise ValueError("ambiguous dividend review")
            self.stats["retry_requested"] += 1
            requests[s] = held+q
            self.interventions[d, s] = "retry"
            self.proof.append(("retry", order.decision, d, s, order.quantity, q, price, amount))
        self.recheck.clear()
        for s in self.later:
            if s not in self.deferred_buys:
                raise ValueError("missing postponed substitute")
            self.interventions[d, s] = "postponed_substitute"
        self.later.clear()
        return requests

    def freeze(self, d, inputs, requests, *, second=False):
        before = len(self.orders)
        super().freeze(d, inputs, requests, second=second)
        if not second:
            self.later.update(
                s for s in self.deferred_buys if self.interventions.get((d, s)) == "substitute"
            )
        for order in self.orders[before:]:
            intervention = self.interventions.get((d, order.symbol))
            if intervention and order.quantity > 0:
                if (intervention != "substitute") != second:
                    raise ValueError("mistimed intervention")
                intervention = intervention.removeprefix("postponed_")
                self.stats[intervention+"_ordered"] += 1

    def opening(self, d, inputs, scenario):
        before = len(self.trades)
        super().opening(d, inputs, scenario)
        for trade in self.trades[before:]:
            intervention = self.interventions.get((trade.signal_date, trade.symbol))
            if intervention and trade.side == "buy":
                intervention = intervention.removeprefix("postponed_")
                self.stats[intervention+"_filled"] += 1


class Book(Adjustments, experiment.Book):
    pass


class Deferred(Adjustments, experiment.Deferred):
    pass


class Study:
    version = "main-board-whole-lot-and-cash-retry-v1"

    def __init__(self):
        self.sources = []

    def accounts(self, catalog):
        return experiment.accounts(catalog, ARMS, Book, Deferred)

    def advance(self, con, market, facts, states, tape, days, prior):
        data, digest = dividends(con, days, market[0].events)
        self.sources.append((days[0], days[-1], digest))
        entries = dict(tape[prior:prior+len(days)])
        if list(entries) != days:
            raise ValueError("unaligned stock tape")
        plan = ranks.schedules(tape[:prior+len(days)], 60)
        for (_, i, name, _), state in states.items():
            if state.failure:
                continue
            weights = paired.scheduled({(60, 0): plan}, 60, i, "trend", days, prior)
            state.book.attach(name, entries, data)
            state.step(con, market, days, weights, facts)
        if dividends(con, days, market[0].events)[1] != digest:
            raise ValueError("corporate action evidence changed")

    def design(self):
        if self.sources[-1] != self.sources[-2]:
            raise ValueError("different recent corporate action evidence")
        return dict(action_sources=self.sources[:-1])

    def details(self, state):
        book = state.book
        if not state.failure and book.recheck:
            raise ValueError("unresolved cash review")
        count = book.stats
        for arm in ("substitute", "retry"):
            key = "substituted" if arm == "substitute" else "retry_requested"
            if not 0 <= count[arm+"_filled"] <= count[arm+"_ordered"] <= count[key]:
                raise ValueError("inconsistent intervention counts")
        return dict(interventions=count, interventions_sha256=replay.digest(book.proof))


def run():
    return experiment.run(Study())


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
