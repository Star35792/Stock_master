"""Exact one-lot accounting against direct, synchronized scenario revaluation."""

from decimal import Decimal as D, localcontext
from fractions import Fraction as F
from random import Random
from statistics import pvariance

import pytest

from app.strategies import income_variance as sizing
from app.strategies.income_impact import Quote
from app.strategies.income_variance import Assessment, Series, assess

NAMES = tuple(f"{i:06d}.SZ" for i in range(1, 9))
A, B, C = NAMES[:3]
ALL = frozenset(NAMES)
HOLDINGS = dict.fromkeys(reversed(NAMES), 200)


def _series(rate=0, price=1000):
    # With unit invested fraction, annualized volatility is exactly four times the rate.
    return Series(price, (rate, -rate, rate, -rate) + (0,) * 56)


def _book(rate=0, price=1000):
    return dict.fromkeys(NAMES, _series(rate, price))


@pytest.mark.parametrize(
    "price,cash,rate",
    [(1000, ".00000005", 1), (999, ".00999995", -1), (990, ".10", 0), (999, ".009999951", 0)],
)
def test_first_close_needs_only_price_and_exact_return_is_rounded_once(price, cash, rate):
    quotes = (Quote(1000, None), Quote(price, 1, D(cash))) + (Quote(price, 1),) * 59
    with localcontext(prec=2):
        assert Series.observe(quotes) == Series(price, (rate,) + (0,) * 59)


@pytest.mark.parametrize("index", [0, 1, 29, 60])
def test_incomplete_windows_never_join_across_gaps(index):
    quotes = (Quote(1000, 1),) * 61
    assert Series.observe(quotes[:index] + (None,) + quotes[index + 1 :]) is None
    partial = quotes[:index] + (Quote(1000, None),) + quotes[index + 1 :]
    assert (Series.observe(partial) is None) == bool(index)
    assert Series.observe(quotes[:60]) is None
    assert Series.observe(quotes * 2) is None


@pytest.mark.parametrize("rate", [2_000_000, 2_500_000, 3_000_000])
def test_closed_variance_band_at_eight_ten_and_twelve_percent(rate):
    answer = assess(D(16000), HOLDINGS, _book(rate), ALL, ALL, cash_control=False)
    assert answer == Assessment("hold", F(4 * rate, 10**8) ** 2, None, None)


@pytest.mark.parametrize("price", [875, 1000, 1125])
def test_closed_exposure_band_uses_full_equity(price):
    answer = assess(D(20000), HOLDINGS, _book(price=price), ALL, ALL, cash_control=True)
    assert answer == Assessment("hold", F(16 * price, 20000), None, None)


@pytest.mark.parametrize(
    "rate,equity,side,multiple",
    [
        (2_000_000, D("16000.000000000000000000000001"), "add", F(17, 16)),
        (3_000_000, D("15999.999999999999999999999999"), "cut", F(15, 16)),
    ],
)
def test_arbitrarily_close_to_boundaries_exact_ties_and_disabled_sides(
    rate, equity, side, multiple
):
    rows = _book(rate)
    before = (F(4 * rate * 16000, 10**8) / F(equity)) ** 2
    with localcontext(prec=3):
        assert assess(equity, HOLDINGS, rows, ALL, ALL, cash_control=False) == Assessment(
            side,
            before,
            before * multiple**2,
            A,
        )
        assert assess(equity, HOLDINGS, rows, set(), set(), cash_control=False) == Assessment(
            side,
            before,
            None,
            None,
        )


def test_nearest_variance_can_differ_from_nearest_volatility():
    rows = _book()
    rows.update({A: _series(10_000_000), B: _series(19_750_000), C: _series(-19_750_000)})
    shares = dict.fromkeys(NAMES, 100)
    result = assess(D(10000), shares, rows, {A, B}, set(), cash_control=False)
    # Alternatives have volatilities 8% and 11.9%. Only the former has the closer variance.
    assert result == Assessment("add", F(4, 100) ** 2, F(8, 100) ** 2, A)
    assert assess(D(10000), shares, rows, {B}, set(), cash_control=False).after == F(119, 1000) ** 2


def test_cancelled_exposures_and_constant_returns_do_not_force_an_overshoot():
    rows = _book()
    rows[A], rows[B] = _series(90_000_000), _series(-90_000_000)
    rows[C] = Series(1000, (90_001,) * 60)
    result = assess(D(16000), HOLDINGS, rows, ALL, ALL, cash_control=False)
    assert result == Assessment("add", F(0), None, None)


