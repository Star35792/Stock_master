"""Full-account transfer of the prespecified one-seat entry experiment."""

from collections import Counter
from decimal import Decimal as D

from scripts.research import (
    disclosed_stock_policy as annual,
    pure_stock_signals as signals,
)

VERSION = "pure_entry_portfolio_v1"
PLAN = "20261228-2119-pure-entry-portfolio"
PRIMARY, NOW, CONFIRM = "exit_entry_wait", "exit_entry_now", "exit_entry_confirm"
NAMES = (NOW, PRIMARY, CONFIRM)
CONTROLS = tuple(
    (name, control) for name in NAMES for control in ("exit_daily", "exit_hold")
) + ((PRIMARY, NOW), (PRIMARY, CONFIRM), (CONFIRM, NOW))
orders = signals.orders


def contract():
    return {
        name: dict(
            queue="arrival", daily=True, sell="hold", entry=method,
            first_per_symbol_fiscal_year=True, no_prior_wait=True, no_reservation=True,
            order=["current_rank", "symbol"], exclude_within=60, wait=0 if name == NOW else 20,
            action_veto=name != NOW, one_attempt=True, retain_tail=True,
            research_only=True, ex_post=True, pit_verified=False, automatic_promotion=False,
        ) for name, method in zip(NAMES, ("immediate", "valuation", "confirmation"), strict=True)
    }


def decision(name, event, menu, action, *, ledger_industry=None):
    # Runtime import keeps the static policy contract independent from replay imports.
    from scripts.research import pure_entry_counterfactual as timing

    t = event.details
    s, route = t["symbol"], t["route"]
    if name == NOW:
        if t["index"] != menu.index:
            raise ValueError("immediate event was deferred")
        if timing._industry(ledger_industry) not in (None, event.first.industry):
            raise ValueError("arrival inconsistent with current industry")
        return "immediate", t["rank"], None
    today, ranks = getattr(menu, route), menu.ranks[route]
    observation = timing._check(
        t, event.first, today, ranks, menu.index, action=action, ledger_industry=ledger_industry,
    )
    status = observation and observation["status"]
    if status not in (None, "trigger", "expired"):
        return status, None, observation.get("ledger_change")
    if name == CONFIRM and menu.index > t["index"] and s in ranks:
        watch = today.close.watch.get(s)
        if (
            watch and timing._industry(watch.industry) == event.first.industry
            and watch.conservative is not None and watch.peer_yield is not None
        ):
            return "confirm", ranks[s], None
    if status == "trigger":
        if name != PRIMARY:
            raise ValueError("invalid confirmation rank")
        return status, observation["rank"], None
    return status, None, None


def _ranked(menu, event, rank):
    s, route = event.details["symbol"], event.details["route"]
    queue = "value" if route == "ordinary" else "income"
    pick = menu.close[queue][rank-1]
    origin = getattr(menu, route).reports[s]
    if (
        pick.source != queue or pick.symbol != s or pick.industry != event.details["industry"]
        or menu.ranks[route].get(s) != rank or origin.day >= menu.day
        or (origin.year, origin.batch_id, origin.sha256)
        != (event.details["fiscal_year"], event.details["batch_id"], event.details["sha256"])
    ):
        raise ValueError("unmatched issuer, rank or disclosure receipt")
    return pick, origin


def _allocate(book, market, equity, picks):
    """Use the same seat, industry and cash budgets. Explain every failed attempt."""
    targets = signals._entries(book, market, equity, picks)
    allocated = Counter()
    for s, n in book.holdings.items():
        allocated[market.industry(s)] += book.prices[s]*n
    cash, placed, labels = book.cash, 0, {}
    for pick in picks:
        s = pick.symbol
        if pick.industry != market.industry(s) or s in labels:
            raise ValueError("invalid or repeated entry candidate")
        if s in book.holdings:
            label = "held"
        elif len(book.holdings)+placed >= orders.SEATS:
            label = "full"
        elif cash <= 0:
            label = "cash"
        elif (up := market.reservation(s)[0]) is None:
            label = "no_limit"
        else:
            room = equity*orders.INDUSTRY-allocated[pick.industry]
            available = min(cash, room, equity*orders.SEAT)
            n, debit = orders.buy(
                book.setup.stress, s, market.day, up, available, tariffs=book.tariffs,
            )
            if not n:
                label = "industry" if available == room else "cash" if available == cash else "lot"
            else:
                if s not in targets or n != targets[s].shares:
                    raise ValueError("different shared entry allowance")
                label = "selected"
                placed += 1
                allocated[pick.industry] += debit
                cash -= debit
        labels[s] = label
    if placed != len(targets):
        raise ValueError("different number of funded seats")
    return targets, labels


