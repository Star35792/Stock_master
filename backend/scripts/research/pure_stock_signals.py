"""Predeclared close-only decisions. No access to the next open or the outcome tape."""

from collections import Counter
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal as D
from fractions import Fraction

from app.backtest.cash_dividend_tax import holding_rate
from scripts.research import mixed_cash_orders as orders

VERSION = "pure_stock_signals_v1"
PLAN = "20261228-1652-pure-stock-signals"
REINVESTMENT = "20261228-1710-pure-stock-reinvestment"
# entry queue, check for an empty seat every trading day, reason for selling
POLICIES = {
    "exit_hold": ("income", False, "hold"),
    "exit_slow": ("income", False, "slow"),
    "exit_break": ("income", False, "break"),
    "exit_daily": ("income", True, "hold"),
    "exit_value_hold": ("value", True, "hold"),
    "exit_value_cut": ("value", True, "cut"),
    "exit_thesis": ("value", True, "cut_or_replace"),
    "exit_full": ("value", True, "cut_or_reinvest"),
}
CONTROLS = (
    ("exit_break", "exit_hold"), ("exit_slow", "exit_hold"),
    ("exit_daily", "exit_hold"), ("exit_value_hold", "exit_daily"),
    ("exit_value_cut", "exit_value_hold"), ("exit_thesis", "exit_value_cut"),
    ("exit_thesis", "exit_value_hold"),
    ("exit_full", "exit_thesis"), ("exit_full", "exit_value_cut"),
    ("exit_full", "exit_value_hold"),
)


def contract():
    return {
        name: dict(queue=queue, daily=daily, sell=sell)
        for name, (queue, daily, sell) in POLICIES.items()
    }


def _latent(book, day, symbol):
    lots = book.stocks.tax.lots[symbol]
    if sum(lot.quantity for lot in lots) != book.holdings[symbol]:
        raise ValueError("unreconciled tax exposure")
    estimate = sum((
        lot.per_share * lot.quantity * holding_rate(lot.acquired, day + timedelta(days=1))
        for lot in lots
    ), D())
    return estimate.quantize(D("0.01"), rounding=ROUND_HALF_UP)


def _alternative(book, market, equity, close, held, candidate, room):
    """Compare a year's incremental cash on like principal to both legs and deferred tax."""
    old, new = close.watch[held], close.watch[candidate]
    spread = new.conservative - old.conservative
    up, _ = market.reservation(candidate)
    if up is None or spread <= 0 or market.reservation(held)[1] is None:
        return None
    size, price = book.holdings[held], book.prices[held]
    budget = min(size * price, equity * orders.SEAT, room)
    stress, day = book.setup.stress, market.day
    sell = orders.quote(stress, held, day, "sell", price, size, tariffs=book.tariffs)
    tax = _latent(book, day, held)
    full = book.setup.name == "exit_full"
    if full:
        budget = min(budget, sell.cash_change - tax)
    n, _ = orders.buy(stress, candidate, day, up, budget, tariffs=book.tariffs)
    if not n:
        return None
    ask = market.mark(candidate)
    principal = min(n * ask, budget)
    gain = (
        Fraction(n * ask) * new.conservative - Fraction(size * price) * old.conservative
        if full else Fraction(principal) * spread
    )
    buy = orders.quote(stress, candidate, day, "buy", ask, n, tariffs=book.tariffs)
    net = gain - Fraction(sell.total_cost + buy.total_cost + tax)
    if net <= 0:
        return None
    return net, dict(
        old_y=old.conservative, peer_y=old.peer_yield, new_y=new.conservative,
        candidate=candidate, industry=old.industry, quantity=n, principal=principal,
        old_value=price * size, new_value=n * ask,
        incremental=gain, sale_cost=sell.total_cost, buy_cost=buy.total_cost, latent_tax=tax,
    )


def _switch(book, market, equity, close):
    best = None
    for s in sorted(book.holdings):
        w = close.watch.get(s)
        if w is None or w.peer_yield is None or w.conservative > w.peer_yield:
            continue
        if market.industry(s) != w.industry:
            raise ValueError("unexpected industry for held stock")
        room = equity * orders.INDUSTRY - sum(
            n * book.prices[t] for t, n in book.holdings.items()
            if t != s and market.industry(t) == w.industry
        )
        for pick in close["value"]:
            t = pick.symbol
            if pick.industry != w.industry or t in book.holdings:
                continue
            book.audit["replacement_checks"] += 1
            offer = _alternative(book, market, equity, close, s, t, room)
            if offer is not None:
                net, proof = offer
                if best is None or (-net, s, t) < best[0]:
                    best = ((-net, s, t), proof)
    if best is not None:
        return best[0][1], best[1]
    return None


def _reason(close, symbol, rule, audit):
    if rule in ("slow", "break"):
        short, slow = close.trends.get(symbol, (None, None))
        if slow is None or rule == "break" and short is None:
            audit["missing_trend"] += 1
        elif slow < 0 and (rule == "slow" or short < 0):
            return rule, dict(m20=short, m60=slow)
    elif rule in ("cut", "cut_or_replace", "cut_or_reinvest"):
        row = close.watch.get(symbol)
        if row is None or row.annual_cash is None:
            audit["missing_cash"] += 1
        elif row.annual_cash[-1] < min(row.annual_cash[:2]):
            return "cut", dict(annual_cash=row.annual_cash)
        elif rule != "cut" and row.peer_yield is None:
            audit["missing_peers"] += 1
    elif rule != "hold":
        raise ValueError("unknown sale condition")
    return None


