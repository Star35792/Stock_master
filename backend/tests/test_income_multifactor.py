"""Behavioral tests for the preregistered full-pool and coverage rankings."""

from dataclasses import replace
from decimal import Decimal as D, localcontext

import pytest

from app.strategies import income_multifactor as model

FACTORS = model.MarketFactors(
    ret_1d=D(".01"),
    volume_chg_1d=D(".1"),
    ma_gap_5=D(".1"),
    momentum_5=D(".1"),
    reversal_5=D("-.1"),
    volatility_5=D(".1"),
    volatility_20=D(".1"),
    downside_volatility_20=D(".1"),
    liquidity_20=D("100"),
    volume_stability_20=D("-.1"),
    momentum_20=D(".1"),
    abnormal_volume_pressure=D(".1"),
    max_drawdown_20=D("-.1"),
    momentum_60=D(".1"),
    beta_60=D("1"),
    residual_volatility_60=D(".1"),
)


def _stock(symbol, *, industry=None, annual=("2", "2", "2"), close="10", **changes):
    factors = FACTORS._replace(**{k: D(v) if v is not None else None for k, v in changes.items()})
    cash = tuple(map(D, annual)) if annual is not None else None
    return model.Company(symbol, industry or symbol, D(close), cash, factors)


def _peers(industry, up=2):
    # Leave all five in the liquid peer universe but outside the complete-case ranking.
    return [
        _stock(f"{industry}-{i}", industry=industry, annual=None, momentum_20=str(int(i < up)))
        for i in range(5)
    ]


@pytest.mark.parametrize(
    ("group", "base", "better", "worse"),
    [
        (0, True, dict(close="10"), dict(annual=("3", "3", "3"), close="20")),
        (0, False, dict(annual=("1", "2", "3")), dict(annual=("2", "1", "3"))),
        (0, False, dict(annual=("1", "2", "3")), dict(annual=("1", "3", "2"))),
        (1, False, dict(max_drawdown_20="-.1"), dict(max_drawdown_20="-.2")),
        (1, False, dict(volatility_5=".1"), dict(volatility_5=".2")),
        (1, True, dict(volatility_20=".1"), dict(volatility_20=".2")),
        (1, False, dict(downside_volatility_20=".1"), dict(downside_volatility_20=".2")),
        (1, False, dict(residual_volatility_60=".1"), dict(residual_volatility_60=".2")),
        (1, False, dict(beta_60=".5"), dict(beta_60="-.9")),
        (2, True, dict(liquidity_20="200"), dict(liquidity_20="100")),
        (2, False, dict(volume_stability_20="-.1"), dict(volume_stability_20="-.2")),
        (2, False, dict(volume_chg_1d="-.5"), dict(volume_chg_1d=".1")),
        (2, False, dict(abnormal_volume_pressure=".1"), dict(abnormal_volume_pressure=".2")),
        (3, False, dict(reversal_5=".2", momentum_5="-.2"), dict()),
        (3, False, dict(ret_1d=".01"), dict(ret_1d="-.02")),
        (3, False, dict(ma_gap_5="-.2"), dict(ma_gap_5=".1")),
        (3, False, dict(momentum_20="-.2"), dict(momentum_20=".1")),
    ],
)
def test_isolated_direction_equal_group_weights_and_three_factor_control(
    group, base, better, worse
):
    result = model.rank([_stock("Z", **better), _stock("A", **worse), *_peers("Z"), *_peers("A")])
    winner, other = result.shortlist()
    assert winner.symbol == "Z"
    # Ties score one twice-rank per item. A sole distinction moves exactly one factor.
    unit = (30, 10, 15, 12)[group]
    for row, sign in ((winner, -1), (other, 1)):
        scores = [60] * 4
        scores[group] += sign * unit
        assert row.groups == tuple(scores)
        assert row.base == 3 + sign * int(base)
        assert row.score == 240 + sign * unit


