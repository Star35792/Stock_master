"""Close-only industry coverage experiments on the original daily income queue."""

from types import SimpleNamespace

from scripts.research import mixed_cash_orders as orders
from scripts.research.mixed_account_market import UNKNOWN
from scripts.research.pure_stock_signals import Signals

UNIQUE = "income_unique_industry"
PRIORITY = "income_industry_first"


def _industry(market, symbol):
    label = market.industry(symbol)
    if not isinstance(label, str) or not label.strip() or label.strip().lower() == UNKNOWN:
        raise ValueError(f"unknown industry for {symbol} on {market.day}")
    if label != label.strip():
        raise ValueError(f"noncanonical industry for {symbol} on {market.day}")
    return label


class _Industry(Signals):
    def __init__(self, name):
        super().__init__("exit_daily")
        self.allow_repeats = name == PRIORITY

    def decide(self, book, market, menu, equity):
        vacancies = self.budget.seats - len(book.holdings)
        if len(book.days) <= book.setup.offset or vacancies <= 0:
            return super().decide(book, market, menu, equity)

        # Rebuild from actual positions every close, including reclassifications and rejections.
        occupied = {_industry(market, s) for s in book.holdings}
        seen, first, repeats = set(), [], []
        cash = book.cash
        for pick in menu.close["income"]:
            s = pick.symbol
            if s in seen or pick.industry != _industry(market, s):
                raise ValueError(f"duplicate symbol or changed industry for {s} on {market.day}")
            seen.add(s)
            if s in book.holdings or len(first) == vacancies or cash <= 0:
                continue
            if pick.industry in occupied:
                if self.allow_repeats:
                    repeats.append(pick)
                continue
            up, _ = market.reservation(s)
            if up is None:
                continue
            # A fresh industry has its full 40% room. Size the whole first purchase
            # to know which later candidates can still reserve one lot including fees.
            shares, debit = orders.buy(
                book.setup.stress,
                s,
                market.day,
                up,
                min(cash, equity * self.budget.weight),
                tariffs=book.tariffs,
            )
            if shares:
                first.append((pick, shares))
                occupied.add(pick.industry)
                cash -= debit

        # Let H size the final queue under its original cash, seat and industry limits.
        queue = tuple(p for p, _ in first) + tuple(repeats)
        view = SimpleNamespace(day=menu.day, close={"income": queue})
        plan = super().decide(book, market, view, equity)
        new = [(s, t.shares) for s, t in (plan or {}).items() if s not in book.holdings]
        if new[: len(first)] != [(p.symbol, n) for p, n in first]:
            raise ValueError("industry priority changed the first-pass reservations")
        book.audit["industry_closes"] += 1
        book.audit["industry_first_targets"] += len(first)
        book.audit["industry_repeat_targets"] += len(new) - len(first)
        book.audit["industry_empty_seats"] += vacancies - len(new)
        return plan


def policy(name: str) -> Signals:
    if name not in (UNIQUE, PRIORITY):
        raise ValueError("unknown industry policy")
    return _Industry(name)
