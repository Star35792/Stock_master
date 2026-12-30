"""H entries, then at most one settled-dividend-funded lot per receipt close."""

from collections import Counter
from decimal import Decimal as D
from itertools import pairwise

from app.strategies.income_payout import WINDOW, Position, review
from scripts.research import mixed_cash_orders as orders
from scripts.research.income_holdings import Refill
from scripts.research.pure_stock_signals import Signals

NAME = "income_payout"
CONTROL = "income_payout_yield"
ARMS = (NAME, CONTROL)
SKIPS = (
    "payout_missing",
    "payout_zero_loss",
    "payout_unfunded",
    "payout_zero_after",
    "payout_no_improvement",
)


def _positions(book, market, menu):
    window = menu.impact_window
    days = [row.day for row in window]
    overlap = min(len(days), len(book.days))
    if (
        not 0 < len(days) <= WINDOW + 1
        or window[-1] is not menu.impact
        or any(a >= b for a, b in pairwise(days))
        or days[-overlap:] != book.days[-overlap:]
        or menu.impact.start != (days[0] if len(days) == WINDOW + 1 else None)
    ):
        raise ValueError("invalid payout observation calendar")
    if len(days) <= WINDOW:
        return None
    result = {}
    events = market.inputs.events.get(market.day, {})
    for symbol, shares in book.holdings.items():
        watch = menu.close.watch.get(symbol)
        if watch is None:
            return None
        quotes = [o.quote if (o := day.rows.get(symbol)) is not None else None for day in window]
        point = quotes[-1]
        if point is not None:
            action = events.get(symbol)
            if (
                point.close_fen != book.prices[symbol] * 100
                or (symbol, market.day) in market.inputs.marks
                or (symbol, market.day) in market.inputs.suspended_days
                or (action and (action.kind != "cash_dividend" or action.extra_shares))
                or point.cash_per_share != (action.cash_per_share if action else 0)
            ):
                raise ValueError("payout observation differs from stock settlement")
        position = Position.observe(shares, watch.annual_cash, quotes)
        if position is None:
            return None
        result[symbol] = position
    return result


def _funded(book, market, equity, balance):
    allocated = Counter()
    for symbol, n in book.holdings.items():
        allocated[market.industry(symbol)] += n * book.prices[symbol]
    candidates = {}
    for symbol, n in book.holdings.items():
        limit, _ = market.reservation(symbol)
        if limit is None:
            continue
        value = n * book.prices[symbol]
        room = min(
            balance,
            book.cash,
            equity * orders.SEAT - value,
            equity * orders.SYMBOL - value,
            equity * orders.INDUSTRY - allocated[market.industry(symbol)],
        )
        quantity, reserve = orders.buy(
            book.setup.stress,
            symbol,
            market.day,
            limit,
            room,
            cap=orders.LOT,
            tariffs=book.tariffs,
        )
        if quantity:
            candidates[symbol] = dict(limit=limit, room=room, reserve=reserve, quantity=quantity)
    return candidates


class _Payout(Refill):
    def __init__(self, name):
        super().__init__()
        self.name = name
        self.start = None
        self._origin = self._paid = self._spent = self._cash = D()

    def opened(self, book, market, buys, sells, first):
        pending = self._pending[0] if self._pending else None
        super().opened(book, market, buys, sells, first)
        if pending is not None and pending["status"] == "filled":
            self._spent += pending["debit"]

    def decide(self, book, market, menu, equity):
        if self._pending or book.setup.name != self.name:
            raise ValueError("pending payout or inconsistent account")
        # Inherit only the order checks from Refill. Never run its cash allocation.
        base = Signals.decide(self, book, market, menu, equity)
        paid = book.stocks._paid - book.stocks._tax
        if self.start is None:
            self._origin = self._paid = paid
            if len(book.holdings) == orders.SEATS:
                self.start, self._cash = market.day, book.cash
            return base

        increase = paid - self._paid
        self._paid = paid
        balance = paid - self._origin - self._spent
        if (
            base is not None
            or len(book.holdings) != orders.SEATS
            or increase < 0
            or balance < 0
            or self._cash + balance != book.cash
        ):
            raise ValueError("unreconciled cash or inventory after initial purchases")
        if not increase:
            return None
        audit = book.audit
        audit["payout_opportunities"] += 1
        positions = _positions(book, market, menu)
        if positions is None:
            audit["payout_missing"] += 1
            return None
        candidates = _funded(book, market, equity, balance)
        result = review(positions, candidates, orders.LOT, control=self.name == CONTROL)
        if not result.loss:
            audit["payout_zero_loss"] += 1
            return None
        if not candidates:
            audit["payout_unfunded"] += 1
            return None
        audit["payout_funded"] += len(candidates)
        audit["payout_zero_candidates"] += result.zero_candidates
        audit["payout_risk_rejects"] += result.rejected
        best = result.best
        if best is None:
            audit["payout_no_improvement" if result.rejected else "payout_zero_after"] += 1
            return None
        symbol = best.symbol
        self._pending.append(
            dict(
                signal=market.day,
                symbol=symbol,
                held=book.holdings[symbol],
                close=book.prices[symbol],
                equity=equity,
                status="pending",
                evidence=dict(
                    first=menu.impact.start,
                    increase=increase,
                    balance=balance,
                    per_share=positions[symbol].annual,
                    annual=result.annual,
                    annual_after=best.annual,
                    loss_1e20=result.loss,
                    loss_after_1e20=best.loss,
                ),
                **candidates[symbol],
            )
        )
        audit["refill_signals"] += 1
        return {
            s: orders.Target(n + (orders.LOT if s == symbol else 0), orders.SEAT)
            for s, n in book.holdings.items()
        }

    def finish(self, book):
        journal = super().finish(book)
        audit = book.audit
        reserved = sum((item["reserve"] for item in self._pending), D())
        received = self._paid - self._origin
        balance = received - self._spent
        if (
            audit["payout_opportunities"] != sum(audit[k] for k in SKIPS) + len(self.refills)
            or self._paid != book.stocks._paid - book.stocks._tax
            or self._spent != journal["refill_debit"]
            or reserved > balance
            or (self.start is not None and self._cash + balance != book.cash)
        ):
            raise ValueError("unreconciled payout audit")
        return dict(
            journal,
            payout_start=self.start,
            payout_origin=self._origin,
            payout_received=received,
            payout_balance=balance,
            payout_reserved=reserved,
        )


def policy(name):
    if name not in ARMS:
        raise ValueError("unknown payout policy")
    return _Payout(name)
