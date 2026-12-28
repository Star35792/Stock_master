from datetime import date
from decimal import Decimal as D
from itertools import product
from types import SimpleNamespace as Row

import pytest

from scripts.research import audit_main_board_liquidity as audit

rank = audit.ranks
DAY = date(2024, 11, 13)


def positions(amounts):
    # Independent pair counting also handles equal values and zero-based ranks.
    return {
        key: sum((v > w)*2 + (v == w) for name, w in amounts.items() if name != key)
        for key, v in amounts.items()
    }


def order(q, risk):
    scores = positions(q)
    return sorted(q, key=lambda s: (risk[s]-scores[s], s))


@pytest.mark.parametrize("vol", [(2, 2, 2), (2, 1, 1), (4, 1, 2)])
def test_exact_against_all_simultaneous_shifts_including_ties_and_positive_boundary(vol):
    risk = positions(dict(zip("abc", vol, strict=True)))
    for x in product(range(1, 5), repeat=3):
        amounts = dict(zip("abc", x, strict=True))
        band = order(amounts, risk)[:2]
        for radius in (0, 1, 2):
            different_names, inversion = False, False
            span = [range(max(1, v-radius), v+radius+1) for v in x]
            for scenario in product(*span):
                changed = order(dict(zip("abc", scenario, strict=True)), risk)
                different_names |= set(band) != set(changed[:2])
                inversion |= changed.index(band[0]) > changed.index(band[1])
            result = audit.certify(amounts, risk, band, radius)
            assert bool(result["membership"]) == different_names
            assert bool(result["order"]) == inversion


def test_change_can_require_an_interior_grid_point():
    amounts = dict(a=4, b=3, c=5)
    risk = positions(dict(a=1, b=1, c=1))
    diff, adverse = audit.worst_pair(
        "a", "b", amounts, {"a": (2, 5), "b": (2, 4), "c": (1, 6)}, risk,
    )
    assert adverse == dict(a=2, b=4, c=3) and diff == -4


def test_fixed_point_limit_and_singleton_or_empty_band():
    assert audit.units(D("0.0000000001")) == 1
    assert audit.units(D("99999999999999.9999999999")) == audit.LIMIT
    for n in (D(), D("0.00000000001"), D(10**14), D("NaN"), 1.0):
        with pytest.raises(ValueError, match="off-grid"):
            audit.units(n)
    s = audit.certify({"a": audit.LIMIT}, {"a": 0}, ["a"], audit.SCALE)
    assert not s["membership"] and not s["order"]
    assert audit.certify({}, {}, (), 1) == s
    with pytest.raises(ValueError):
        audit.certify({"a": 0}, {"a": 0}, ["a"], 1)


def test_observer_cannot_change_ranking_or_see_ineligible_symbols():
    universe = Row(admits=lambda s, d: s != "c")
    data = [(s, D(1000), D(1), D(1), s != "d", "") for s in "abcd"]
    expected = rank.rank_day(DAY, universe, data)
    monitor = audit.Audit()

    def inspect(day, eligible, scores, members):
        assert list(eligible) == list(scores) == ["a", "b"] and members == ("a", "b")
        with pytest.raises(TypeError):
            eligible["a"] = (D(1), D(), None)
        with pytest.raises(TypeError):
            scores["b"] = 0
        monitor.observe(day, eligible, scores, members)

    assert rank.rank_day(DAY, universe, data, observe=inspect) == expected
    for r in audit.RADII:
        observed = audit.report(monitor.results[r])
        assert observed["totals"]["membership_stable"] == 1
        assert observed["totals"]["order_changed"] == 1
    with pytest.raises(ValueError, match="duplicate"):
        rank.rank_day(DAY, universe, data, observe=inspect)
