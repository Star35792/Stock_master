"""Research-only additions to an eight-stock income book using settled cash."""

from collections import Counter
from decimal import Decimal

from scripts.research import mixed_cash_orders as orders
from scripts.research.pure_stock_signals import Signals

NAME = "income_refill"


def _order(event):
    return orders.Order(
        event["signal"], event["symbol"], event["quantity"], event["limit"], event["reserve"], False
    )


class Refill(Signals):
    """Keep the original entries and no-sale policy. Reassess each addition at the close."""

    def __init__(self):
        super().__init__("exit_daily")
        self.refills = []
        self._pending = []

    def decide(self, book, market, menu, equity):
        if self._pending:
            raise ValueError("previous refill order still pending")
        base = super().decide(book, market, menu, equity)
        held = book.holdings
        if len(held) != orders.SEATS or len(book.days) <= book.setup.offset:
            return base

        cash, targets = book.cash, {}
        allocated = Counter()
        for s, n in held.items():
            allocated[market.industry(s)] += book.prices[s] * n
        for rank, pick in enumerate(menu.close["income"], 1):
            s = pick.symbol
            if s not in held:
                continue
            if pick.industry != market.industry(s) or s in targets:
                raise ValueError("invalid refill candidate")
            book.audit["refill_eligible"] += 1
            value = held[s] * book.prices[s]
            room = min(
                cash,
                equity * orders.SEAT - value,
                equity * orders.SYMBOL - value,
                equity * orders.INDUSTRY - allocated[pick.industry],
            )
            up, _ = market.reservation(s)
            if up is None or room < up * orders.LOT:
                continue
            n, reserve = orders.buy(
                book.setup.stress, s, market.day, up, room, tariffs=book.tariffs
            )
            if not n:
                continue
            self._pending.append(
                dict(
                    signal=market.day,
                    symbol=s,
                    rank=rank,
                    held=held[s],
                    close=book.prices[s],
                    equity=equity,
                    room=room,
                    quantity=n,
                    limit=up,
                    reserve=reserve,
                    status="pending",
                )
            )
            book.audit["refill_signals"] += 1
            targets[s] = orders.Target(held[s] + n, orders.SEAT)
            cash -= reserve
            allocated[pick.industry] += reserve
        if not targets:
            return None
        # Keep all untouched shares. Freeze allocates cash in target insertion order.
        targets.update(
            {s: orders.Target(n, orders.SEAT) for s, n in held.items() if s not in targets}
        )
        return targets

    def frozen(self, book, market):
        super().frozen(book, market)
        if self._pending:
            if tuple(map(_order, self._pending)) != book.pending:
                raise ValueError("refill order differs from funded signal")
            book.audit["refill_orders"] += len(self._pending)
            self.refills.extend(self._pending)

    def opened(self, book, market, buys, sells, first):
        super().opened(book, market, buys, sells, first)
        if not self._pending:
            return
        fills = {f[2]: f for f in book.fills[first:]}
        sent = book.log[-len(book.pending) :]
        for event, row in zip(self._pending, sent, strict=True):
            signal, day, s, n, limit, reserve, reason = row
            if _order(event) != orders.Order(signal, s, n, limit, reserve, False):
                raise ValueError("refill log differs from order")
            event.update(opened=day, reason=reason)
            if s not in buys:
                event.update(status="rejected")
                book.audit["refill_rejects"] += 1
                continue
            fill = fills[s]
            if buys[s] != n or book.holdings[s] != event["held"] + n or fill[:5] != row[:5]:
                raise ValueError("inconsistent refill quantity or fill")
            price, cost, change = fill[5:8]
            if n * price + cost != -change or not 0 < -change <= reserve:
                raise ValueError("unfunded refill")
            event.update(status="filled", price=price, cost=cost, debit=-change)
            book.audit["refill_fills"] += 1
        self._pending.clear()

    def finish(self, book):
        journal = super().finish(book)
        a = book.audit
        a["refill_pending"] = len(self._pending)
        filled = [e for e in self.refills if e["status"] == "filled"]
        if (
            len(self.refills) != a["refill_signals"]
            or len(self.refills) != a["refill_orders"]
            or len(filled) != a["refill_fills"]
            or sum(e["status"] == "rejected" for e in self.refills) != a["refill_rejects"]
            or len(self.refills) != len(filled) + a["refill_rejects"] + a["refill_pending"]
            or len(self.entries) != len(book.holdings) + len(filled)
            or (self._pending and tuple(map(_order, self._pending)) != book.pending)
        ):
            raise ValueError("unreconciled refill journal")
        return dict(
            journal,
            refills=self.refills,
            refill_notional=sum((e["price"] * e["quantity"] for e in filled), Decimal()),
            refill_cost=sum((e["cost"] for e in filled), Decimal()),
            refill_debit=sum((e["debit"] for e in filled), Decimal()),
        )
