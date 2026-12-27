"""Cross-sectional diagnostics. Only integer ranks go through NumPy, never money."""

from collections import defaultdict
from decimal import Decimal

import numpy as np

from app.factors.rank_ic import mean, standard_deviation

STYLE = ("beta_60", "volatility_20", "liquidity_20")
PAIRED = ("c1", "overnight", "intraday", "c5", "c10", "c20", "open20")
TOP = 20
TAILS = {"q1": 1, "q5": 5, "top20": 6}


def codes(values):
    """Preserve Decimal equality and order. -1 is always missing."""
    positions = {x: i for i, x in enumerate(sorted(set(values) - {None}))}
    return np.array([positions.get(x, -1) for x in values], dtype=np.int64)


def ranks(x):
    """Twice the centered midrank. Bound n³ for all int64 dot products."""
    if len(x) > 100_000 or np.any(x < 0):
        raise ValueError("invalid rank sample")
    _, inv, counts = np.unique(x, return_inverse=True, return_counts=True)
    return (2 * np.cumsum(counts) - counts - len(x))[inv]


def correlation(xy, xx, yy):
    if xx <= 0 or yy <= 0:
        return None
    return Decimal(xy) / Decimal(xx * yy).sqrt()


def rank_ic(x, y):
    mask = (x >= 0) & (y >= 0)
    a, b = ranks(x[mask]), ranks(y[mask])
    return correlation(int(a @ b), int(a @ a), int(b @ b))


def portfolio(symbols, x, higher):
    """Assign midrank quintiles and Top20 before seeing any label. Symbols sorted."""
    sample = np.flatnonzero(x >= 0)
    n = len(sample)
    oriented = x[sample] if higher else -x[sample]
    mid = ranks(x[sample]) * (1 if higher else -1)
    buckets = (mid + n - 1) * 5 // (2 * n) if n else mid
    top = sample[np.argsort(-oriented, kind="stable")[:TOP]]
    groups = [sample[buckets == i] for i in range(5)]
    return sample, groups, top, {symbols[i] for i in top}


def group_returns(positions, returns):
    sample, groups, top, _ = positions

    def summarize(indices):
        values = [returns[i] for i in indices if returns[i] is not None]
        return dict(n=len(indices), observed=len(values), gross=mean(values))

    return [summarize(idx) for idx in [sample, *groups, top]]


def observe(symbols, x, higher, labels, targets, previous):
    positions = portfolio(symbols, x, higher)
    picks = {
        "q1": {symbols[i] for i in positions[1][0]},
        "q5": {symbols[i] for i in positions[1][-1]},
        "top20": positions[-1],
    }
    sign = 1 if higher else -1
    changes = {}
    for name, current in picks.items():
        prior = previous[name] if previous else None
        changes[name] = None
        if prior and current:
            changes[name] = 1 - Decimal(2 * len(prior & current)) / (len(prior) + len(current))
    row = dict(n=len(positions[0]), ic={}, pairs={}, matched={}, changes=changes)
    for name, y in targets.items():
        value = rank_ic(x, y)
        row["ic"][name] = value * sign if value is not None else None
        row["pairs"][name] = int(np.sum((x >= 0) & (y >= 0)))
    if "open20" in targets:
        row["groups"] = group_returns(positions, labels["open20"])
        mask = np.logical_and.reduce([targets[k] >= 0 for k in PAIRED]) & (x >= 0)
        paired = {k: rank_ic(x[mask], targets[k][mask]) for k in PAIRED}
        if all(v is not None for v in paired.values()):
            row["matched"] = {k: v * sign for k, v in paired.items()}
    return row, picks


def pair_correlations(features):
    """One common available signal-day universe. No forward returns in this mask."""
    mask = np.logical_and.reduce([v >= 0 for v in features.values()])
    names = list(features)
    matrix = np.column_stack([ranks(x[mask]) for x in features.values()])
    gram = (matrix.T @ matrix).tolist()
    return {
        f"{a}/{b}": correlation(gram[i][j], gram[i][i], gram[j][j])
        for i, a in enumerate(names)
        for j, b in enumerate(names[:i])
    }


def industry_gram(matrix, industries):
    """Within-industry cross-products of global midranks (industry fixed effects)."""
    gram = [[Decimal(v) for v in row] for row in (matrix.T @ matrix).tolist()]
    _, groups, counts = np.unique(industries, return_inverse=True, return_counts=True)
    totals = np.zeros((len(counts), matrix.shape[1]), dtype=np.int64)
    np.add.at(totals, groups, matrix)
    # Batch groups by size, dividing only once per cell and size.
    for n in np.unique(counts):
        # Group rank totals can grow as n². Use unbounded integers for their products.
        subset = totals[counts == n].astype(object)
        for i, row in enumerate((subset.T @ subset).tolist()):
            for j, value in enumerate(row):
                gram[i][j] -= Decimal(value) / int(n)
    return gram


