"""H initial purchases followed by single-session, one-lot quantity adjustments."""

from collections import Counter
from datetime import timedelta
from decimal import Decimal as D
from functools import lru_cache

from app.backtest.cash_dividend_tax import holding_rate
from app.backtest.cash_fees import money
from app.market.cash_trading import LOT, quantity_rejection
from app.strategies import income_variance as variance
from scripts.research import mixed_cash_orders as orders
from scripts.research.income_payout import _funded
from scripts.research.pure_stock_signals import Signals

ADD = "income_resize_add"
CUT = "income_resize_cut"
NAME = "income_resize"
CONTROL = "income_resize_cash"
ARMS = (ADD, CUT, NAME, CONTROL)


@lru_cache(maxsize=1024)
def _tax_cap(lots, held, earliest):
    """One FIFO sale. Round the combined debit once, exactly as the tax ledger does."""
    if sum(lot.quantity for lot in lots) != held:
        raise ValueError("unmatched FIFO inventory")
    remaining, tax = LOT, D()
    for lot in lots:
        take = min(lot.quantity, remaining)
        if lot.rights:
            tax += take * lot.per_share * holding_rate(lot.acquired, earliest)
        remaining -= take
        if not remaining:
            return money(tax)
    raise ValueError("insufficient FIFO inventory")


def _cuts(book, market):
    # No future calendar lookup. The applicable rate can only fall after tomorrow.
    earliest = market.day + timedelta(days=1)
    lots = book.stocks.tax.lots
    candidates = {}
    for s, held in book.holdings.items():
        if held < 2 * LOT or quantity_rejection("sell", LOT, held=held, sellable=held):
            continue
        _, floor = market.reservation(s)
        if floor is None:
            continue
        quote = orders.quote(
            book.setup.stress, s, market.day, "sell", floor, LOT, tariffs=book.tariffs
        )
        cap = _tax_cap(lots[s], held, earliest)
        if book.cash + quote.cash_change >= cap:
            # freeze() reserves only the trading debit. This is the sole order.
            candidates[s] = dict(
                limit=floor, quantity=-LOT, reserve=max(D(), -quote.cash_change), tax_cap=cap
            )
    return candidates


def _series(book, market, menu):
    day = market.day
    impact = menu.impact
    count = variance.WINDOW + 1
    if impact.day != day or (len(book.days) >= count and impact.start != book.days[-count]):
        raise ValueError("misaligned resize window")
    result = {}
    actions = market.inputs.events.get(day, {})
    for s in book.holdings:
        item = menu.series.get(s)
        if item is None:
            return None
        observation = impact.rows.get(s)
        quote = observation.quote if observation is not None else None
        action = actions.get(s)
        if (
            impact.start is None
            or quote is None
            or quote.amount_fen is None
            or item.close_fen != quote.close_fen
            or item.close_fen != 100 * book.prices[s]
            or (s, day) in market.inputs.marks
            or (s, day) in market.inputs.suspended_days
            or (action and (action.kind != "cash_dividend" or action.extra_shares))
            or quote.cash_per_share != (action.cash_per_share if action else 0)
        ):
            raise ValueError("resize evidence differs from settlement")
        result[s] = item
    return result


def _order(event):
    return orders.Order(
        event["signal"], event["symbol"], event["quantity"], event["limit"], event["reserve"], False
    )


