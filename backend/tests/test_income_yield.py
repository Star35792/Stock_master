"""Contract checks for the one-factor historical H comparison."""

from decimal import Decimal as D
from fractions import Fraction
from types import SimpleNamespace

import pytest

from scripts.research import income_yield as exp


def stock(dividend=None, *, trend=1):
    return SimpleNamespace(
        industry="a",
        liquidity=D(1),
        volatility=D(1),
        momentum_60=D(trend),
        yield_score=dividend,
        z=D("0.1"),
    )


def test_yield_changes_members_before_momentum_and_missing_yield_does_not_remove_a_name():
    pool = {f"{i:02d}": stock() for i in range(18)}
    pool["00"] = stock(trend=0)
    pool["16"] = stock(Fraction(1, 5))
    pool["17"] = stock(Fraction(1, 4))
    queues, watch = exp.shortlist(pool)
    assert [p.symbol for p in queues["N"]] == list(pool)[1:16]
    assert [p.symbol for p in queues["H"]] == ["17", "16", *list(pool)[1:14]]
    assert watch["15"] == ("a", 17, 17, 34, None)
    assert watch["16"] == ("a", 17, 17, 34, 2)
    assert all(p.source == "income" for q in queues.values() for p in q)


def test_only_same_date_sector_distinct_lots_and_both_rank_distances_within_limit_match():
    h = {"a": ("d", "i", 3, 5, 20, 1), "b": ("d", "i", 4, 7, 20, 3)}
    n = {
        "x": ("d", "i", 5, 5, 20, None),
        "y": ("d", "i", 10, 7, 20, None),
        "z": ("d", "other", 3, 5, 20, 1),
        "w": ("later", "i", 3, 5, 20, 1),
    }
    assert list(exp.matched(h, n)) == [("d", "a", "x")]
    assert not list(exp.matched(h, {**n, **h}))


def paired():
    return {
        (name, a, b, i): dict(
            total=v,
            cagr=v,
            drawdown=v - D(".3"),
            sharpe=v,
            turnover=D(1),
            stock_exposure=D(".65"),
            friction=D(2),
        )
        for name, v in (("H", D(".2")), ("N", D(".1")))
        for a, b in exp.LAYERS
        for i in exp.engine.pairs.OFFSETS
    }


def test_common_intersection_strict_deltas_and_worst_case():
    data = paired()
    assert exp.pair(data)["passed"]
    data["N", False, True, 3] = {"blocked": "test"}
    data["H", True, False, 6]["sharpe"] = None
    result = exp.pair(data)
    assert result["passed"] and set(result["valid"]) == set(range(0, 60, 3)) - {3, 6}
    data["H", True, True, 0]["drawdown"] = D("-.201")
    assert not exp.pair(data)["passed"]
    data["H", True, True, 0]["drawdown"] = D("-.2")
    assert exp.pair(data)["passed"] and 0 not in exp.pair(data)["joint"]
    data["N", False, False, 9]["sharpe"] = None
    assert not exp.pair(data)["passed"]


def test_paired_median_is_not_difference_of_medians_and_joint_crosses_layers():
    rows = paired()
    for i in range(0, 27, 3):
        rows["H", False, False, i]["total"] = D(".05")
    for i in range(27, 54, 3):
        rows["N", True, True, i]["total"] = D(".25")
        rows["N", False, False, i]["total"] = D(".35")
        rows["H", False, False, i]["total"] = D(".40")
    result = exp.pair(rows)
    layer = result["layers"][0]
    assert layer["delta"]["total"] == D(".05")
    assert layer["h"]["total"] - layer["n"]["total"] == D(".10")
    assert result["joint"] == [54, 57] and not result["passed"]


def test_no_live_market_fallback():
    with pytest.raises(ValueError, match="no snapshot"):
        next(exp.segment(None, None))
    with pytest.raises(ValueError, match="no snapshot"):
        exp.replay(None, None, None)