def residualize(gram, k):
    norm = gram[k][k]
    if norm <= Decimal("1e-12"):
        return gram
    return [
        [v - gram[i][k] * gram[k][j] / norm for j, v in enumerate(row)]
        for i, row in enumerate(gram)
    ]


def partial_ics(features, y, industry, cap=None):
    """Partial rank correlations with equal observations at each adjustment step."""
    cols = {**features, **({"size": cap} if cap is not None else {}), "target": y}
    mask = np.logical_and.reduce([x >= 0 for x in [*cols.values(), industry]])
    if not np.any(mask):
        return None
    matrix = np.column_stack([ranks(x[mask]) for x in cols.values()])
    raw = (matrix.T @ matrix).tolist()
    within = industry_gram(matrix, industry[mask])
    adjusted = within
    for name in STYLE:
        adjusted = residualize(adjusted, list(cols).index(name))
    stages = dict(raw=raw, industry=within, style=adjusted)
    if cap is not None:
        stages["size"] = residualize(adjusted, list(cols).index("size"))

    def partial(g, i):
        # Treat fully explained ranks as undefined, including the controls.
        if min(g[i][i], g[-1][-1]) <= Decimal("1e-12"):
            return None
        return correlation(g[i][-1], g[i][i], g[-1][-1])

    return dict(
        n=len(matrix),
        values={
            name: {k: partial(g, i) for k, g in stages.items()} for i, name in enumerate(features)
        },
    )


def stats(values):
    valid = [v for v in values if v is not None]
    avg = mean(valid)
    std = standard_deviation(valid) if valid and min(valid) != max(valid) else None
    return dict(
        n=len(valid),
        mean=avg,
        ir=avg / std if std else None,
        positive=Decimal(sum(x > 0 for x in valid)) / len(valid) if valid else None,
    )


def summarize_groups(rows):
    if not rows:
        return None
    groups = [
        dict(
            n=sum(g["n"] for g in col),
            observed=sum(g["observed"] for g in col),
            returns=stats(g["gross"] for g in col),
        )
        for col in zip(*rows, strict=True)
    ]
    spread, excess, monotone, complete_top = [], [], [], []
    for row in rows:
        universe, *q, top = [g["gross"] for g in row]
        if None not in (q[0], q[-1]):
            spread.append(q[-1] - q[0])
        if None not in (top, universe):
            excess.append(top - universe)
            if row[-1]["observed"] == TOP:
                complete_top.append(top - universe)
        if None not in q:
            monotone.append(int(q == sorted(q)))
    return dict(
        groups=dict(zip(("all", "q1", "q2", "q3", "q4", "q5", "top20"), groups, strict=True)),
        spread=stats(spread),
        excess=stats(excess),
        complete_top_excess=stats(complete_top),
        monotone=sum(monotone),
        complete_quintiles=len(monotone),
    )


def endpoint_drawdown(rows, group):
    """Worst observed gross drawdown at 20-session endpoints within a continuous run."""
    level = high = Decimal(1)
    worst = None
    for row in rows:
        value = row["groups"][TAILS[group]]["gross"] if "groups" in row else None
        if row["changes"][group] is None or value is None:
            # A new period, gate exit, skipped selection or missing label breaks the run.
            level = high = Decimal(1)
        if value is not None:
            level *= 1 + value
            high = max(level, high)
            worst = min(worst or Decimal(), level / high - 1)
    return worst


def summarize_factor(rows):
    horizons = sorted({k for r in rows for k in r["ic"]})
    matched = [r["matched"] for r in rows if r["matched"]]
    return dict(
        signals=len(rows),
        ic={
            k: dict(
                **stats(r["ic"].get(k) for r in rows),
                eligible=sum(r["n"] for r in rows if k in r["ic"]),
                observed=sum(r["pairs"].get(k, 0) for r in rows),
            )
            for k in horizons
        },
        matched={k: stats(r[k] for r in matched) for k in PAIRED},
        tails={
            name: dict(
                turnover=stats(r["changes"][name] for r in rows),
                endpoint_drawdown=endpoint_drawdown(rows, name),
            )
            for name in TAILS
        },
        open20=summarize_groups([r["groups"] for r in rows if "groups" in r]),
    )


def summarize(days):
    factors, pairs = defaultdict(list), defaultdict(list)
    controls = {}
    for day in days:
        for name, row in day["factors"].items():
            factors[name].append(row)
        for pair, value in day["correlations"].items():
            pairs[pair].append(value)
    for field in ("industry_style", "with_size"):
        rows = [d[field] for d in days if d.get(field)]
        observations = defaultdict(list)
        for row in rows:
            for name, values in row["values"].items():
                observations[name].append(values)
        controls[field] = dict(
            days=len(rows),
            sample=sum(r["n"] for r in rows),
            factors={
                name: {stage: stats(v[stage] for v in values) for stage in values[0]}
                for name, values in observations.items()
            },
        )
    return dict(
        decisions=len(days),
        active=sum("composite" in d["factors"] for d in days),
        factors={k: summarize_factor(v) for k, v in factors.items()},
        correlations={k: stats(v) for k, v in pairs.items()},
        controls=controls,
    )
