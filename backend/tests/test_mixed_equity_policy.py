"""Synthetic panels. Independent ordinal comparisons and exact adjusted returns."""

from dataclasses import replace
from decimal import Decimal as D, localcontext
from fractions import Fraction
from random import Random

import pytest

from scripts.research import mixed_equity_policy as policy
from tests.test_main_board_price_queues import _stock

Q = policy.original


def symbols(rows):
    return [int(v.symbol[:6]) for v in rows]


def test_industry_first_second_and_third_are_stable_with_one_unknown_group():
    rows = tuple(_stock(i, label=label) for i, label in enumerate((
        "bank", "bank", Q.UNKNOWN, "bank", "power", Q.UNKNOWN, "other", "power",
    ), 1))
    ref = Q.day(rows)[0]["income"]
    assert symbols(ref) == list(range(1, 9))
    result = policy.day(rows, ref)
    assert tuple(result) == policy.ARMS == ("inc_round", "steady")
    assert symbols(result["inc_round"]) == [1, 3, 5, 7, 2, 6, 8, 4]
    assert symbols(result["steady"]) == list(range(1, 9))
    assert result == policy.day(rows)
    assert {replace(p, source="income") for p in result["inc_round"]} == set(ref)
    assert all(p.source == k and p.score is None for k, q in result.items() for p in q)


def test_missing_income_is_not_an_exclusion_and_does_not_affect_steady():
    rows = tuple(_stock(i) for i in range(1, 21))
    paid = tuple(_stock(i, payout=Fraction(i, 100)) for i in range(1, 21))
    first, second = (policy.day(x) for x in (rows, paid))
    assert symbols(first["inc_round"]) == list(range(1, 17))
    assert symbols(second["inc_round"]) == list(range(20, 4, -1))
    assert first["steady"] == second["steady"]
    assert policy.day((), ()) == dict(inc_round=(), steady=())


def test_both_cut_before_positive_gate_and_retain_positive_when_z_rounds_to_zero():
    # Lagged return binds for every stock. All 18 have equal scores in both routes.
    rows = tuple(
        _stock(i, prior="-.4", now={1: "0", 3: "-.10", 5: "1e-12"}.get(i, ".15"),
               label="bank" if i <= 3 else "power")
        for i in range(1, 19)
    )
    assert rows[4].z == 0
    arms = policy.day(rows)
    for choices in arms.values():
        assert symbols(choices) == [2, *range(4, 17)]
    # Round numbers start after the gate. The failed first bank cannot consume round one.
    rows = (rows[0], rows[1]._replace(industry="power"), rows[2]._replace(
        momentum_60=D(".15"), z=D(1),
    ), *rows[3:])
    assert symbols(policy.day(rows)["inc_round"])[:3] == [2, 3, 4]


@pytest.mark.parametrize(("now", "prior", "jump", "expected"), (
    (".26", ".4", ".05", Fraction(1, 5)),
    (".26", ".05", ".05", Fraction(1, 20)),
    (".10", ".4", ".10", Fraction(0)),
    (".05", ".6", ".1", Fraction(-1, 22)),
    (".05", ".6", "-.01", Fraction(1, 20)),
    ("-.9999999999", "0", "0", Fraction(-9999999999, 10000000000)),
))
def test_exact_jump_adjustment_caps_strength_without_a_second_positive_gate(
    now, prior, jump, expected,
):
    stock = _stock(1, now=now, prior=prior)._replace(max_gain=D(jump))
    with localcontext(prec=4):
        assert policy._trend(stock) == expected


def test_jump_does_not_become_low_max_screen_or_tie_under_decimal_rounding():
    # Rounding to four significant digits would collapse rows two and three.
    rows = (
        _stock(1, now=".11", prior=".2")._replace(max_gain=D(".10")),
        _stock(2, now=".12", prior=".2")._replace(max_gain=D(".02")),
        _stock(3, now=".1200000001", prior=".2")._replace(max_gain=D(".02")),
        _stock(4, now=".60", prior=".005")._replace(max_gain=D(".01")),
    )
    with localcontext(prec=4):
        assert symbols(policy.day(rows)["steady"]) == [3, 2, 1, 4]


