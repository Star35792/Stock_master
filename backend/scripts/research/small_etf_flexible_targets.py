"""Frozen budget/trend alternatives. No execution data enters the objectives."""

from collections import deque
from dataclasses import dataclass, replace
from decimal import Decimal as D
from fractions import Fraction as F

from scripts.research import small_etf_account as book, small_etf_market as m

ORIGINAL, SCREENED, FULL, FLEX, MATCH = RULES = ("A", "B", "C", "D", "E")
PRECISION = 10**24


@dataclass(frozen=True)
class Allocation:
    weights: tuple[D, ...]
    exact: tuple[F, ...]


def distribute(raw):
    """Round only at the interface. Assign spare units to the largest active leg."""
    if (
        len(raw) != len(m.SYMBOLS) or not all(isinstance(x, F) for x in raw)
        or min(raw) < 0 or sum(raw) > 1
    ):
        raise ValueError("invalid fund objective")
    scaled = sum(raw)*PRECISION
    if scaled.denominator != 1:
        raise ValueError("unrepresentable portfolio total")
    units = [int(x*PRECISION) for x in raw]
    largest = raw.index(max(raw))
    units[largest] += int(scaled)-sum(units)
    weights = tuple(D(x)/PRECISION for x in units)
    if sum(map(F, weights)) != sum(raw):
        raise ValueError("failed to conserve objective")
    return Allocation(weights, raw)


def alternatives(prior, flags):
    if (
        len(prior) != len(m.SYMBOLS) or len(flags) != len(prior)
        or not all(type(flag) is bool for flag in flags)
        or not all(isinstance(w, D) and w.is_finite() and w > 0 for w in prior)
        or abs(sum(prior)-m.BUDGET) > D("1e-24")
    ):
        raise ValueError("unexpected inverse-volatility mix")
    reference = tuple(map(F, prior))
    raw = tuple(w/sum(reference) for w in reference)
    full = distribute(raw)

    def mask(item):
        def select(seq, zero):
            return tuple(w if flag else zero for w, flag in zip(seq, flags, strict=True))
        return Allocation(select(item.weights, D()), select(item.exact, F()))

    old = Allocation(tuple(prior), reference)
    chosen = mask(full)
    total = sum(chosen.weights)
    matched = chosen if not total or total == 1 else distribute(tuple(F(total)*q for q in raw))
    if sum(matched.weights) != total or sum(full.weights) != D(1):
        raise ValueError("different cash targets")
    return dict(A=old, B=mask(old), C=full, D=chosen, E=matched)


def generate(data, weights):
    if (
        not data.days or data.days != sorted(set(data.days))
        or list(weights) != data.days[m.LOOKBACK:]
        or any(
            len(data.bars[s]) != len(data.days) or any(
                bar.trade_date != d or bar.symbol != s or not bar.close.is_finite()
                or bar.close <= 0
                for bar, d in zip(data.bars[s], data.days, strict=True)
            ) for s in m.SYMBOLS
        )
    ):
        raise ValueError("unmatched prior weights or market days")
    cash = {(x.symbol, x.ex_date): F(x.cash_per_share) for x in data.actions}
    if (
        len(cash) != len(data.actions) or any(x < 0 for x in cash.values())
        or any(s not in m.SYMBOLS or d not in data.days for s, d in cash)
    ):
        raise ValueError("ambiguous distributions")
    factors = {s: deque() for s in m.SYMBOLS}
    growth = dict.fromkeys(m.SYMBOLS, F(1))
    plans = {}
    for i, day in enumerate(data.days[1:], 1):
        for s in m.SYMBOLS:
            a, b = data.bars[s][i-1:i+1]
            multiplier = (F(b.close)+cash.get((s, day), F()))/F(a.close)
            factors[s].append(multiplier)
            growth[s] *= multiplier
            if len(factors[s]) > m.LOOKBACK:
                growth[s] /= factors[s].popleft()
        if i >= m.LOOKBACK:
            flags = tuple(growth[s] > 1 for s in m.SYMBOLS)
            plans[day] = alternatives(weights[day], flags)
    return plans


def schedule(t, plans, rule, offset):
    if rule not in RULES or type(offset) is not int or not 0 <= offset < m.INTERVAL:
        raise ValueError("unknown allocation or phase")
    return replace(t, calendar=t.days, signals=[
        book.TargetWeightSignal(d, s, w)
        for d in t.days[offset::m.INTERVAL]
        for s, w in zip(m.SYMBOLS, plans[d][rule].weights, strict=True)
    ])
