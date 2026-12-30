"""A full exit may change H's first post-sale queue once, never a later one."""

from collections import Counter
from decimal import Decimal as D
from types import SimpleNamespace

from scripts.research import income_growth_pair as pairs, mixed_cash_orders as orders
from scripts.research.pure_stock_signals import Signals

NAME = "exit_growth_switch"
ORDINARY_QUEUE = "exit_growth_queue"
PROFIT = "exit_growth_profit"
ARMS = (NAME, ORDINARY_QUEUE, PROFIT)


def _report(item):
    record = dict(
        day=item.day,
        batch_id=item.batch_id,
        sha256=item.sha256,
        profit=item.profit,
        prior_profit=item.prior_profit,
    )
    if item.sector == "bank":
        record.update(npl_pct=item.npl_pct, prior_npl_pct=item.prior_npl_pct)
    else:
        record.update(cash=item.cash, prior_cash=item.prior_cash)
    return record


def _prioritize(menu, target):
    picks = menu.close["income"]
    (first,) = (p for p in picks if p.symbol == target)
    queue = (first, *(p for p in picks if p.symbol != target))
    return SimpleNamespace(day=menu.day, close={"income": queue})


def _first_orders(book, sales):
    """Join a purchase by its signal close, never by the next successful fill."""
    filled = {(f[0], f[2]): f for f in book.fills if f[3] > 0 and f[0] in sales}
    orders_by_day = {}
    for signal, opened, symbol, n, limit, reserve, reason in book.log:
        if n <= 0 or signal not in sales:
            continue
        if signal in orders_by_day or opened <= signal:
            raise ValueError("duplicate or premature replacement")
        detail = dict(
            signal=signal,
            opened=opened,
            symbol=symbol,
            quantity=n,
            limit=limit,
            reserve=reserve,
            reason=reason,
        )
        fill = filled.pop((signal, symbol), None)
        if fill is None:
            detail["status"] = "rejected"
        else:
            if (
                fill[:5] != (signal, opened, symbol, n, limit)
                or not 0 < -fill[7] <= reserve
                or -fill[7] != n * fill[5] + fill[6]
                or fill[9] != reason
            ):
                raise ValueError("growth replacement differs from frozen order")
            detail.update(status="filled", price=fill[5], cost=fill[6])
        orders_by_day[signal] = detail
    for order in book.pending:
        if order.signal in sales and order.quantity > 0:
            if order.signal in orders_by_day:
                raise ValueError("duplicate pending growth replacement")
            orders_by_day[order.signal] = dict(
                status="pending",
                signal=order.signal,
                symbol=order.symbol,
                quantity=order.quantity,
                limit=order.limit,
                reserve=order.reserve,
            )

    if filled:
        raise ValueError("growth replacement without an order")
    return orders_by_day


def _reconcile(book, events, checks):
    sales = {e["filled"][0] for e in events if e["filled"]}
    orders_by_day = _first_orders(book, sales)
    counts = Counter()
    switches = []
    for event, check in zip(events, checks, strict=True):
        detail = dict(check, hit=False)
        switches.append(detail)
        if not event["filled"]:
            continue
        if detail["valid"] is None or detail["tax"] is None or detail["tax"] < 0:
            raise ValueError("unreviewed sale close")
        counts["valid"] += detail["valid"]
        counts["priority"] += detail["priority"]
        order = orders_by_day.pop(event["filled"][0], None)
        if order is None:
            detail["status"] = "no_order"
            counts["no_order"] += 1
            continue
        counts["orders"] += 1
        detail.update(order)
        if order["status"] != "filled":
            counts["rejects" if order["status"] == "rejected" else "pending"] += 1
            continue
        counts["fills"] += 1
        detail["hit"] = order["symbol"] == event["evidence"]["target"]
        if detail["hit"]:
            counts["hits"] += 1
        elif order["symbol"] == event["symbol"]:
            counts["same"] += 1
        else:
            counts["other"] += 1
    if (
        orders_by_day
        or len(sales) != book.audit["exit_fills"]
        or len(sales) != counts["no_order"] + counts["orders"]
        or counts["orders"] != counts["pending"] + counts["rejects"] + counts["fills"]
        or sum((s["tax"] for s in switches if s["tax"] is not None), D()) != book.stocks._tax
    ):
        raise ValueError("unreconciled growth replacements")
    for key in (
        "valid",
        "priority",
        "no_order",
        "orders",
        "pending",
        "rejects",
        "fills",
        "hits",
        "same",
        "other",
    ):
        book.audit["growth_" + key] = counts[key]
    return switches


