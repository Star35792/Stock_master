"""Point-in-time peer opportunities. Reading the observations never creates an order."""

from collections import deque
from decimal import Decimal as D

from scripts.research import pure_stock_signals as signals

VERSION = "pure_peer_switch_v1"
PLAN = "20261228-2210-pure-stock-peer-switch"
CONTROL = ("old", "inc_stocks", "exit_hold", "exit_daily")
DIRECT, PRIMARY = "exit_peer_open", "exit_peer_dominant"
CONTROLS = (
    (DIRECT, "exit_daily"), (PRIMARY, "exit_daily"), (PRIMARY, DIRECT),
)
LAG = 20
orders = signals.orders


def contract():
    return {
        name: dict(
            queue="income", daily=True, sell=reason, lag=LAG, same_industry=True,
            full_only=True, first_viable_by=["rank", "incumbent"], unordered_once_per_year=True,
            no_prefunding=True, max_replacement_orders=1, no_cash_topup=True,
            cash_years=3 if name == PRIMARY else 0, research_only=True, automatic_promotion=False,
        )
        for name, reason in ((DIRECT, "peer"), (PRIMARY, "dominance"))
    }


def _quality(close, old, new, held, quantity, friction):
    """Three prior calendar years. The signed cash panel drops ambiguous share actions."""
    pair = close.watch.get(old), close.watch.get(new)
    if any(w is None or w.annual_cash is None for w in pair):
        return dict(status="missing_cash")
    a, b = pair
    if any(
        len(w.annual_cash) != 3
        or any(not isinstance(v, D) or not v.is_finite() or v <= 0 for v in w.annual_cash)
        for w in pair
    ):
        raise ValueError("invalid executed cash history")
    differences = [y*quantity-x*held for x, y in zip(a.annual_cash, b.annual_cash, strict=True)]
    proof = dict(
        original_cash=a.annual_cash, replacement_cash=b.annual_cash, differences=differences,
        original_liquidity=a.liquidity, replacement_liquidity=b.liquidity,
        original_volatility=a.volatility, replacement_volatility=b.volatility,
    )
    if min(differences) <= 0:
        status = "cash_not_higher"
    elif min(differences) <= friction:
        status = "cash_below_cost"
    elif any(w.liquidity is None or w.volatility is None for w in pair):
        status = "missing_liquidity_or_volatility"
    elif b.liquidity < a.liquidity:
        status = "lower_liquidity"
    elif b.volatility > a.volatility:
        status = "higher_volatility"
    else:
        status = "dominant"
    return dict(status=status, **proof)


def _room(book, market, equity, industry, *, excluding=None):
    used = sum((
        book.prices[s] * n for s, n in book.holdings.items()
        if s != excluding and market.industry(s) == industry
    ), D())
    return min(equity*orders.SEAT, equity*orders.INDUSTRY-used)


def _offer(book, market, equity, menu, old, pick):
    new, day, stress = pick.symbol, market.day, book.setup.stress
    actions = market.inputs.events.get(day, {})
    if old in actions or new in actions:
        return "action"
    if any(
        market.policy.status.get((s, day)) not in ("normal", "st", "star_st")
        or not market.listed(s) or market.record(s)[0] is None for s in (old, new)
    ):
        return "not_tradable"
    _, floor = market.reservation(old)
    ceiling, _ = market.reservation(new)
    if floor is None or ceiling is None:
        return "no_limits"
    held, mark = book.holdings[old], book.prices[old]
    tax = signals._latent(book, day, old)
    tariff = book.tariffs
    sale = orders.quote(stress, old, day, "sell", floor, held, tariffs=tariff)
    net = sale.cash_change-tax
    if net <= 0:
        return "sale_insufficient"
    room = _room(book, market, equity, pick.industry, excluding=old)
    budget = min(room, net)
    quantity, reserve = orders.buy(stress, new, day, ceiling, budget, tariffs=tariff)
    if not quantity:
        return "no_lot"
    price = market.mark(new)
    fees = orders.quote(stress, old, day, "sell", mark, held, tariffs=tariff).total_cost
    cost = orders.quote(stress, new, day, "buy", price, quantity, tariffs=tariff).total_cost
    friction = fees+cost+tax
    return dict(
        old=old, candidate=new, industry=pick.industry, held=held, quantity=quantity,
        old_mark=mark, new_mark=price, sell_floor=floor, buy_ceiling=ceiling,
        sale_net=net, room=room, reserve=reserve, sell_cost=fees, buy_cost=cost,
        latent_tax=tax, total_cost=friction,
        quality=_quality(menu.close, old, new, held, quantity, friction),
    )


def key(day, old, new):
    return day.year, *sorted((old, new))