class _Resizing(Signals):
    def __init__(self, name):
        super().__init__("exit_daily")
        self.name = name
        self.resizes = []
        self._pending = self._settling = None

    def decide(self, book, market, menu, equity):
        if self._pending is not None or book.setup.name != self.name:
            raise ValueError("pending resize or inconsistent account")
        # opened() precedes stocks.close(). Only here has today's tax been debited.
        if self._settling is not None:
            event, prior = self._settling
            tax = book.stocks._tax - prior
            if not D() <= tax <= event["tax_cap"] or event["opened"] != market.day:
                raise ValueError("sale outside reserved tax exposure")
            event["tax"] = tax
            self._settling = None
        base = super().decide(book, market, menu, equity)
        if len(book.holdings) != orders.SEATS or len(book.days) <= book.setup.offset:
            return base
        if base is not None:
            raise ValueError("unexpected full-book entry")
        audit = book.audit
        series = _series(book, market, menu)
        if series is None:
            audit["resize_missing"] += 1
            return None
        # Only reuse one-lot affordability. All current settled cash is eligible.
        buys = {} if self.name == CUT else _funded(book, market, equity, book.cash)
        cuts = {} if self.name == ADD else _cuts(book, market)
        signal = variance.assess(
            equity,
            book.holdings,
            series,
            set(buys),
            set(cuts),
            cash_control=self.name == CONTROL,
        )
        side, s = signal.side, signal.symbol
        if side == "hold":
            audit["resize_hold"] += 1
            return None
        audit[f"resize_{side}_days"] += 1
        if s is None:
            return None
        terms = (buys if side == "add" else cuts)[s]
        n = terms["quantity"]
        self._pending = dict(
            signal=market.day,
            symbol=s,
            side=side,
            held=book.holdings[s],
            quantity=n,
            limit=terms["limit"],
            reserve=terms["reserve"],
            tax_cap=terms.get("tax_cap", D()),
            before=signal.before,
            after=signal.after,
            status="pending",
        )
        audit[f"resize_{side}_signals"] += 1
        return {
            symbol: orders.Target(held + (n if s == symbol else 0), orders.SEAT)
            for symbol, held in book.holdings.items()
        }

    def frozen(self, book, market):
        event = self._pending
        if event is None:
            return super().frozen(book, market)
        if (
            book.pending != (_order(event),)
            or event["signal"] != market.day
            or (self.resizes and self.resizes[-1] is event)
        ):
            raise ValueError("resize order differs from close decision")
        self.resizes.append(event)
        book.audit[f"resize_{event['side']}_orders"] += 1

    def opened(self, book, market, buys, sells, first):
        event = self._pending
        if event is None:
            return super().opened(book, market, buys, sells, first)
        order = _order(event)
        day, s, n = market.day, order.symbol, order.quantity
        row = book.log[-1]
        if (
            book.pending != (order,)
            or day <= order.signal
            or row[:6] != (order.signal, day, s, n, order.limit, order.reserve)
        ):
            raise ValueError("execution differs from resize order")
        event.update(opened=day, reason=row[6])
        self._pending = None
        fills = book.fills[first:]
        if not fills and not buys and not sells:
            event["status"] = "rejected"
            book.audit[f"resize_{event['side']}_rejects"] += 1
            return
        if (
            len(fills) != 1
            or fills[0][:5] != row[:5]
            or buys != ({s: LOT} if n > 0 else {})
            or sells != ({s: LOT} if n < 0 else {})
            or book.holdings[s] != event["held"] + n
            or book.holdings[s] < LOT
        ):
            raise ValueError("inconsistent one-lot fill")
        price, cost, change = fills[0][5:8]
        if change != -price * n - cost or -change > order.reserve:
            raise ValueError("unfunded resize fill")
        event.update(status="filled", price=price, cost=cost, tax=D())
        if n < 0:
            self._settling = event, book.stocks._tax
        book.audit[f"resize_{event['side']}_fills"] += 1

    def finish(self, book):
        # The base journal assumes a sale always empties a seat. Here every seat survives.
        audit = book.audit
        status = Counter((e["side"], e["status"]) for e in self.resizes)
        for side in ("add", "cut"):
            prefix = f"resize_{side}_"
            pending = int(self._pending is not None and self._pending["side"] == side)
            audit[prefix + "pending"] = pending
            if (
                status[side, "pending"] != pending
                or status[side, "filled"] != audit[prefix + "fills"]
                or status[side, "rejected"] != audit[prefix + "rejects"]
                or audit[prefix + "signals"] != audit[prefix + "orders"]
                or audit[prefix + "orders"]
                != pending + audit[prefix + "fills"] + audit[prefix + "rejects"]
            ):
                raise ValueError("unreconciled resize counts")
        fills = [e for e in self.resizes if e["status"] == "filled"]
        fields = ("signal", "opened", "symbol", "quantity", "limit", "price", "cost")
        if (
            self.events
            or self.live
            or self._settling is not None
            or len(self.resizes) != audit["resize_add_orders"] + audit["resize_cut_orders"]
            or (self._pending is not None and book.pending != (_order(self._pending),))
            or len(self.entries) != len(book.holdings)
            or {entry[2] for entry in self.entries} != book.holdings.keys()
            or len(self.entries) + len(fills) != len(book.fills)
            or sum((e["tax"] for e in fills), D()) != book.stocks._tax
            or any(
                tuple(event[k] for k in fields) != fill[:7]
                for event, fill in zip(fills, book.fills[len(self.entries) :], strict=True)
            )
        ):
            raise ValueError("unreconciled resize journal")
        audit["exit_pending"] = audit["exit_unresolved"] = 0
        return dict(entries=self.entries, exits=[], resizes=self.resizes)


def policy(name):
    if name not in ARMS:
        raise ValueError("unknown resize policy")
    return _Resizing(name)