def test_exclusions_follow_original_eligibility():
    rows = (
        _stock(1, liquid=False), _stock(2, prior=None), _stock(3, now=None),
        _stock(4)._replace(max_gain=None), _stock(5)._replace(momentum_20=None),
        _stock(6)._replace(volatility=D()), _stock(7),
    )
    for picks in policy.day(rows, Q.day(rows)[0]["income"]).values():
        assert symbols(picks) == [7]
    with pytest.raises(ValueError):
        policy.day(rows[::-1])
    with pytest.raises(ValueError):
        policy.day((_stock(1)._replace(symbol="688001.SH"),))


@pytest.mark.parametrize("key", ("momentum_60", "lagged_60", "momentum_20", "max_gain"))
@pytest.mark.parametrize("value", (D(-1), D("-1.01"), D("NaN"), D("Infinity"), 0.01))
def test_ineligible_numeric_evidence_cannot_enter_the_scores(key, value):
    with pytest.raises(ValueError):
        policy.day((_stock(1)._replace(**{key: value}),))


def test_supplied_control_must_match_all_fields_and_order():
    stocks = tuple(_stock(i) for i in range(1, 5))
    control = Q.day(stocks)[0]["income"]
    for bad in (control[::-1], control[1:], control*2, list(control), (None,)):
        with pytest.raises(ValueError, match="income"):
            policy.day(stocks, bad)
    for change in (
        dict(industry="alt"), dict(z=D("-1")), dict(source="steady"),
        dict(symbol="600000.SH"), dict(score=Fraction(0)), dict(z=D("sNaN")),
    ):
        with pytest.raises(ValueError, match="income"):
            policy.day(stocks, (replace(control[0], **change), *control[1:]))


def test_independent_pairwise_ordinal_reference_across_missing_and_tied_panels():
    rng = Random(718)
    for n in (0, 1, 15, 16, 17, 38, 61):
        for _ in range(6):
            ids = list(range(1, n+1))
            rng.shuffle(ids)
            rows = tuple(
                _stock(i, ordinal=j, now=D(rng.randrange(-2, 12))/100,
                       prior=D(rng.randrange(-2, 12))/100, liquid=rng.randrange(8) != 0,
                       payout=rng.choice((None, Fraction(1, 3), Fraction(1, 2))),
                       label=rng.choice(("a", "b", "c", Q.UNKNOWN)))._replace(
                    max_gain=D(rng.randrange(5))/100, volatility=D(rng.randrange(1, 5))/100,
                    liquidity=D(rng.randrange(1, 6)),
                ) for j, i in enumerate(ids, 1)
            )
            ref = Q.day(rows)[0]["income"]
            arms = policy.day(rows, ref)
            by_group = {}
            for p in ref:
                by_group.setdefault(p.industry, []).append(p)
            ordered = [
                p for i in range(len(ref)) for p in ref if by_group[p.industry].index(p) == i
            ]
            assert arms["inc_round"] == tuple(replace(p, source="inc_round") for p in ordered)

            def factors(stock):
                now = Fraction(stock.momentum_60)
                removed = (1+now)/(1+max(Fraction(stock.max_gain), 0))-1
                return stock.volatility, -stock.liquidity, -min(stock.lagged_60, removed)

            pool = [p for p in rows if p.liquid]

            def score(p, peers=pool):
                rank = sum(
                    (left > right)*2+(left == right)
                    for q in peers for left, right in zip(factors(p), factors(q), strict=True)
                )
                return rank, p.symbol

            raw = sorted(pool, key=score)[:16]
            assert [p.symbol for p in arms["steady"]] == [
                p.symbol for p in raw if p.momentum_60 > 0
            ]
