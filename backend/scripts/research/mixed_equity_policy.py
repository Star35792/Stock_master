"""Two predeclared main-board rankings at one close. No holdings or future observations."""

from collections import Counter
from decimal import Decimal
from fractions import Fraction
from heapq import nsmallest

from scripts.research import main_board_price_queues as original
from scripts.research.main_board_price_panel import Stock
from scripts.research.mixed_candidate_queue import Pick

VERSION = "mixed_equity_round_and_steady_v1"
ARMS = ("inc_round", "steady")


def _trend(row: Stock) -> Fraction:
    """Lower of prior 60-day return and current 60-day return net of one positive jump."""
    now, prior, jump = row.momentum_60, row.lagged_60, row.max_gain
    if min(now, prior, jump, row.momentum_20) <= -1:
        raise ValueError("non-positive gross return on the eligible panel")
    if jump <= 0:
        return Fraction(min(prior, now))
    # (1 + now) / (1 + jump) - 1, exactly, including when Decimal precision is low.
    a, b = now.as_integer_ratio()
    c, d = jump.as_integer_ratio()
    p, q = prior.as_integer_ratio()
    top, bottom = a*d-b*c, b*(c+d)
    return Fraction(p, q) if p*bottom <= top*q else Fraction(top, bottom)


def _rounds(ordered: tuple[Pick, ...]) -> tuple[Pick, ...]:
    """All unknown labels share a single group. Equal rounds retain the original order."""
    counts = Counter()
    numbered = []
    for pick in ordered:
        number = counts[pick.industry]
        counts[pick.industry] += 1
        numbered.append((number, pick))
    numbered.sort(key=lambda item: item[0])
    return tuple(Pick(p.symbol, p.industry, p.z, "inc_round") for _, p in numbered)


def day(
    stocks: tuple[Stock, ...], income: tuple[Pick, ...] | None = None,
) -> dict[str, tuple[Pick, ...]]:
    """Supply one verified close and optionally its original income queue as a control.

    Rank the entire shared eligible cross section before the positive current 60-day
    momentum gate. The retained z is metadata. No replacement is allowed after the gate.
    """
    pool, _ = original._pool(stocks)
    maximum = 2*(len(pool)-1)
    low = original.twice_ranks({s: r.volatility for s, r in pool.items()})
    high = original.twice_ranks({s: r.liquidity for s, r in pool.items()})
    common = {s: low[s]+maximum-high[s] for s in pool}

    def select(name, third):
        head = nsmallest(
            original.LIMIT, pool, key=lambda s: (common[s]+third.get(s, maximum), s),
        )
        return tuple(
            Pick(s, pool[s].industry, pool[s].z, name) for s in head if pool[s].momentum_60 > 0
        )

    payouts = original.twice_ranks({
        s: -r.yield_score for s, r in pool.items() if r.yield_score is not None
    })
    control = select("income", payouts)
    if income is not None and (
        not isinstance(income, tuple)
        or any(
            not isinstance(p, Pick) or not isinstance(p.z, Decimal) or not p.z.is_finite()
            for p in income
        )
        or income != control
    ):
        raise ValueError("different income membership, order or stock information")

    strength = original.twice_ranks({s: -_trend(r) for s, r in pool.items()})
    return {"inc_round": _rounds(control), "steady": select("steady", strength)}
