"""Twenty-session returns signed by volatility relative to a fixed stock sample."""

from decimal import Decimal, localcontext
from fractions import Fraction
from math import isqrt

from scripts.research.stock_path_indicators import CONTEXT
from scripts.research.stock_peer_window import Study, status
from scripts.research.stock_session_returns import _value

WINDOW = 20


def _relative_sign(variance: Fraction, sample) -> int | None:
    """Compare a deviation with the mean deviation, including itself.

    Work in units of the candidate deviation. Use exact rational roots where
    possible, otherwise enclose each root between adjacent rational ticks.
    """
    if variance == 0:
        return -1 if any(sample) else 0
    scale = 10**48
    lower = Fraction()
    uncertain = 0
    for other in sample:
        ratio = other / variance
        a, b = isqrt(ratio.numerator), isqrt(ratio.denominator)
        if a*a == ratio.numerator and b*b == ratio.denominator:
            lower += Fraction(a, b)
        else:
            lower += Fraction(isqrt(ratio.numerator * scale**2 // ratio.denominator), scale)
            uncertain += 1
    n = len(sample)
    if not uncertain:
        return (n > lower) - (n < lower)
    if n <= lower:
        return -1
    if n >= lower + Fraction(uncertain, scale):
        return 1
    return None


def _analyze(dates, columns):
    means = {s: sum(xs) / len(dates) for s, xs in columns.items()}
    variances = {
        s: sum((x-means[s])**2 for x in xs) / (len(dates)-1) for s, xs in columns.items()
    }
    with localcontext(CONTEXT):
        deviations = {
            s: (Decimal(v.numerator) / Decimal(v.denominator)).sqrt() for s, v in variances.items()
        }
        threshold = format(sum(deviations.values()) / len(deviations), ".24g")
        stds = {s: format(value, ".24g") for s, value in deviations.items()}
    results = []
    for s, v in variances.items():
        direction = _relative_sign(v, variances.values())
        results.append(dict(
            symbol=s, mean_return=_value(means[s]), sample_std=stds[s],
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
