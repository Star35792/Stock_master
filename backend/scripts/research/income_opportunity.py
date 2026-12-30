"""One fully funded income comparison per incumbent. Execution remains H's daily book."""

from collections import Counter
from decimal import Decimal
from itertools import chain, tee
from types import SimpleNamespace

from scripts.research import pure_peer_switch as peers, pure_stock_signals as signals

NAME = "exit_income_opportunity"
CONTROL = "exit_income_opportunity_any"
ARMS = (NAME, CONTROL)


def _advantage(offer):
    """Three times the one-year net advantage, avoiding a rounded repeating quotient."""
    terms = offer["quality"]
    if "differences" not in terms:
        return "missing_cash"
    a, b = terms["original_volatility"], terms["replacement_volatility"]
    if a is None or b is None:
        return "missing_volatility"
    if b > a:
        return "higher_volatility"
    # The peer rule's liquidity and worst-year tests do not enter this comparison.
    net = sum(terms["differences"], Decimal()) - 3 * offer["total_cost"]
    return net if net > 0 else "cash_below_cost"


def _preview(book, market, equity, queue, offer):
    """Only a consistency check. No changes to the original cash, seats, or equity."""
    held = book.holdings.copy()
    del held[offer["old"]]
    shadow = SimpleNamespace(
        holdings=held,
        prices=book.prices,
        cash=book.cash + offer["sale_net"],
        tariffs=book.tariffs,
        setup=book.setup,
    )
    return signals._entries(shadow, market, equity, queue).get(offer["candidate"])


def _comparison(book, market, menu, equity, old, available, used):
    # Determine the first mechanically feasible candidate before any ranking by economics.
    # An exhausted pair, missing evidence or failed preview never advances the queue.
    floor = market.reservation(old)[1]
    if floor is None:
        return "not_viable"
    proceeds = floor * book.holdings[old]
    for rank, pick, minimum in available:
        if minimum > proceeds:
            continue
        offer = peers._offer(book, market, equity, menu, old, pick)
        if isinstance(offer, str):
            if offer == "sale_insufficient":
                return "not_viable"
            continue
        if peers.key(market.day, old, pick.symbol) in used:
            return "repeated"
        advantage = _advantage(offer)
        if isinstance(advantage, str):
            return advantage
        preview = _preview(book, market, equity, menu.close["income"], offer)
        if preview is None:
            return "different_preview"
        terms = offer.pop("quality")
        return dict(
            **offer,
            rank=rank,
            equity=equity,
            cash=book.cash,
            preview_quantity=preview.shares,
            original_cash=terms["original_cash"],
            replacement_cash=terms["replacement_cash"],
            original_volatility=terms["original_volatility"],
            replacement_volatility=terms["replacement_volatility"],
            advantage_3x=advantage,
        )
    return "not_viable"


def _candidates(book, market, queue, equity, actions):
    seat = equity * peers.orders.SEAT
    for rank, pick in enumerate(queue, 1):
        if pick.symbol in book.holdings:
            continue
        if pick.industry != market.industry(pick.symbol):
            raise ValueError("changed opportunity industry")
        if pick.symbol in actions or not market.listed(pick.symbol):
            continue
        # A single lot must fit even before fees. Check this once per name to avoid
        # repeating the FIFO tax calculation for unaffordable pairs across all seats.
        ceiling, _ = market.reservation(pick.symbol)
        if ceiling is not None and (minimum := ceiling * peers.orders.LOT) <= seat:
            yield rank, pick, minimum


def _choice(book, market, menu, equity, used, *, control):
    actions = market.inputs.events.get(market.day, {})
    candidates = _candidates(book, market, menu.close["income"], equity, actions)
    first = next(candidates, None)
    if first is None:
        book.audit["opportunity_no_candidate"] += 1
        return None
    # Each seat starts at rank one. Only inspect a later name if some incumbent
    # cannot fund an earlier one, sharing the mechanical checks across seats.
    queues = tee(chain((first,), candidates), len(book.holdings))
    best = None
    for old, available in zip(sorted(book.holdings), queues, strict=True):
        momentum = menu.close.trends.get(old, (None, None))[1]
        if momentum is None:
            book.audit["opportunity_missing_trend"] += 1
            continue
        if not control and momentum > 0:
            book.audit["opportunity_positive_trend"] += 1
            continue
        watch = menu.close.watch.get(old)
        if watch is None or watch.annual_cash is None or watch.volatility is None:
            book.audit["opportunity_missing_incumbent"] += 1
            continue
        if old in actions:
            book.audit["opportunity_not_viable"] += 1
            continue
        offer = _comparison(book, market, menu, equity, old, available, used)
        if isinstance(offer, str):
            book.audit["opportunity_" + offer] += 1
            continue
        book.audit["opportunity_qualified"] += 1
        # Incumbents are visited in symbol order. Keep the first exact tie.
        if best is None or offer["advantage_3x"] > best["advantage_3x"]:
            best = dict(**offer, momentum_60=momentum)
    return best