def test_exposure_tie_must_strictly_improve_and_cut_must_leave_a_lot():
    # 69% + 22% would miss the 80% target by exactly the same distance.
    rows = _book(price=700)
    rows[A], rows[C] = _series(price=2200), _series(price=500)
    shares = dict.fromkeys(NAMES, 100)
    args = D(10000), shares, rows
    assert assess(*args, {A}, ALL, cash_control=True) == Assessment("add", F(69, 100), None, None)
    assert assess(*args, ALL, ALL, cash_control=True) == Assessment(
        "add", F(69, 100), F(76, 100), B
    )
    high = assess(D(7000), shares, rows, ALL, ALL, cash_control=True)
    assert high == Assessment("cut", F(69, 70), None, None)


def _measure(equity, holdings, series, control):
    values = {k: n * series[k].close_fen for k, n in holdings.items()}
    if control:
        return F(sum(values.values()), 100) / F(equity)
    pnl = [sum(values[k] * series[k].rates[i] for k in holdings) for i in range(60)]
    return 240 * pvariance(list(map(F, pnl))) / (F(equity) * 100 * 10**8) ** 2


def _direct(equity, holdings, series, buys, cuts, control):
    before = _measure(equity, holdings, series, control)
    if control:
        low, target, high = F(7, 10), F(4, 5), F(9, 10)
    else:
        low, target, high = F(8, 100) ** 2, F(1, 100), F(12, 100) ** 2
    if low <= before <= high:
        return Assessment("hold", before, None, None)
    side, options, delta = ("add", buys, 100) if before < low else ("cut", cuts, -100)
    choices = []
    for symbol in options:
        n = holdings[symbol] + delta
        if n >= 100:
            after = _measure(equity, holdings | {symbol: n}, series, control)
            if abs(after - target) < abs(before - target):
                choices.append((abs(after - target), symbol, after))
    _, symbol, after = min(choices, default=(None, None, None))
    return Assessment(side, before, after, symbol)


@pytest.mark.parametrize("control", [False, True])
def test_direct_revaluation_matches_one_lot_updates_with_odd_grants_and_nonzero_means(control):
    rng = Random(240)
    seen = set()
    for i in range(60):
        size = (200_000, 3_000_000, 8_000_000)[i % 3]
        holdings = {k: rng.randrange(95, 1000) for k in NAMES}
        rows = {
            k: Series(rng.randrange(99, 5000), tuple(rng.randrange(-size, size) for _ in range(60)))
            for k in NAMES
        }
        amount = sum(v.close_fen * holdings[k] for k, v in rows.items())
        equity = D(amount) / (97, 80, 58)[i % 3] + D(".001202")
        buys, cuts = (set(rng.sample(NAMES, rng.randrange(9))) for _ in range(2))
        expected = _direct(equity, holdings, rows, buys, cuts, control)
        with localcontext(prec=3):
            result = assess(equity, holdings, rows, buys, cuts, cash_control=control)
        assert result == expected
        seen.add(result.side)
    assert seen == {"add", "hold", "cut"}


def test_bounded_cache_reuses_only_the_position_scenarios():
    rows = _book(1_000_000)
    sizing._risk.cache_clear()
    first = assess(D(16000), HOLDINGS, rows, ALL, ALL, cash_control=False)
    second = assess(D(17000), dict(reversed(HOLDINGS.items())), rows, {B}, ALL, cash_control=False)
    assert first.symbol == A and second.symbol == B and first.before != second.before
    rows[A] = _series(-1_000_000)
    third = assess(D(16000), HOLDINGS, rows, ALL, ALL, cash_control=False)
    assert third.before != first.before
    assess(D(16000), HOLDINGS | {B: 300}, rows, ALL, ALL, cash_control=False)
    info = sizing._risk.cache_info()
    assert info.hits == 1 and info.misses == 3 and 0 < info.maxsize <= 2048


@pytest.mark.parametrize("bad", [0.0, D("NaN"), D(0), D("-1")])
def test_invalid_equity_cannot_be_hidden_by_a_disabled_side(bad):
    with pytest.raises(ValueError):
        assess(bad, HOLDINGS, _book(), set(), set(), cash_control=False)


def test_both_policies_require_a_complete_identifiable_book():
    for rates in [(0,) * 59, (True,) * 60, [0] * 60]:
        with pytest.raises(ValueError):
            Series(100, rates)
    rows = _book()
    for control in (True, False):
        for shares, mapping, buys in (
            (HOLDINGS, rows | {A: None}, ALL),
            (HOLDINGS, rows, {"other"}),
            (HOLDINGS | {B: True}, rows, ALL),
            (dict.fromkeys(NAMES[1:], 100), rows, ALL),
        ):
            with pytest.raises(ValueError):
                assess(D(16000), shares, mapping, buys, ALL, cash_control=control)