def test_breadth_uses_fraction_of_other_positive_peers_before_completeness():
    # Two of five vs three of eight. Using raw counts would reverse the ranking.
    extras = [_stock(f"extra{i}", industry="A", annual=None, momentum_20="0") for i in range(3)]
    res = model.rank([_stock("Z"), _stock("A"), *_peers("Z", 2), *_peers("A", 3), *extras])
    first, second = res.shortlist()
    assert (first.symbol, first.groups, second.groups) == ("Z", (60, 60, 60, 48), (60, 60, 60, 72))
    assert first.base == second.base == 3
    assert res.eligible == 15 and res.excluded == {"no_cash_history": 13}
    # Five total names give each only four peers. Unclassified stocks never form a sector.
    for industry, n in (("small", 5), ("unknown", 6)):
        sparse = model.rank(_stock(str(i), industry=industry) for i in range(n))
        assert sparse.excluded == {"few_peers": n} and not sparse.ranked


def test_own_gain_does_not_lift_breadth_and_duplicate_cannot_supply_a_fifth_peer():
    # Without self-exclusion the two breadth ratios differ (3/6 vs 5/11).
    extra = [
        _stock(f"extra{i}", industry="A", annual=None, momentum_20=str(int(i < 2)))
        for i in range(5)
    ]
    tied = model.rank([_stock("Z"), _stock("A"), *_peers("Z"), *_peers("A"), *extra])
    assert [r.groups for r in tied.ranked] == [(60, 60, 60, 60)] * 2
    peers = _peers("Z")[:4]
    with pytest.raises(ValueError, match="duplicate"):
        model.rank([_stock("Z"), *peers, peers[0]])


def test_midrank_and_coverage_control_use_the_same_complete_cross_section():
    rows = [_stock(s, industry="x", volatility_20=v) for s, v in zip("ABCD", "1123", strict=True)]
    rows.extend(
        [
            _stock("E", industry="x", momentum_60=None),
            _stock("F", industry="x", residual_volatility_60=None),
            _stock("G", industry="x", annual=None),
        ]
    )
    res = model.rank(rows)
    assert res.excluded == {"incomplete_market_factors": 2, "no_cash_history": 1}
    assert [r.groups for r in res.ranked] == [(180, 150 + 10 * k, 180, 180) for k in (1, 1, 4, 6)]
    assert [r.base for r in res.ranked] == [7, 7, 10, 12]
    assert res.shortlist(control=True) == res.shortlist()


def test_multifactor_and_coverage_can_reverse_buy_priority():
    result = model.rank(
        [
            _stock("M", volatility_20=".2", volatility_5=".05", beta_60=".3"),
            _stock("C"),
            *_peers("M"),
            *_peers("C"),
        ]
    )
    assert [r.symbol for r in result.shortlist()] == ["M", "C"]
    assert [r.symbol for r in result.shortlist(control=True)] == ["C", "M"]


def test_cut_sixteen_by_symbol_before_testing_trend_without_refill():
    trends = {0: "-1", 1: "0", 16: "5", 17: "10"}
    res = model.rank(
        _stock(f"S{i:02}", industry="x", momentum_60=trends.get(i, "1"))
        for i in reversed(range(18))
    )
    assert len({(r.score, r.base) for r in res.ranked}) == 1
    for control in (False, True):
        assert [r.symbol for r in res.shortlist(control=control)] == [
            f"S{i:02}" for i in range(2, 16)
        ]


def test_exact_payout_and_absolute_values_with_small_decimal_context():
    a = _stock("Z", close="10.0000000000000000001", beta_60="-.1000000000000000001")
    b = _stock("A", close="10.0000000000000000002", beta_60="-.1000000000000000002")
    with localcontext(prec=2):
        top, other = model.rank([a, b, *_peers("Z"), *_peers("A")]).shortlist()
    assert (top.symbol, top.groups, other.groups) == ("Z", (30, 50, 60, 60), (90, 70, 60, 60))


@pytest.mark.parametrize(
    "row",
    [
        _stock("x", momentum_5="-.2"),
        _stock("x", momentum_20=None),
        _stock("x", annual=("1", "0", "2")),
        _stock("x", beta_60="NaN"),
        replace(_stock("x"), factors=FACTORS._replace(beta_60=0.1)),
    ],
)
def test_inconsistent_mirror_missing_peer_return_or_invalid_numerics_fail_closed(row):
    with pytest.raises(ValueError):
        model.rank([row, *_peers("x")])