def _replacements(book, events):
    """Match actual fills after completion, independently of the entry and sale decisions."""
    sales = {(e["filled"][0], e["symbol"]): e for e in events if e["filled"]}
    fills = {(d, s): (signal, n) for signal, d, s, n, *_ in book.fills}
    if len(fills) != len(book.fills) or len(sales) != book.audit["exit_fills"]:
        raise ValueError("duplicate opportunity fills or sales")
    sold = set()
    counts = Counter()
    vacancy = None
    for signal, day, symbol, quantity, *_ in book.log:
        fill = fills.pop((day, symbol), None)
        if fill is not None and fill != (signal, quantity):
            raise ValueError("opportunity fill differs from the frozen order")
        if quantity < 0:
            if vacancy is not None:
                raise ValueError("sale before the previous vacancy was filled")
            if fill:
                vacancy = sales.pop((day, symbol))
                vacancy["replacement"] = dict(
                    status="unfilled",
                    signal=None,
                    day=None,
                    symbol=None,
                    quantity=None,
                    rejects=0,
                    pending=None,
                )
                sold.add(symbol)
            continue
        if vacancy is None:
            continue
        if signal < vacancy["filled"][0]:
            raise ValueError("unsettled sale proceeds used for a purchase")
        detail = vacancy["replacement"]
        counts["orders"] += 1
        if not fill:
            detail["rejects"] += 1
            counts["rejects"] += 1
            continue
        if symbol == vacancy["symbol"]:
            status = "same"
        elif symbol == vacancy["evidence"]["candidate"]:
            status = "target"
        else:
            status = "other"
        counts[status] += 1
        counts["reentries"] += symbol in sold
        detail.update(status=status, signal=signal, day=day, symbol=symbol, quantity=quantity)
        vacancy = None
    if vacancy is not None:
        counts["unfilled"] = 1
        if book.pending:
            (order,) = book.pending
            if order.quantity <= 0 or order.signal < vacancy["filled"][0]:
                raise ValueError("invalid pending replacement")
            vacancy["replacement"]["pending"] = (order.signal, order.symbol, order.quantity)
            counts["pending"] = 1
            counts["orders"] += 1
    completed = counts["same"] + counts["target"] + counts["other"]
    if (
        fills
        or sales
        or completed + counts["unfilled"] != book.audit["exit_fills"]
        or completed + counts["pending"] + counts["rejects"] != counts["orders"]
    ):
        raise ValueError("unreconciled opportunity replacements")
    for key in ("target", "other", "same", "unfilled", "reentries", "orders", "pending", "rejects"):
        book.audit["opportunity_" + key] = counts[key]


class _Opportunity(signals.Signals):
    def __init__(self, name):
        super().__init__("exit_daily")
        self.name = name
        self.used = set()

    def decide(self, book, market, menu, equity):
        setup = book.setup
        if (
            setup.name != self.name
            or market.day != menu.day
            or market.day != book.days[-1]
            or book.tariffs != peers.orders.HUAXIN
        ):
            raise ValueError("unmatched opportunity account, day or tariffs")
        age = len(book.days) - 1 - setup.offset
        if age >= 0 and len(book.holdings) == self.budget.seats and not self.live:
            book.audit["opportunity_full_closes"] += 1
            offer = _choice(book, market, menu, equity, self.used, control=self.name == CONTROL)
            if offer is not None:
                old, new = offer["old"], offer["candidate"]
                self._start(book, market.day, old, "opportunity", offer, age % setup.interval == 0)
                self.used.add(peers.key(market.day, old, new))
        # Keep the seat occupied until the sale actually clears. Once it does, only
        # the ordinary H queue, real proceeds and the new close determine what to buy.
        return super().decide(book, market, menu, equity)

    def finish(self, book):
        journal = super().finish(book)
        if len(self.used) != len(self.events):
            raise ValueError("repeated annual opportunity pair")
        _replacements(book, self.events)
        return journal


def policy(name):
    if name not in ARMS:
        raise ValueError("unknown opportunity policy")
    return _Opportunity(name)
