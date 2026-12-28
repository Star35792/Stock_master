"""Daily net return, downside, underwater periods and ex-post benchmark diagnostics."""

import json
from decimal import Decimal as D
from itertools import groupby, pairwise
from operator import itemgetter
from pathlib import Path

from scripts.research import (
    attribute_main_board_returns as attribution,
    measure_main_board_sharpe as sharpe,
    replay_dynamic_stock_pool as replay,
    replay_small_stock_continuous as carry,
)

SOURCE = "20261228-1112-main-board-sharpe.json"
SHA256 = "a021f990e04a53122bb76d794d2eb1f716c7826a2e43421d7dac248851582371"
VERSION = "main-board-risk-diagnostics-v1"
YEAR = D(252)


def avg(values):
    return sum(values, D())/len(values)


def ratio(x, y):
    return x/y if y else None


def frequencies(series):
    up = [v for v in series if v > 0]
    down = [-v for v in series if v < 0]
    return dict(
        positive=len(up), negative=len(down), flat=len(series)-len(up)-len(down),
        gain_loss=avg(up)/avg(down) if up and down else None,
        win=D(len(up))/len(series), active_win=ratio(D(len(up)), len(up)+len(down)),
        high=max(series), low=min(series),
    )


def underwater(levels):
    """Count closes strictly below the running peak. An open spell ends at the sample edge."""
    peak, peak_i = levels[0], 0
    total = longest = span = 0
    worst = squares = D()
    top = trough = None
    for i, x in enumerate(levels):
        if x >= peak:
            peak, peak_i, span = x, i, 0
            continue
        depth = 1 - x/peak
        total += 1
        span += 1
        longest = max(longest, span)
        squares += depth*depth
        if depth > worst:
            worst, top, trough = depth, peak_i, i
    recovered = None if top is None else next(
        (i for i in range(trough+1, len(levels)) if levels[i] >= levels[top]), None,
    )
    return dict(
        maximum=worst, share=D(total)/len(levels), longest=longest, ongoing=span,
        peak=top, trough=trough, recovered=recovered, ulcer=(squares/len(levels)).sqrt(),
    )


def relative(daily, index):
    """Contemporaneous descriptive regression against the gross index with zero cash rate."""
    if len(daily) != len(index) or len(daily) < 2:
        raise ValueError("unmatched market clock")
    net, market = avg(daily), avg(index)
    x = [v-market for v in index]
    y = [v-net for v in daily]
    equity = sum(v*v for v in y)
    bench = sum(u*u for u in x)
    cross = sum(u*v for u, v in zip(x, y, strict=True))
    beta = ratio(cross, bench)
    tracking = (sum((u-v)**2 for u, v in zip(x, y, strict=True))*YEAR/len(daily)).sqrt()
    return dict(
        beta=beta, alpha=YEAR*(net-beta*market) if beta is not None else None,
        correlation=ratio(cross, (bench*equity).sqrt()), tracking=tracking,
        information=ratio((net-market)*YEAR, tracking),
    )


