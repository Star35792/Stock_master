"""Round exact observations once, even near halfway and under a hostile decimal context."""

from decimal import ROUND_DOWN, ROUND_HALF_UP, Context, Decimal as D, localcontext
from fractions import Fraction as F
from random import Random

import pytest

from scripts.research import stock_peer_turnover as turnover, stock_peer_volatility as volatility
from scripts.research.observation_precision import ratio24, rounded_root, value24


def direct(x, precision=24):
    with localcontext(Context(prec=precision, rounding=ROUND_HALF_UP)):
        return D(x.numerator) / D(x.denominator)


@pytest.mark.parametrize("digits", [1, 24, 36, 96])
def test_root_and_ratio_boundaries(digits):
    halfway = F(10**digits + 5, 10**(digits+2))
    with localcontext(Context(prec=2, rounding=ROUND_DOWN)):
        for scale in (F(1, 10**301), F(1), F(10**405)):
            for side in (-1, 0, 1):
                x = (halfway + F(side, 10**535)) * scale
                assert rounded_root(x*x, digits) == direct(x, digits)
                assert D(value24(x)) == direct(x)
                assert D(value24(-x)) == direct(-x)


def test_ratios_match_direct_rounding_in_both_integer_paths():
    rng = Random(33)
    for bits in (40, 1024, 1025, 31000):
        for _ in range(12):
            a, b = rng.getrandbits(bits), rng.getrandbits(bits) + 1
            for n, d in ((a, b), (-a, 13), (13, b)):
                assert D(ratio24(n, d)) == direct(F(n, d))
    assert value24(None) is None
    assert value24(F(0)) == "0"
    assert rounded_root(F(0)) == 0
    with pytest.raises(ValueError):
        ratio24(1, 0)
    for x, digits in ((-1, 24), (1, 0), (1, 97), (1, True)):
        with pytest.raises(ValueError):
            rounded_root(F(x), digits)


@pytest.mark.parametrize(("a", "b"), [
    (10, 1), (-1000, 1), (1, 3), (11, 10**15), (10**28, 3), (10**25-1, 10**23),
])
def test_common_factor_does_not_change_display(a, b):
    scale = 10**610
    assert ratio24(a, b) == ratio24(a*scale, b*scale)


def test_rounding_does_not_change_relative_signs_or_move_the_last_digit():
    x = F(10**24+5, 10**26) - F(1, 10**110)
    # Zero-centered points with sum of squares 19 give sample deviation x.
    z = [3, -3, F(1, 2), F(-1, 2), F(1, 2), F(-1, 2)] + [0]*14
    zeros = [F(0)]*20
    with localcontext(Context(prec=3, rounding=ROUND_DOWN)):
        stats = volatility._analyze(range(20), {"a": [x*(y+1) for y in z], "b": zeros})
        panels = {"a": [x]*20, "b": zeros}
        changes = turnover._summaries(panels, panels)
    assert D(stats["mean_sample_std"]) == direct(x/2)
    assert D(changes["last_sample_mean_change"]) == direct(x/2)
    for report, field, direction in (
        (stats, "sample_std", "relative_sign"), (changes, "last_change", "last_sign"),
    ):
        a, b = report["results"]
        assert [a[direction], b[direction]] == [1, -1]
        for key in (field, "mean_return", "signed_mean"):
            assert D(a[key]) == D("0.01")
            assert D(b[key]) == 0


def test_mean_of_roots_refines_bounds_or_declines_uncertified_result():
    assert D(volatility._mean_std([F(2, 10**200)])) == rounded_root(F(2, 10**200), 24)
    tiny = F(1, 10**420)
    result = volatility._analyze(range(2), {"a": [tiny, F()], "b": [F(), F()]})
    assert result["blocker"] == "indeterminate_mean_std"
    assert result["status"] == "blocked" and not result["results"]
