"""Cross-stock and cross-session centrality on a fixed 20-return sample."""

from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from fractions import Fraction
from itertools import combinations

from scripts.research.observation_precision import value24 as _value
from scripts.research.stock_peer_window import Study, status

WINDOW = 20
_CONTEXT = Context(prec=96, rounding=ROUND_HALF_UP)


def _decimal(x):
    return Decimal(x.numerator) / Decimal(x.denominator)


def _gap(left, right, xx, yy):
    """One minus Pearson correlation. Rationalize near +1 before rounding."""
    xy = sum(x*y for x, y in zip(left, right, strict=True))
    r2 = xy**2 / (xx*yy)
    magnitude = _decimal(r2).sqrt()
    if xy <= 0:
        return 1 + magnitude
    return _decimal(1-r2) / (1+magnitude)


def _spatial(columns):
    centered = {}
    for s, values in columns.items():
        mean = sum(values) / len(values)
        centered[s] = [x-mean for x in values]
    squares = {s: sum(x*x for x in xs) for s, xs in centered.items()}
    constants = [s for s, ss in squares.items() if not ss]
    if constants:
        return constants, {}
    totals = dict.fromkeys(columns, Decimal(0))
    for s, t in combinations(columns, 2):
        gap = _gap(centered[s], centered[t], squares[s], squares[t])
        totals[s] += gap
        totals[t] += gap
    return [], {s: total / (len(columns)-1) for s, total in totals.items()}


def _temporal(dates, columns):
    # Z squared uses the population variance within each day's fixed group.
    n = len(columns)
    flat, totals = [], dict.fromkeys(columns, Fraction())
    for d, xs in zip(dates, zip(*columns.values(), strict=True), strict=True):
        mean = sum(xs) / n
        deviations = [(x-mean)**2 for x in xs]
        variance = sum(deviations) / n
        if not variance:
            flat.append(d)
            continue
        for s, v in zip(columns, deviations, strict=True):
            totals[s] += v / variance
    if flat:
        return flat, {}
    return [], {s: total / len(dates) for s, total in totals.items()}


def _analyze(dates, columns):
    flat, z_squared = _temporal(dates, columns)
    with localcontext(_CONTEXT):
        constants, gaps = _spatial(columns)
        results, states = [], []
        for s in columns:
            gap, z2 = gaps.get(s), z_squared.get(s)
            spatial = "constant_series" if constants else "perfect_comovement" if not gap else None
            temporal = "flat_cross_section" if flat else "always_at_mean" if not z2 else None
            states.extend("blocked" if reason else "ok" for reason in (spatial, temporal))
            results.append(dict(
                symbol=s, spatial_blocker=spatial, temporal_blocker=temporal,
                mean_correlation_gap=format(gap, ".24g") if gap is not None else None,
                scc=format(1/(2*gap), ".24g") if gap else None,
                mean_squared_z=_value(z2), tcc=_value(1/z2) if z2 else None,
            ))
        return dict(
            status=status(states), constant_symbols=constants,
            flat_cross_section_dates=flat, results=results,
        )


STUDY = Study("stock_peer_network_v1", WINDOW, ("close_return",), _analyze)
read = STUDY.read
snapshot = STUDY.snapshot


def main(argv=None):
    return STUDY.cli(__doc__, argv)


if __name__ == "__main__":
    raise SystemExit(main())
