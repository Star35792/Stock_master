"""Separate timing diagnostics on the unchanged liquid stock pool, without stock selection."""

from decimal import Decimal as D
from statistics import median

from scripts.research import short_term_statistics as stats

WARMUP = 20
HOLD = 5


def events(counts):
    """Input has only today's counts, ordered by trading session. A fall must precede a bounce."""
    selloffs, raw, kept, thrusts = [], [], [], []
    last_up = last_low = -1
    ema = D()
    for i, (up, down, pool) in enumerate(counts):
        if min(up, down) < 0 or not 0 < up+down <= pool:
            raise ValueError("unusable advances or declines")
        ratio = D(up)/(up+down)
        ema = ema+ratio if i < 10 else (9*ema+2*ratio)/11
        if i == 9:
            ema /= 10
        if i >= 9:
            if ema < D("0.40"):
                last_low = i
            elif ema > D("0.615") and last_low >= 0:
                if i >= WARMUP and i-last_low <= 10:
                    thrusts.append(i)
                last_low = -1

        if 2*up > pool:
            if (i >= WARMUP and len(selloffs) >= 2 and selloffs[-2] >= i-5
                    and selloffs[-1] > last_up):
                raw.append(i)
                if not kept or i-kept[-1] >= HOLD:
                    kept.append(i)
            last_up = i
        if 10*down >= 7*pool:
            selloffs.append(i)
    return raw, kept, thrusts


def metrics(calendar, daily, indices):
    changes = [daily[i].labels["P", HOLD].average for i in indices]
    if None in changes:
        raise ValueError("incomplete pool day, cannot silently drop a timing observation")
    ordered = sorted(zip(changes, indices, strict=True))
    others = [i for _, i in ordered[:-1]]

    def fee(rows, stress):
        return stats.avg([stats.cost(calendar[i+1], calendar[i+1+HOLD], stress) for i in rows])

    return dict(
        n=len(indices), mean=stats.avg(changes), positive=sum(r > 0 for r in changes),
        median=stats.rounded(median(changes)) if changes else None,
        base=fee(indices, False), stress=fee(indices, True),
        worst=(daily[ordered[0][1]].day, stats.rounded(ordered[0][0])) if ordered else None,
        best=(daily[ordered[-1][1]].day, stats.rounded(ordered[-1][0])) if ordered else None,
        without_best=stats.avg([v for v, _ in ordered[:-1]]),
        base_without_best=fee(others, False), stress_without_best=fee(others, True),
    )


def study(calendar, daily):
    if [d.day for d in daily] != calendar[:-(max(stats.HORIZONS)+1)]:
        raise ValueError("timing calendar changed")
    raw, kept, thrusts = events((d.advances, d.declines, d.sizes["P"]) for d in daily)
    selected = set(kept)
    eligible = range(WARMUP, len(daily))
    other = [i for i in eligible if i not in selected]
    rows = [daily[i] for i in kept]
    years = {}
    for y in sorted({daily[i].day.year for i in eligible}):
        event = [i for i in kept if daily[i].day.year == y]
        rest = [i for i in other if daily[i].day.year == y]
        reference = [daily[i].labels["P", HOLD].average for i in rest]
        if None in reference:
            raise ValueError("incomplete non-event labels")
        years[y] = dict(event=metrics(calendar, daily, event), other_n=len(rest),
                        other_bps=stats.avg(reference))

    return dict(
        warmup=WARMUP, eligible=len(eligible), raw=len(raw), suppressed=len(raw)-len(kept),
        events=metrics(calendar, daily, kept), years=years,
        event_signals=sum(d.sizes["P"] for d in rows),
        labels={h: stats.describe(rows, "P", h) for h in (0, *stats.HORIZONS)},
        other=stats.describe([daily[i] for i in other], "P", HOLD),
        dates=[(d.day, stats.rounded(d.labels["P", HOLD].average)) for d in rows],
        thrusts=[daily[i].day for i in thrusts],
    )
