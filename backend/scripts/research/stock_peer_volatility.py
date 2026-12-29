"""Twenty-session returns signed by volatility relative to a fixed stock sample."""

from decimal import Decimal
from fractions import Fraction
from math import isqrt

from scripts.research.observation_precision import rounded_root, value24 as _value
from scripts.research.stock_peer_window import Study, status

WINDOW = 20


def _sum_bounds(variances, scale):
    lower = Fraction()
    uncertain = 0
    for ratio in variances:
        a, b = isqrt(ratio.numerator), isqrt(ratio.denominator)
        if a*a == ratio.numerator and b*b == ratio.denominator:
            lower += Fraction(a, b)
        else:
            lower += Fraction(isqrt(ratio.numerator * scale**2 // ratio.denominator), scale)
            uncertain += 1
    return lower, lower + Fraction(uncertain, scale)


def _mean_std(sample):
    for scale in (10**48, 10**96, 10**192, 10**384):
        lower, upper = _sum_bounds(sample, scale)
        left, right = (_value(x/len(sample)) for x in (lower, upper))
        if Decimal(left) == Decimal(right):
            return left
    return None


def _relative_sign(variance: Fraction, sample) -> int | None:
    """Compare a deviation with the mean deviation, including itself.

    Work in units of the candidate deviation. Use exact rational roots where
    possible, otherwise enclose each root between adjacent rational ticks.
    """
    if variance == 0:
        return -1 if any(sample) else 0
    scale = 10**48
    lower, upper = _sum_bounds((other/variance for other in sample), scale)
    n = len(sample)
    if lower == upper:
        return (n > lower) - (n < lower)
    if n <= lower:
        return -1
    if n >= upper:
        return 1
    return None


def _analyze(dates, columns):
    means = {s: sum(xs) / len(dates) for s, xs in columns.items()}
    variances = {
        s: sum((x-means[s])**2 for x in xs) / (len(dates)-1) for s, xs in columns.items()
    }
    threshold = _mean_std(variances.values())
    if threshold is None:
        return dict(
            status="blocked", blocker="indeterminate_mean_std", mean_sample_std=None, results=[],
        )
    results = []
    for s, v in variances.items():
        direction = _relative_sign(v, variances.values())
        results.append(dict(
            symbol=s, mean_return=_value(means[s]), sample_std=str(rounded_root(v, 24)),
            relative_sign=direction,
            signed_mean=_value(means[s]*direction) if direction is not None else None,
            blocker="indeterminate_comparison" if direction is None else None,
        ))
    return dict(
        status=status("blocked" if r["blocker"] else "ok" for r in results),
        mean_sample_std=threshold, results=results,
    )


STUDY = Study(
    "stock_peer_volatility_v1", WINDOW, ("close_return", "daytime", "overnight"),
    _analyze, minimum=2,
)
read = STUDY.read
snapshot = STUDY.snapshot


def main(argv=None):
    return STUDY.cli(__doc__, argv)


if __name__ == "__main__":
    raise SystemExit(main())
