"""Realized exposure, overlap and return concentration for paired account clocks."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from math import prod
from statistics import mean

from scripts.research import replay_dynamic_stock_pool as replay
from scripts.research.stock_training_labels import HOLD

ONE = Decimal(1)
ZERO = Decimal(0)
TOLERANCE = Decimal("1e-20")


def _residual(value):
    """Never count arithmetic noise in a product as an improvement."""
    return ZERO if abs(value) <= TOLERANCE else value


@dataclass(frozen=True)
class Ledger:
    dates: tuple
    equity: tuple
    allocation: tuple
    weights: tuple
    traded: frozenset


def ledger(result):
    """Reduce a completed engine run to the state required for paired diagnostics."""
    sections = defaultdict(dict)
    for p in result.positions:
        day = sections[p.trade_date]
        if p.symbol in day or p.market_value <= 0:
            raise ValueError("invalid or duplicate closing position")
        day[p.symbol] = p.market_value
    dates, equity, invested, weights = [], [], [], []
    for q in result.equity_curve:
        current = sections.pop(q.trade_date, {})
        if (
            sum(current.values()) != q.market_value or q.cash + q.market_value != q.total_equity
            or q.total_equity <= 0
        ):
            raise ValueError("unreconciled account")
        dates.append(q.trade_date)
        equity.append(q.total_equity)
        invested.append(q.market_value/q.total_equity)
        weights.append({s: mv/q.total_equity for s, mv in current.items()})
    traded = frozenset(t.trade_date for t in result.trades)
    if (
        not dates or dates != sorted(set(dates)) or sections or not traded.issubset(dates)
        or equity[0] != result.initial_cash or invested[0] or dates[0] in traded
    ):
        raise ValueError("unexpected account history")
    return Ledger(tuple(dates), tuple(equity), tuple(invested), tuple(weights), traded)


def concentration(keys, ratios, restrict=None):
    """Remove the strongest positive paired factors from both histories together."""
    if len(keys) != len(ratios) or any(q <= 0 for q in ratios):
        raise ValueError("invalid relative wealth factors")
    candidates = [
        (k, value) for k, value in zip(keys, ratios, strict=True)
        if value-1 > TOLERANCE and (restrict is None or k in restrict)
    ]
    leaders = sorted(candidates, key=lambda t: t[1], reverse=True)[:3]
    multiple = prod(ratios, start=ONE)
    return dict(
        contributors=leaders,
        excluding_one=_residual(multiple/(leaders[0][1] if leaders else ONE)-1),
        excluding_three=_residual(multiple/prod((v for _, v in leaders), start=ONE)-1),
    )


def adjusted(before, after, levels):
    """Net out a unit market loading on the *previous close* exposure difference."""
    if len(before.equity) != len(levels) or any(x <= 0 for x in levels):
        raise ValueError("invalid diagnostic benchmark")
    ratios = []
    for i in range(1, len(levels)):
        gap = after.allocation[i-1] - before.allocation[i-1]
        market = levels[i]/levels[i-1]-1
        raw = after.equity[i]/after.equity[i-1]
        ratio = (raw-gap*market)/(before.equity[i]/before.equity[i-1])
        if ratio <= 0:
            raise ValueError("invalid exposure adjustment")
        ratios.append(ratio)
    return ratios


def paired(before, after, markets, start):
    if (
        before.dates != after.dates or len(before.dates) <= start+HOLD or not 0 <= start < HOLD
        or any(m.days != before.dates for m in markets.values())
    ):
        raise ValueError("unaligned pair")
    n, dates = len(before.dates), before.dates
    if any(a != before.equity[0] or b != after.equity[0] for a, b in zip(
        before.equity[:start+1], after.equity[:start+1], strict=True,
    )):
        raise ValueError("unexpected early cash change")
    def relative(i, j):
        return (after.equity[j]*before.equity[i])/(before.equity[j]*after.equity[i])

    ratios = [relative(i-1, i) for i in range(1, n)]
    cycles = list(range(start, n-1, HOLD))
    groups = [relative(i, min(i+HOLD, n-1)) for i in cycles]
    multiple = relative(0, n-1)
    if max(abs(prod(series)-multiple) for series in (ratios, groups)) > TOLERANCE:
        raise ValueError("unreconciled relative wealth")
    shared, overlap = [], []
    for x, y in zip(before.weights[:-1], after.weights[:-1], strict=True):
        shared.append(len(x.keys() & y.keys()))
        overlap.append(sum((min(x[s], y[s]) for s in sorted(x.keys() & y.keys())), ZERO))
    residuals = {}
    for key, series in markets.items():
        adj = adjusted(before, after, series.levels)
        net = _residual(prod(adj)-1)
        trimmed = concentration(dates[1:], adj)
        residuals[key] = dict(relative=net, excluding_three=trimmed["excluding_three"])
    full, tail = divmod(n-1-start, HOLD)
    return dict(
        relative=multiple-1, daily_sha256=replay.digest(list(zip(dates[1:], ratios, strict=True))),
        exposure_difference=mean(after.allocation)-mean(before.allocation),
        prior_shared_names=Decimal(sum(shared))/len(shared),
        prior_weight_overlap=mean(overlap),
        common_complete=full, complete_relative=relative(start, start+full*HOLD)-1,
        tail_intervals=tail,
        days=concentration(dates[1:], ratios),
        trading_days=concentration(dates[1:], ratios, before.traded | after.traded),
        cycles=concentration([dates[i] for i in cycles], groups), residuals=residuals,
    )