class History:
    """The prior endpoint holds only dated positions and the then-visible B members."""

    def __init__(self):
        self.samples, self.since = deque(maxlen=LAG), {}

    def advance(self, book, market, menu):
        day = market.day
        if (
            not book.days or book.days[-1] != day or day != menu.day
            or self.samples and self.samples[-1][0] >= day
            or book.tariffs != orders.HUAXIN
        ):
            raise ValueError("misaligned peer clock or tariff")
        lag = self.samples[0] if len(self.samples) == LAG else None
        if lag and (
            book.days[-LAG-1] != lag[0] or menu.previous != frozenset(lag[2])
        ):
            raise ValueError("changed B membership or 20-session endpoint")
        self.since = {s: self.since.get(s, day) for s in book.holdings}
        labels = {s: market.industry(s) for s in book.holdings}
        queue = {
            p.symbol: (i, p.industry) for i, p in enumerate(menu.close["income"], 1)
        }
        self.samples.append((day, labels, queue))
        return lag

    def choice(self, book, market, menu, equity, lag, used, counts):
        counts["observations"] += 1
        if len(book.holdings) != orders.SEATS:
            return "not_full"
        if lag is None:
            return "no_history"
        earlier, held, prior = lag
        day, labels, queue = self.samples[-1]
        eligible = sorted(
            s for s in book.holdings
            if self.since[s] <= earlier and s in held and s not in prior and s not in queue
        )
        if not eligible:
            return "no_lagging_holding"
        ready = [
            s for s in eligible if labels[s] == held[s] and labels[s] not in (None, "", "unknown")
        ]
        if not ready:
            return "unknown_or_changed_industry"
        stage = "no_two_date_challenger"
        for pick in menu.close["income"]:
            t = pick.symbol
            if t not in prior or t in book.holdings or t in held:
                continue
            if market.industry(t) != pick.industry:
                raise ValueError("different peer industry on the entry panel")
            if stage == "no_two_date_challenger":
                stage = "no_matching_industry"
            for s in ready:
                if prior[t][1] != labels[s] or labels[s] != pick.industry:
                    continue
                stage = "no_viable_exchange"
                if key(day, s, t) in used:
                    counts["pairs_repeated"] += 1
                    continue
                offer = _offer(book, market, equity, menu, s, pick)
                if isinstance(offer, str):
                    counts["pairs_"+offer] += 1
                    continue
                offer.update(
                    earlier=earlier, held_since=self.since[s], prior_rank=prior[t][0],
                    rank=queue[t][0], day=day,
                )
                return offer
        return stage


