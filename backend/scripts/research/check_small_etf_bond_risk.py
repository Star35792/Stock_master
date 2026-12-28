"""Audit the existing bond volatility signal against separate forward loss labels."""

import json
from collections import deque
from decimal import Decimal as D
from statistics import median, pstdev

from scripts.research import challenge_small_etf_mix as mix, small_etf_market as m

HISTORY, POSITION = 252, 189
FIRST, HORIZON = m.LOOKBACK + HISTORY, 20


def returns(data):
    series = data.bars[m.BOND]
    events = [a for a in data.actions if a.symbol == m.BOND]
    cash = {a.ex_date: a.cash_per_share for a in events}
    if (
        [b.trade_date for b in series] != data.days or len(cash) != len(events)
        or not cash.keys() <= set(data.days) or any(b.symbol != m.BOND for b in series)
        or any(not b.close.is_finite() or b.close <= 0 for b in series)
        or any(not x.is_finite() or x < 0 for x in cash.values())
    ):
        raise ValueError("unaligned bond returns or ambiguous ex-date")
    return [
        (bar.close + cash.get(bar.trade_date, D())) / prior.close - 1
        for prior, bar in zip(series[:-1], series[1:], strict=True)
    ]


def signals(values):
    """Keys are zero-based close indices. Return j-1 first becomes known at close j."""
    subset = deque(maxlen=m.LOOKBACK)
    prior = deque(maxlen=HISTORY)
    result = {}
    for i, value in enumerate(values, 1):
        if not value.is_finite() or value <= -1:
            raise ValueError("invalid return")
        subset.append(value)
        if len(subset) < m.LOOKBACK:
            continue
        current = pstdev(subset)
        if len(prior) == HISTORY:
            threshold = sorted(prior)[POSITION-1]
            result[i] = (current, threshold, current > threshold)
        prior.append(current)
    return result


def loss(future):
    if len(future) != HORIZON:
        raise ValueError("need a full future window")
    value = peak = D(1)
    worst = D()
    for r in future:
        if not r.is_finite() or r <= -1:
            raise ValueError("invalid future return")
        value *= 1+r
        peak = max(peak, value)
        worst = max(worst, 1-value/peak)
    return worst


def contrast(items):
    normal = [x for high, x in items if not high]
    elevated = [x for high, x in items if high]
    lo = median(normal) if normal else None
    hi = median(elevated) if elevated else None
    return dict(
        high=len(elevated), rest=len(normal), high_loss=hi, rest_loss=lo,
        difference=None if hi is None or lo is None else hi-lo,
        largest_high=max(elevated, default=None), largest_rest=max(normal, default=None),
    )


def segment(days, scores, labels, start, stop):
    """Both signal and last label close must fall in the same half-open interval."""
    if not FIRST <= start < stop-HORIZON <= len(days)-HORIZON:
        raise ValueError("invalid evaluation segment")
    indices = range(start, stop-HORIZON)
    paired = [(scores[i][2], labels[i]) for i in indices]
    phases = [contrast(paired[k::HORIZON]) for k in range(HORIZON)]
    gaps = [a["difference"] for a in phases if a["difference"] is not None]
    daily = contrast(paired)
    if sum(v["high"]+v["rest"] for v in phases) != len(indices):
        raise ValueError("lost bond observation")
    return dict(
        first=days[start], last=days[indices[-1]], final_label=days[stop-1],
        signals=len(indices), daily=daily, offsets=phases, comparable=len(gaps),
        median=median(gaps) if gaps else None, larger=sum(g > 0 for g in gaps),
        smaller=sum(g < 0 for g in gaps), same=sum(g == 0 for g in gaps),
    )


def run():
    data, _, evidence = mix.registered()
    values = returns(data)
    days = data.days
    split = days.index(m.MATCHED)
    scores = signals(values)
    # Freeze the features first and recheck the split without any later returns.
    if (
        (FIRST, split, len(days)) != (312, 1052, 3237)
        or list(scores) != list(range(FIRST, len(days)))
        or signals(values[:split-1]) != {i: v for i, v in scores.items() if i < split}
    ):
        raise ValueError("changed score history")
    features = m.replay.digest([(days[i], *v) for i, v in scores.items()])
    labels = {i: loss(values[i:i+HORIZON]) for i in scores if i+HORIZON < len(days)}
    samples = {
        name: segment(days, scores, labels, start, stop)
        for name, start, stop in (
            ("before", FIRST, split), ("after", split, len(days)), ("all", FIRST, len(days)),
        )
    }
    if (
        samples["before"]["signals"] + samples["after"]["signals"] + HORIZON
        != samples["all"]["signals"]
    ):
        raise ValueError("wrong number of cross-boundary observations")
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, symbol=m.BOND, sessions=len(days),
        signals_sha256=features, labels_sha256=m.replay.digest(list(labels.items())),
        lookback=m.LOOKBACK, history=HISTORY, order_statistic=POSITION, horizon=HORIZON,
        market_sha256=evidence["market_sha256"][m.BOND],
        sources={k: evidence[k] for k in mix.PROOF},
        samples=samples,
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
