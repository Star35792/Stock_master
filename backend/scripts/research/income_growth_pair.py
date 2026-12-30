"""Compare same-year annual filings before releasing a single occupied H seat."""

from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from operator import itemgetter
from types import SimpleNamespace

from app.strategies.income_filings import Change
from scripts.research import (
    bank_stock_policy as banks,
    disclosed_stock_policy as firms,
    income_filing_entry as entry,
    pure_stock_signals as signals,
)


@dataclass(frozen=True, slots=True)
class Pair:
    old: Change
    target: Change
    rank: int
    quantity: int


@lru_cache(maxsize=4096)
def _visible(item, symbol, industry, day):
    labels = banks.BANKS if item.sector == "bank" else firms.ORDINARY
    return industry in labels and entry._usable(item, symbol, day, item.sector)


def _report(market, menu, symbol, pick=None):
    item = menu.filings.get(symbol)
    # True and 1 compare equal in a cache key, but only an integer is a valid filing ID.
    if not isinstance(item, Change) or type(item.batch_id) is not int or type(item.year) is not int:
        return None
    label = market.industry(symbol)
    if pick is not None and (pick.source != "income" or pick.industry != label):
        return None
    return item if _visible(item, symbol, label, market.day) else None


@lru_cache(maxsize=8192)
def _advantage(old: Change, target: Change, profit_only: bool):
    """Both controls require complete comparable columns from the same original report."""
    if old.year != target.year or old.sector != target.sector:
        return None
    profit = Fraction(target.profit) / Fraction(target.prior_profit)
    gap = profit - Fraction(old.profit) / Fraction(old.prior_profit)
    if profit <= 1 or gap <= 0:
        return None
    if profit_only:
        return gap
    if old.sector == "ordinary":
        new = Fraction(target.cash) / Fraction(target.prior_cash)
        prior = Fraction(old.cash) / Fraction(old.prior_cash)
        return gap if new > 1 and new > prior else None
    new = Fraction(target.prior_npl_pct) - Fraction(target.npl_pct)
    prior = Fraction(old.prior_npl_pct) - Fraction(old.npl_pct)
    return gap if new > 0 and new > prior else None


def choose(book, market, menu, equity, opened, used, *, profit_only: bool) -> Pair | None:
    """Rank by profit gap, then test execution in that order using only settled cash."""
    if (
        len(book.holdings) != signals.orders.SEATS
        or len(book.days) < 2
        or book.cash <= 0
        or not menu.filings
        or getattr(getattr(book, "active", None), "live", None)
    ):
        return None
    if market.day != menu.day or market.day != book.days[-1]:
        raise ValueError("unmatched growth comparison close")
    targets = []
    for rank, pick in enumerate(menu.close["income"], 1):
        s = pick.symbol
        if s in book.holdings:
            continue
        item = _report(market, menu, s, pick)
        if item and (s, item.year) not in used and item.profit > item.prior_profit:
            targets.append((rank, pick, item))
    if not targets:
        return None
    incumbents = []
    for s in sorted(book.holdings):
        bought = opened.get(s)
        if bought is None or bought > book.days[-2]:
            continue
        old = _report(market, menu, s)
        if old and (s, old.year) not in used:
            incumbents.append((old, bought))

    offers = []
    for rank, pick, target in targets:
        for old, bought in incumbents:
            if old.day < bought and target.day < bought:
                continue
            gap = _advantage(old, target, profit_only)
            if gap is not None:
                offers.append((gap, rank, old, target, pick))

    if not offers:
        return None
    book.audit["growth_pair_eligible"] += len(offers)
    # Stable sorting preserves H rank then old symbol for identical gaps.
    budget = min(book.cash, equity * signals.orders.SEAT)
    for _, rank, old, target, pick in sorted(offers, key=itemgetter(0), reverse=True):
        if market.reservation(old.symbol)[1] is None:
            book.audit["growth_pair_no_floor"] += 1
            continue
        ceiling = market.reservation(target.symbol)[0]
        if ceiling is None or ceiling * signals.orders.LOT > budget:
            book.audit["growth_pair_unfunded"] += 1
            continue
        # Only release the old seat and its industry allocation. The sale has not settled.
        shadow = SimpleNamespace(
            holdings={s: n for s, n in book.holdings.items() if s != old.symbol},
            prices=book.prices,
            cash=book.cash,
            setup=book.setup,
            tariffs=book.tariffs,
        )
        new = signals._entries(shadow, market, equity, (pick,))
        if new:
            book.audit["growth_pair_chosen"] += 1
            return Pair(old, target, rank, new[target.symbol].shares)
        book.audit["growth_pair_unfunded"] += 1
    return None


def recheck(pair: Pair, market, menu) -> bool:
    """After the actual sale, verify the original comparison before giving priority once."""
    symbol = pair.target.symbol
    pick = next((p for p in menu.close["income"] if p.symbol == symbol), None)
    return (
        market.day == menu.day
        and pick is not None
        and _report(market, menu, symbol, pick) == pair.target
        and _report(market, menu, pair.old.symbol) == pair.old
    )