def _entries(book, market, equity, queue, *, budget=orders.DEFAULT_BUDGET):
    """Budget only with current seats and cash. The shared order freezer rechecks both."""
    allocated = Counter()
    for s, n in book.holdings.items():
        allocated[market.industry(s)] += book.prices[s] * n
    cash = budget.available(book.cash, equity, sum(allocated.values(), D()))
    new = {}
    for pick in queue:
        if len(book.holdings) + len(new) >= budget.seats or cash <= 0:
            break
        s = pick.symbol
        if s in book.holdings:
            continue
        if pick.industry != market.industry(s) or s in new:
            raise ValueError("invalid vacancy candidate")
        up, _ = market.reservation(s)
        if up is None:
            continue
        room = equity * orders.INDUSTRY - allocated[pick.industry]
        n, debit = orders.buy(
            book.setup.stress, s, market.day, up, min(room, cash, equity * budget.weight),
            tariffs=book.tariffs,
        )
        if n:
            new[s] = orders.Target(n, budget.weight)
            allocated[pick.industry] += debit
            cash -= debit
    return new


class Signals:
    """A sale is a persistent instruction, distinct from each order and actual fill."""

    budget = orders.DEFAULT_BUDGET

    def __init__(self, name):
        self.queue, self.daily, self.sell = POLICIES[name]
        self.events, self.live = [], {}
        self.entries = []

    def _start(self, book, day, symbol, reason, proof, checkpoint):
        if symbol in self.live or symbol not in book.holdings:
            raise ValueError("duplicate or unowned exit")
        event = dict(
            symbol=symbol, signal=day, reason=reason, evidence=proof, orders=[],
            deferred=[], filled=None,
        )
        self.live[symbol] = event
        self.events.append(event)
        book.audit["exit_signals"] += 1
        book.audit["exit_" + reason + "_signals"] += 1
        book.audit["off_cycle_exits"] += not checkpoint

    def decide(self, book, market, menu, equity):
        cfg, day, audit = book.setup, market.day, book.audit
        if day != menu.day or day != book.days[-1] or book.tariffs != orders.HUAXIN:
            raise ValueError("unmatched session or fee basis")
        age = len(book.days) - 1 - cfg.offset
        if age < 0:
            return None
        # The base book reconciles its fixed calendar separately from daily evaluations.
        checkpoint = age % cfg.interval == 0
        audit["decisions"] += checkpoint
        audit["signal_closes"] += 1
        close = menu.close
        for s in sorted(book.holdings):
            if s in self.live:
                continue
            reason = _reason(close, s, self.sell, audit)
            if reason:
                self._start(book, day, s, *reason, checkpoint)
        if (
            self.sell in ("cut_or_replace", "cut_or_reinvest") and not self.live
            and len(book.holdings) == orders.SEATS
        ):
            choice = _switch(book, market, equity, close)
            if choice:
                self._start(book, day, choice[0], "replace", choice[1], checkpoint)
        new = {}
        if self.daily or checkpoint:
            audit["entry_closes"] += 1
            if len(book.holdings) < self.budget.seats:
                new = _entries(book, market, equity, close[self.queue], budget=self.budget)
        if not self.live and not new:
            return None
        keep = {
            s: orders.Target(n, self.budget.weight)
            for s, n in book.holdings.items() if s not in self.live
        }
        return {**keep, **new}

    def frozen(self, book, market):
        pending = {o.symbol: o for o in book.pending if o.quantity < 0}
        if not pending.keys() <= self.live.keys() <= book.holdings.keys():
            raise ValueError("sale without matching intent")
        for s, event in self.live.items():
            if s not in pending:
                event["deferred"].append(market.day)
                book.audit["exit_deferred"] += 1
                continue
            order = pending[s]
            if order.quantity != -book.holdings[s] or order.signal != market.day:
                raise ValueError("exit quantity or signal drift")
            event["orders"].append([order.signal, order.quantity, order.limit, None, None])
            book.audit["exit_orders"] += 1

    def opened(self, book, market, buys, sells, first):
        if not sells.keys() <= self.live.keys():
            raise ValueError("unexplained sale")
        if not book.pending:
            return
        sent = book.log[-len(book.pending):]
        fills = {f[2]: f for f in book.fills[first:]}
        for signal, day, s, n, limit, _, reason in sent:
            if day != market.day or day <= signal:
                raise ValueError("same-day or mismatched execution")
            if n > 0:
                if s in buys:
                    self.entries.append((signal, day, s, n, fills[s][5]))
                continue
            event = self.live[s]
            attempt = event["orders"][-1]
            if attempt != [signal, n, limit, None, None]:
                raise ValueError("execution does not match frozen sale")
            attempt[3:] = [day, reason]
            if s not in sells:
                book.audit["exit_rejects"] += 1
                continue
            if s in book.holdings or sells[s] != -n or fills[s][3] != n:
                raise ValueError("partial or inconsistent sale")
            event["filled"] = (day, fills[s][5])
            del self.live[s]
            book.audit["exit_fills"] += 1

    def finish(self, book):
        pending = sum(o.quantity < 0 for o in book.pending)
        a = book.audit
        if (
            len(self.events) != a["exit_signals"]
            or len(self.live) + a["exit_fills"] != len(self.events)
            or len(self.entries) + a["exit_fills"] != len(book.fills)
            or sum(len(e["orders"]) for e in self.events) != a["exit_orders"]
            or a["exit_orders"] != a["exit_fills"] + a["exit_rejects"] + pending
            or not self.live.keys() <= book.holdings.keys()
            or a["exit_fills"] != sum(e["filled"] is not None for e in self.events)
        ):
            raise ValueError("unreconciled exit journal")
        a["exit_pending"] = pending
        a["exit_unresolved"] = len(self.live)
        return dict(exits=self.events, entries=self.entries)