def downside(daily):
    """For Sortino only, include the initial zero. Tails use observed intervals only."""
    n = len(daily)
    if n < 20:
        raise ValueError("short downside sample")
    vol = (sum(min(r, D())**2 for r in daily)*YEAR/(n+1)).sqrt()
    size, remainder = divmod(n, 20)
    ordered = sorted(daily)
    loss = -(sum(ordered[:size], D())*20+ordered[size]*remainder)/n
    return dict(
        sortino=ratio(sum(daily, D())*YEAR/(n+1), vol), downside_vol=vol,
        var95=-ordered[(n-1)//20], es95=loss,
    )


def annual_sections(levels, days):
    rows = []
    for year, group in groupby(enumerate(days), key=lambda item: item[1].year):
        ids = [i for i, _ in group]
        start, end = ids[0], ids[-1]
        opening = levels[start-1] if start else sharpe.CASH
        rows.append(dict(
            year=year, start=days[start], end=days[end], sessions=len(ids),
            **attribution.describe(levels[start:end+1], opening),
        ))
    return rows


def profile(days, levels, index, row):
    if (
        len(days) != len(levels) or len(days) < 22 or days != sorted(set(days))
        or levels[0] != sharpe.CASH or replay.digest(levels) != row["equity_sha256"]
        or any(not x.is_finite() or x <= 0 for x in levels)
    ):
        raise ValueError("unverified daily equity or calendar")
    daily = [b/a-1 for a, b in pairwise(levels)]
    months = [levels[j]/levels[i]-1 for i, j in pairwise(carry.month_ends(days)[:-1])]
    risk = underwater(levels)
    total = levels[-1]/levels[0]-1
    if D(row["drawdown"]) != -risk["maximum"] or D(row["total"]) != total:
        raise ValueError("different net result or drawdown")
    cagr = (1+total)**(D("365.25")/(days[-1]-days[0]).days)-1
    return dict(
        cagr=cagr, calmar=ratio(cagr, risk["maximum"]), path=risk,
        day=frequencies(daily), month=frequencies(months) if months else None,
        worst20=min(levels[j]/levels[j-20]-1 for j in range(20, len(levels))),
        **downside(daily), **relative(daily, index),
    )


def items(days, states, anchor, totals):
    levels = [totals[d] for d in days]
    index = [b/a-1 for a, b in pairwise(levels)]
    if len(states) != len(anchor["accounts"]) or anchor["calendar_sha256"] != replay.digest(days):
        raise ValueError("incomplete panel")
    results = []
    history = set()
    example = None
    for source in anchor["accounts"]:
        key = itemgetter("interval", "offset", "name", "mode")(source)
        if key in history or key not in states:
            raise ValueError("duplicate account")
        history.add(key)
        book = states[key].book
        stats = {}
        if "blocked" not in source:
            net, _ = attribution.levels(book.daily, days)
            stats = profile(days, net, index, source)
            if key[0] == 60 and key[2] == "trend":
                stats["years"] = annual_sections(net, days)
                if key[-1] == "base" and len(days) == 240:
                    holdings = [
                        (s, q, book.prices[s]) for s, q in sorted(book.positions.items()) if q
                    ]
                    if sum(q*p for s, q, p in holdings) + book.cash != net[-1]:
                        raise ValueError("inconsistent closing account")
                    stats["end_count"] = len(holdings)
                    if key[1] == 0:
                        example = dict(
                            cash=book.cash, holdings=holdings, final=net[-1],
                            signal_budgets=[(d, w) for d, w, _, _ in book.budgets],
                        )
        results.append(dict(key=key, row_sha256=source["row_sha256"], stats=stats))
    if (len(days) == 240) != (example is not None):
        raise ValueError("missing deterministic example")
    return dict(
        benchmark=levels[-1]/levels[0]-1, calendar_sha256=replay.digest(days),
        years=annual_sections([sharpe.CASH*p/levels[0] for p in levels], days),
        example=example, accounts=results,
    )


def run():
    root = Path("data/backtests")
    read = sharpe.paired.risk.read_archive
    reference = read((root/SOURCE).read_bytes(), SHA256)
    income = read((root/sharpe.windows.ARCHIVE).read_bytes(), sharpe.windows.SHA256)
    if (
        reference["version"] != sharpe.VERSION
        or reference["income_sha256"] != sharpe.windows.SHA256
    ):
        raise ValueError("unverified Sharpe archive")
    study = sharpe.Audit(income)
    anchor, past, days, replayed = attribution.replay_windows(sharpe.accounts, study.advance)
    for label, (calendar, states) in replayed.items():
        record = study.reconcile(label, calendar, states, past, anchor)
        if json.loads(json.dumps(record, default=str)) != reference["periods"][label]:
            raise ValueError("changed settlement or Sharpe report")
    # The index does not enter pricing, portfolio construction or settlement.
    totals = attribution.benchmark(days)
    return dict(
        research_only=True, pit_verified=False, tradability_verified=False,
        survivorship_bias_resolved=False, ex_post=True, version=VERSION, sharpe_sha256=SHA256,
        benchmark_sha256=attribution.reference.index.LEVEL_HASH,
        benchmark_history_sha256=attribution.reference.index.HISTORY_HASH,
        periods={
            label: items(calendar, states, reference["periods"][label], totals)
            for label, (calendar, states) in replayed.items()
        },
    )


if __name__ == "__main__":
    print(json.dumps(run(), default=str, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
