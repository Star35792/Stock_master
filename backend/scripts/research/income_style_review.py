"""After-the-fact style diagnostics. Neither price nor total return enters any order."""

from collections import Counter
from datetime import date
from decimal import Context, Decimal as D, localcontext
from itertools import combinations
from statistics import median

from scripts.ingest import csi_dividend_receipt as receipt, publish_csi_dividend_total_return as csi
from scripts.research import mixed_account_metrics as metrics

CAPTURE = "03ba638c7ed02e86b955aca13dcac1299bfdd37e7acf161cd280297ab8957ab1"
OFFSETS = tuple(range(0, 60, 3))


def _returns(values):
    return tuple(q / p - 1 for p, q in zip(values[:-1], values[1:], strict=True))


def _centered(values):
    average = sum(values, D()) / len(values)
    deviations = tuple(v - average for v in values)
    return deviations, sum((v * v for v in deviations), D())


def _fit(asset, index):
    a, aa = asset
    b, bb = index
    if not aa or not bb:
        raise ValueError("no variation in a comparison series")
    cross = sum(x * y for x, y in zip(a, b, strict=True))
    return cross / bb, cross / (aa * bb).sqrt()


def _statistics(days, values):
    # The first close is the start value. The accounting risk convention includes a zero then.
    multiple = values[-1] / values[0]
    return dict(
        total=multiple - 1,
        cagr=multiple ** (metrics.CALENDAR_YEAR / (days[-1] - days[0]).days) - 1,
        drawdown=metrics._drawdown(days, values)["drawdown"],
        sharpe=metrics._risk(days, values)["sharpe"],
    )


def _matched(gross_returns, equity, stocks):
    if len(gross_returns) + 1 != len(equity) or len(equity) != len(stocks):
        raise ValueError("unaligned investment dates")
    # This is a frictionless index-plus-cash reference, not a hypothetical ETF fill.
    path = [equity[0]]
    for i, daily in enumerate(gross_returns):
        if not D() <= stocks[i] <= equity[i] or equity[i] <= 0:
            raise ValueError("invalid prior stock weight")
        path.append(path[-1] * (1 + stocks[i] / equity[i] * daily))
    return path


def _span(days, prices, gross, books, left, right):
    d = days[left:right]
    points = gross[left:right]
    passive = _statistics(d, points)
    price = _statistics(d, prices[left:right])
    full = _returns(points)
    market = _centered(full)
    arms = {}
    for label, offset in sorted(books):
        row = books[label, offset]
        stock, values = row["stocks"][left:right], row["equity"][left:right]
        held = _statistics(d, values)
        matched = _statistics(d, _matched(full, values, stock))
        beta, corr = _fit(_centered(_returns(values)), market)
        result = dict(held, beta=beta, correlation=corr, r_squared=corr * corr)
        for k in held:
            result["matched_" + k] = matched[k]
            result["vs_index_" + k] = held[k] - passive[k]
            result["vs_matched_" + k] = held[k] - matched[k]
        result["relative"] = (1 + held["total"]) / (1 + passive["total"]) - 1
        arms.setdefault(label, []).append((offset, result))
    groups = {}
    for name, rows in arms.items():
        sample = [r for o, r in rows]
        groups[name] = dict(
            n=len(rows),
            median={k: median(x[k] for x in sample) for k in sample[0]},
            beat_full=sum(r["vs_index_total"] > 0 for r in sample),
            beat_matched=sum(r["vs_matched_total"] > 0 for r in sample),
            rows=rows,
        )
    return dict(start=d[0], end=d[-1], closes=len(d), gross=passive, price=price, arms=groups)


def _overlap(books, start):
    cross = [_centered(_returns(b["equity"][start:])) for b in books]
    correlations = [_fit(a, b)[1] for a, b in combinations(cross, 2)]
    return dict(
        n=len(correlations),
        low=min(correlations),
        high=max(correlations),
        median=median(correlations),
        mean=sum(correlations) / len(correlations),
    )


def _retained(days, books, left):
    """With zero stock trades, changes outside market value are net distribution accruals."""
    if any(t[1] > days[left] for b in books for t in b["fills"]):
        raise ValueError("non-passive holding window")
    gain = sum(b["equity"][-1] - b["equity"][left] for b in books)
    change = sum(b["stocks"][-1] - b["stocks"][left] for b in books)
    total = sum(b["equity"][-1] - b["equity"][0] for b in books)
    return dict(
        days_after=len(days) - left - 1,
        average_gain=gain / len(books),
        average_mark_change=change / len(books),
        average_nonstock=(gain - change) / len(books),
        contribution=gain / total if total else None,
    )


def _identity(days, books):
    fills = [f for book in books for f in book["fills"]]
    sales = [f for f in fills if f[3] < 0]

    def events(data):
        return len({(f[0], f[1], f[2], f[3] > 0, f[5]) for f in data})

    sets = [frozenset(b["holdings"]) for b in books]
    common = [len(a & b) for a, b in combinations(sets, 2)]
    last = max(t[1] for t in fills)
    i = days.index(last)
    return dict(
        symbols=len({f[2] for f in fills}),
        fills=len(fills),
        distinct_fills=events(fills),
        sales=len(sales),
        distinct_sales=events(sales),
        sold_symbols=len({f[2] for f in sales}),
        last=last,
        final_lists=len(set(sets)),
        common_to_all=sorted(frozenset.intersection(*sets)),
        mean_overlap=D(sum(common)) / len(common),
        frequency=dict(Counter(s for h in sets for s in h)),
        entire=_overlap(books, 0),
        after_last=_overlap(books, i),
        retained=_retained(days, books, i),
        since_2024=_retained(days, books, days.index(date(2023, 12, 29))),
    )


def evaluate(days, books, levels):
    price, gross = levels
    if list(price) != list(days) or list(gross) != list(days) or len(days) != 1440:
        raise ValueError("different style calendar")
    for name in ("OS", "OP", "H"):
        if any((name, offset) not in books for offset in OFFSETS):
            raise ValueError("incomplete continuous reference paths")
    for (_name, offset), book in books.items():
        if (
            offset not in OFFSETS
            or len(book["equity"]) != len(days)
            or len(book["stocks"]) != len(days)
            or book["equity"][0] != D(50000)
            or book["stocks"][0] != 0
        ):
            raise ValueError("unmatched capital, exposure or dates")
    main = [books["OS", o] for o in OFFSETS]
    identity = _identity(days, main)
    starts = {
        "entire": (0, len(days)),
        "after_last": (days.index(identity["last"]), len(days)),
        "since_2024": (days.index(date(2023, 12, 29)), len(days)),
    }
    left = 0
    for year in range(days[0].year, days[-1].year + 1):
        right = max(i for i, day in enumerate(days) if day.year == year) + 1
        starts[str(year)] = (left, right)
        left = right - 1
    prices, points = tuple(price.values()), tuple(gross.values())
    spans = {k: _span(days, prices, points, books, a, b) for k, (a, b) in starts.items()}
    return dict(
        research_only=True,
        automatic_promotion=False,
        pit_verified=False,
        receipt=CAPTURE,
        gross_index="H00922",
        price_index="000922",
        first=points[0],
        last=points[-1],
        identity=identity,
        spans=spans,
    )


def review(days, books):
    with localcontext(Context(prec=28)):
        return evaluate(days, books, csi.get_history(receipt.PATH, CAPTURE))