class _Growth(Signals):
    def __init__(self, name):
        super().__init__("exit_daily")
        self.name = name
        self.used, self._opened = set(), {}
        self._pair = self._prior_tax = None
        self._checks = []

    def opened(self, book, market, buys, sells, first):
        super().opened(book, market, buys, sells, first)
        if sells:
            if self._pair is None or sells.keys() != {self._pair.old.symbol} or buys:
                raise ValueError("unmatched growth sale or simultaneous replacement")
            del self._opened[self._pair.old.symbol]
            # The stock ledger debits the sale after this hook, before today's decision.
            self._prior_tax = book.stocks._tax
        for symbol in buys:
            if symbol in self._opened:
                raise ValueError("unexpected addition to an existing growth position")
            self._opened[symbol] = market.day

    def _start_pair(self, book, day, pair, checkpoint):
        old, target = pair.old, pair.target
        keys = {(old.symbol, old.year), (target.symbol, target.year)}
        if (
            len(keys) != 2
            or keys & self.used
            or old.year != target.year
            or target.symbol in self._opened
            or self._opened[old.symbol] >= day
        ):
            raise ValueError("repeated or invalid growth pair")
        proof = dict(
            target=target.symbol,
            rank=pair.rank,
            quantity=pair.quantity,
            year=old.year,
            sector=old.sector,
            opened=self._opened[old.symbol],
            old_report=_report(old),
            target_report=_report(target),
        )
        self._start(book, day, old.symbol, self.name.removeprefix("exit_"), proof, checkpoint)
        self.used.update(keys)
        self._pair = pair
        self._checks.append(dict(status="unsold", valid=None, priority=False, tax=None))

    def decide(self, book, market, menu, equity):
        cfg, day = book.setup, market.day
        if (
            cfg.name != self.name
            or day != menu.day
            or day != book.days[-1]
            or book.tariffs != orders.HUAXIN
            or self._opened.keys() != book.holdings.keys()
        ):
            raise ValueError("inconsistent growth account, session or holdings")
        age = len(book.days) - 1 - cfg.offset
        if self._prior_tax is not None:
            if self.live or self.events[-1]["filled"][0] != day:
                raise ValueError("growth recheck outside the sale close")
            valid = pairs.recheck(self._pair, market, menu)
            priority = valid and self.name != ORDINARY_QUEUE
            self._checks[-1].update(
                valid=valid,
                priority=priority,
                tax=book.stocks._tax - self._prior_tax,
            )
            if priority:
                menu = _prioritize(menu, self._pair.target.symbol)
            self._pair = self._prior_tax = None
        elif age >= 0 and len(book.holdings) == self.budget.seats and not self.live:
            pair = pairs.choose(
                book, market, menu, equity, self._opened, self.used, profit_only=self.name == PROFIT
            )
            if pair is not None:
                self._start_pair(book, day, pair, age % cfg.interval == 0)
        return super().decide(book, market, menu, equity)

    def finish(self, book):
        journal = super().finish(book)
        consumed = {
            (s, event["evidence"]["year"])
            for event in self.events
            for s in (event["symbol"], event["evidence"]["target"])
        }
        if (
            self.used != consumed
            or len(self.used) != 2 * len(self.events)
            or self._prior_tax is not None
            or (self._pair is not None) != bool(self.live)
            or len(self.entries) != len(book.holdings) + book.audit["exit_fills"]
            or self._opened.keys() != book.holdings.keys()
        ):
            raise ValueError("unreconciled growth pair journal")
        journal["switches"] = _reconcile(book, self.events, self._checks)
        return journal


def policy(name):
    if name not in ARMS:
        raise ValueError("unknown growth switch policy")
    return _Growth(name)