def inventory(book):
    """Single-lot share and dividend ledger. No sale, no assumed terminal liquidation."""
    from scripts.research.mixed_stock_actions import money

    paid = Counter()
    for item in book.stocks._actions:
        if "cash_per_share" in item and item["cash_per_share"]:
            paid[item["symbol"]] += money(item["held"]*item["cash_per_share"])
    if (
        len(book.fills) != len(book.holdings) or book.stocks._tax
        or sum(paid.values(), D()) != book.stocks._earned
        or not paid.keys() <= book.holdings.keys()
    ):
        raise ValueError("unreconciled buy-only dividends or positions")
    return {
        s: (n, book.prices[s], paid.get(s, D())) for s, n in sorted(book.holdings.items())
    }


class Policy(annual.Policy):
    """Open one observation on a global arrival, independently of portfolio cash."""

    def __init__(self, name):
        signals.Signals.__init__(self, "exit_daily")
        self.name, self.stage = name, contract()[name]["entry"]
        self.waiting, self.decisions, self.arrivals = {}, [], 0
        self.buy_signals, self._buys, self._held_reports = [], {}, {}

    def _observe(self, market, menu):
        ready = []
        for item in menu.arrivals:
            s = item.details["symbol"]
            if s in self.waiting or item.details["index"] != menu.index:
                raise ValueError("nonchronological arrival")
            self.waiting[s] = item
            self.arrivals += 1
        if not self.waiting:
            return ready
        actions = market.inputs.events.get(menu.day, {})
        for s, event in tuple(self.waiting.items()):
            action = actions.get(s)
            if s in actions and action is None:
                raise ValueError("unknown waiting-period company action")
            status, rank, change = decision(
                self.name, event, menu, action, ledger_industry=market.industry(s),
            )
            if status is None:
                continue
            del self.waiting[s]
            if rank is None:
                self.decisions.append((
                    event.details["index"], s, menu.index, status, None,
                    action.kind if action else change,
                ))
            else:
                ready.append((rank, s, event))
        return sorted(ready)

    def decide(self, book, market, menu, equity):
        cfg, audit = book.setup, book.audit
        if (
            cfg.name != self.name or market.day != menu.day or book.days[-1] != market.day
            or book.tariffs != orders.HUAXIN or self._buys
        ):
            raise ValueError("unmatched entry close, fee or pending order")
        age = len(book.days)-1-cfg.offset
        if age < 0:
            return None
        audit["decisions"] += age % cfg.interval == 0
        audit["signal_closes"] += 1
        audit["entry_closes"] += 1
        audit["arrival_events"] += len(menu.arrivals)
        ready = self._observe(market, menu)
        if not ready:
            return None
        options = [_ranked(menu, event, rank) for rank, _, event in ready]
        new, labels = _allocate(book, market, equity, [p for p, _ in options])
        for order, ((rank, s, event), (pick, report)) in enumerate(
            zip(ready, options, strict=True), 1,
        ):
            self.decisions.append((
                event.details["index"], s, menu.index,
                {NOW: "immediate", PRIMARY: "trigger", CONFIRM: "confirm"}[self.name],
                rank, labels[s],
            ))
            if s not in new:
                continue
            buy = dict(
                symbol=s, signal=market.day, industry=pick.industry, queue=pick.source,
                rank=order, candidate_rank=rank, arrival=event.details["index"],
                entry=self.stage, target=new[s].shares, status="planned",
                report=dict(
                    year=report.year, day=report.day,
                    batch_id=report.batch_id, sha256=report.sha256,
                ),
            )
            self._buys[s] = buy, report
            self.buy_signals.append(buy)
            audit["buy_signals"] += 1
        if not new:
            return None
        keep = {s: orders.Target(n, orders.SEAT) for s, n in book.holdings.items()}
        return {**keep, **new}

    def _pending(self):
        return sorted((e.details["index"], s) for s, e in self.waiting.items())

    def prefix(self):
        return dict(super().prefix(), decisions=self.decisions, observing=self._pending())

    def finish(self, book):
        if (
            self.arrivals != len(self.decisions)+len(self.waiting)
            or self.arrivals != book.audit["arrival_events"]
        ):
            raise ValueError("lost or duplicate entry opportunity")
        return dict(
            super().finish(book), decisions=self.decisions, observing=self._pending(),
            inventory=inventory(book),
        )