class Policy(signals.Signals):
    """One sale intent at a time, followed by one funded attempt at its named replacement."""

    def __init__(self, name):
        if name not in (DIRECT, PRIMARY):
            raise ValueError("unknown peer policy")
        super().__init__("exit_daily")
        self.name = name
        self.history, self.used = History(), set()
        self.sold = self.purchase = self.fallback = None
        self.buy_signals, self.buying = [], {}

    def prefix(self):
        return dict(
            live=sorted(self.live), events=self.events, entries=self.entries,
            samples=list(self.history.samples), since=self.history.since, used=sorted(self.used),
            sold=self.sold, purchase=self.purchase, fallback=self.fallback,
            buy_signals=self.buy_signals, buying=sorted(self.buying),
        )

    def _failed(self, book, event, reason):
        event["replacement"]["status"] = reason
        book.audit["peer_"+reason] += 1
        self.fallback = event
        return {}

    def _reinvest(self, book, market, menu, equity):
        event, before = self.sold
        self.sold = None
        offer, sale = event["evidence"], event["sale"]
        tax = book.stocks._tax-before
        s = offer["candidate"]
        if (
            sale["day"] != market.day or event["symbol"] in book.holdings
            or s in book.holdings or tax < 0 or self.purchase or self.fallback
        ):
            raise ValueError("unmatched peer sale or tax")
        sale.update(tax=tax, net=sale["cash_change"]-tax)
        purchase = event["replacement"] = dict(signal=market.day, symbol=s)
        candidate = next((p for p in menu.close["income"] if p.symbol == s), None)
        if candidate is None:
            return self._failed(book, event, "left_queue")
        if offer["industry"] != candidate.industry or market.industry(s) != offer["industry"]:
            return self._failed(book, event, "industry_changed")
        if s in market.inputs.events.get(market.day, {}):
            return self._failed(book, event, "new_action")
        limit, _ = market.reservation(s)
        if limit is None:
            return self._failed(book, event, "not_permitted")
        available = min(book.cash, sale["net"], _room(book, market, equity, offer["industry"]))
        n, reserve = orders.buy(
            book.setup.stress, s, market.day, limit, available, offer["quantity"],
            tariffs=book.tariffs,
        )
        purchase.update(budget=available, quantity=n, reserve=reserve, limit=limit)
        if not n:
            return self._failed(book, event, "insufficient")
        self.purchase = event
        purchase["status"] = "planned"
        return {s: orders.Target(n, orders.SEAT)}

    def decide(self, book, market, menu, equity):
        cfg, audit = book.setup, book.audit
        age = len(book.days)-1-cfg.offset
        if age < 0:
            return None
        if self.purchase or self.buying or self.name != cfg.name:
            raise ValueError("unreconciled peer purchase")
        checkpoint = age % cfg.interval == 0
        audit["decisions"] += checkpoint
        audit["signal_closes"] += 1
        audit["entry_closes"] += 1
        lag = self.history.advance(book, market, menu)
        new = {}
        if self.sold:
            new = self._reinvest(book, market, menu, equity)
        elif not self.live:
            if len(book.holdings) < orders.SEATS:
                new = signals._entries(book, market, equity, menu.close["income"])
            else:
                offer = self.history.choice(book, market, menu, equity, lag, self.used, audit)
                if isinstance(offer, str):
                    audit["peer_"+offer] += 1
                elif self.name == PRIMARY and offer["quality"]["status"] != "dominant":
                    audit["peer_"+offer["quality"]["status"]] += 1
                else:
                    s, t = offer["old"], offer["candidate"]
                    self.used.add(key(market.day, s, t))
                    reason = "dominance" if self.name == PRIMARY else "peer"
                    self._start(book, market.day, s, reason, offer, checkpoint)
        if not self.live and not new:
            return None
        for rank, (s, target) in enumerate(new.items(), 1):
            signal = dict(
                signal=market.day, symbol=s, target=target.shares, rank=rank,
                replacement=self.purchase is not None, status="planned",
            )
            self.buy_signals.append(signal)
            self.buying[s] = signal
            audit["buy_signals"] += 1
        keep = {
            s: orders.Target(n, orders.SEAT)
            for s, n in book.holdings.items() if s not in self.live
        }
        return {**keep, **new}

    def frozen(self, book, market):
        super().frozen(book, market)
        sent = {o.symbol: o for o in book.pending if o.quantity > 0}
        if not sent.keys() <= self.buying.keys():
            raise ValueError("unexplained peer buy")
        for s, signal in tuple(self.buying.items()):
            order = sent.get(s)
            if order is None:
                signal["status"] = "deferred"
                book.audit["buy_deferred"] += 1
                del self.buying[s]
            else:
                signal.update(status="pending", limit=order.limit, quantity=order.quantity)
        if self.purchase:
            if not book.pending:
                self._failed(book, self.purchase, "deferred")
                self.purchase = None
                return
            order, = book.pending
            target = self.purchase["replacement"]
            if (
                order.symbol != target["symbol"] or order.quantity != target["quantity"]
                or order.reserve != target["reserve"] or order.limit != target["limit"]
                or order.signal != target["signal"] or order.reserve > target["budget"]
            ):
                raise ValueError("changed peer reservation")
            target["status"] = "pending"
            book.audit["peer_orders"] += 1

    def opened(self, book, market, buys, sells, first):
        sold = {s: self.live[s] for s in sells}
        super().opened(book, market, buys, sells, first)
        if self.buying:
            for _, d, s, n, _, _, reason in book.log[-len(book.pending):]:
                signal = self.buying.pop(s)
                if n != signal["quantity"] or not 0 < n <= signal["target"]:
                    raise ValueError("unmatched peer buy size")
                signal.update(
                    execution_day=d, result=reason, status="filled" if s in buys else "rejected",
                )
                book.audit["buy_rejects"] += s not in buys
        if sold:
            event, = sold.values()
            fill, = book.fills[first:]
            if self.sold or self.purchase or self.fallback or fill[3] >= 0 or buys:
                raise ValueError("overlapping peer sale")
            event["sale"] = dict(
                day=market.day, quantity=-fill[3], price=fill[5], cost=fill[6], cash_change=fill[7],
            )
            self.sold = event, book.stocks._tax
        elif self.purchase:
            event = self.purchase
            self.purchase = None
            item = event["replacement"]
            signal, stamp, s, n, _, _, reason = book.log[-1]
            if (
                signal != item["signal"] or s != item["symbol"] or stamp != market.day
                or n != item["quantity"] or item["status"] != "pending"
            ):
                raise ValueError("unmatched peer execution")
            item.update(day=stamp, result=reason)
            if s not in buys:
                self._failed(book, event, "rejected")
                return
            fill, = book.fills[first:]
            if -fill[7] > item["reserve"] or fill[3] != n:
                raise ValueError("peer purchase exceeded proceeds")
            item.update(status="filled", price=fill[5], cost=fill[6], debit=-fill[7])
            book.audit["peer_fills"] += 1
        elif self.fallback and buys:
            fill, = book.fills[first:]
            self.fallback["fallback"] = dict(day=market.day, symbol=fill[2], quantity=fill[3])
            self.fallback = None

    def finish(self, book):
        if (
            self.sold or len(self.used) != len(self.events)
            or any(("replacement" in e) != bool(e["filled"]) for e in self.events)
        ):
            raise ValueError("lost peer intent, sale or replacement")
        return dict(super().finish(book), buy_signals=self.buy_signals)
