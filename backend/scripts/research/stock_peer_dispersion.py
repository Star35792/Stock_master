"""Fixed-sample cross-sectional absolute deviation and a descriptive quadratic fit."""

from math import lcm

from scripts.research.observation_precision import ratio24 as _ratio, value24 as _value
from scripts.research.stock_peer_window import Study

WINDOW = 60


def _fit(x, y):
    """Fit y = a + b*x + c*x² to distinct dates. No inference or thresholds."""
    design = dict(distinct_absolute_means=len(set(x)), intercept=None, linear=None,
                  quadratic=None, r_squared=None, predictor_gap=None)
    if design["distinct_absolute_means"] < 3:
        return dict(design, blocker="singular_design")
    if len(set(y)) == 1:
        return dict(design, blocker="constant_dispersion")

    # Put both columns on one integer scale. This keeps the small normal
    # equations exact, even when x and x² are almost linearly dependent.
    scale = lcm(*(v.denominator for v in x+y))
    X = [v.numerator * (scale // v.denominator) for v in x]
    Y = [v.numerator * (scale // v.denominator) for v in y]
    Z = [v*v for v in X]
    n = len(x)

    def product(u, v):
        return n * sum(a*b for a, b in zip(u, v, strict=True)) - sum(u)*sum(v)

    xx, xz, zz = product(X, X), product(X, Z), product(Z, Z)
    xy, zy, yy = product(X, Y), product(Z, Y), product(Y, Y)
    det = xx*zz - xz*xz
    p, q = xy*zz - zy*xz, zy*xx - xy*xz
    design.update(
        intercept=_ratio(sum(Y)*det - p*sum(X) - q*sum(Z), n*scale*det),
        linear=_ratio(p, det), quadratic=_ratio(q*scale, det),
        r_squared=_ratio(p*xy + q*zy, det*yy), predictor_gap=_ratio(det, xx*zz),
    )
    return dict(design, blocker=None)


def _analyze(dates, columns):
    means, deviations = [], []
    for xs in zip(*columns.values(), strict=True):
        mean = sum(xs) / len(xs)
        means.append(mean)
        deviations.append(sum(abs(x-mean) for x in xs) / len(xs))
    fit = _fit([abs(v) for v in means], deviations)
    return dict(
        status="partial" if fit["blocker"] else "ok", fit=fit,
        results=[dict(
            trade_date=dates[-1], sample_size=len(columns), observations=len(dates),
            sample_mean_return=_value(means[-1]), csad=_value(deviations[-1]),
            average_csad=_value(sum(deviations)/len(deviations)),
        )],
    )


STUDY = Study("stock_peer_dispersion_v1", WINDOW, ("close_return",), _analyze)
read = STUDY.read
snapshot = STUDY.snapshot


def main(argv=None):
    return STUDY.cli(__doc__, argv)


if __name__ == "__main__":
    raise SystemExit(main())
