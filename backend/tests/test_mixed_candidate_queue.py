"""One-close shortlist tests, without prices, positions ledgers or future observations."""

from copy import deepcopy
from decimal import Decimal as D, localcontext
from fractions import Fraction
from types import SimpleNamespace

import pytest

from scripts.research import mixed_candidate_queue as q

CHIP, FUND = "512480.SH", "515220.SH"


def stock(i):
    return f"{i:06d}.SZ"


def etf(s=FUND, z="1", momentum=".1", industry="煤炭开采"):
    return SimpleNamespace(symbol=s, z=D(z), momentum=D(momentum), industry=industry)


def groups(**ranks):
    return {name: ranks.get(name, []) for name in q.STOCKS}


def symbols(queue):
    return [p.symbol for p in queue]


def test_empty_sources_are_cash_candidates_without_padding_or_sector_substitution():
    queues = q.queues([], groups(), {})
    assert tuple(queues) == q.NAMES == (
        "old", "low", "stable", "yield", "strength", "sector", "fund",
        "blend", "immediate", "scaled", "no_chip",
    )
    assert all(sequence == () for sequence in queues.values())


def test_stock_order_preserved_and_blend_requires_strictly_positive_known_z():
    rows = [
        [stock(1), "unknown", 1, None], [stock(2), "行业", 0, D("-0.5")],
        [stock(3), "行业", 1, "0E-8"], [stock(4), "行业", 1, ".25"],
        [stock(5), "行业", None, None], [stock(6), "行业", 1, D(7)],
    ]
    ranks = groups(
        old=[3, 5, 0, 1, 2, 4], low=[0, 2, 1, 4, 3], stable=[5], strength=[5, 3],
        **{"yield": [3, 1]},
    )
    originals = deepcopy((rows, ranks))
    out = q.queues(rows, ranks, {})
    assert (rows, ranks) == originals
    assert symbols(out["old"]) == [stock(i) for i in (4, 6, 1, 3)]
    assert symbols(out["low"]) == [stock(i) for i in (1, 3, 4)]
    assert out["low"][0].z is None and out["low"][0].industry == "unknown"
    assert symbols(out["yield"]) == [stock(4)] and out["yield"][0].score is None
    assert symbols(out["strength"]) == [stock(6), stock(4)]
    assert symbols(out["stable"]) == [stock(6)]
    assert out["blend"] == (q.Pick(stock(4), "行业", D(".25"), "low", Fraction(1, 5)),)
    assert out["no_chip"] == out["blend"]


def test_funds_filter_by_momentum_then_order_by_full_strength_and_code():
    funds = {
        FUND: etf(), CHIP: etf(CHIP, industry="半导体"),
        "512800.SH": etf("512800.SH", z="0", momentum=".0000000001"),
        "512880.SH": etf("512880.SH", z="-0.1", momentum="-1"),
        "512200.SH": etf("512200.SH", z="0", momentum="0"),
    }
    out = q.queues([], groups(), funds)
    assert symbols(out["fund"]) == [CHIP, FUND, "512800.SH"]
    assert all(p.source == "fund" for p in out["fund"])
    assert symbols(out["blend"]) == [CHIP, FUND]
    assert symbols(out["no_chip"]) == [FUND]
    assert q.queues([], groups(), dict(reversed(funds.items()))) == out


def test_same_stock_takes_best_source_without_summing_and_equal_scores_use_code():
    rows = [(stock(i), "行业", 1, str(z)) for i, z in enumerate([1, 2, 1], 1)]
    out = q.queues(
        rows, groups(low=[0, 1, 2], sector=[1, 2, 0]), {FUND: etf(z="2")},
    )
    blended = out["blend"]
    assert blended is out["immediate"] is out["scaled"]
    assert [(p.symbol, p.source, p.score) for p in blended] == [
        (stock(2), "sector", Fraction(2, 3)), (FUND, "fund", Fraction(2, 3)),
        (stock(1), "low", Fraction(1, 2)), (stock(3), "sector", Fraction(4, 9)),
    ]
    same = q.queues(rows, groups(low=[0, 1, 2], sector=[0, 1, 2]), {})
    assert all(p.source == "low" for p in same["blend"])
    assert len(same["blend"]) == 3


def test_exclude_chip_in_every_source_before_numbering_remaining_candidates():
    rows = [
        [stock(1), "半导体", 1, "7"], [stock(2), "行业", 1, "1"],
        [stock(3), "半导体设备", 1, "1"], [stock(4), "行业", 1, "1"],
    ]
    ranks = groups(low=[0, 1, 2], sector=[0, 3, 1])
    out = q.queues(rows, ranks, {CHIP: etf(CHIP, "9", industry="半导体"), FUND: etf()})
    before = {p.symbol: p.score for p in out["blend"]}
    assert before[CHIP] == Fraction(9, 10) and before[stock(1)] == Fraction(7, 8)
    assert before[stock(2)] == before[FUND] == Fraction(4, 9)
    assert before[stock(3)] == Fraction(2, 5)
    after = [(p.symbol, p.score) for p in out["no_chip"]]
    assert after == [
        (stock(2), Fraction(1, 2)), (stock(4), Fraction(1, 2)),
        (FUND, Fraction(1, 2)), (stock(3), Fraction(4, 9)),
    ]
    assert symbols(out["low"])[0] == stock(1) and symbols(out["fund"])[0] == CHIP


def test_tiny_differences_survive_decimal_context_and_fraction_sorting():
    funds = {CHIP: etf(CHIP, z="1.00000001", industry="半导体"), FUND: etf(z="1.00000003")}
    with localcontext() as ctx:
        ctx.prec = 2
        out = q.queues([[stock(1), "行业", 1, "1.00000002"]], groups(low=[0]), funds)
    assert symbols(out["fund"]) == [FUND, CHIP]
    assert symbols(out["blend"]) == [FUND, stock(1), CHIP]
    assert out["blend"][0].score == Fraction(100000003, 200000003)


def test_only_real_positions_in_first_sixteen_receive_stable_precedence():
    rows = [(stock(i), "行业", 1, "1") for i in range(1, 25)]
    queue = q.queues(rows, groups(low=list(range(24))), {})["blend"]
    held = {stock(1): 0, stock(16): 3, stock(2): 100, stock(17): 8000, FUND: 400}
    expected = [stock(2), stock(16), stock(1)] + [stock(i) for i in range(3, 16)]
    expected.extend(stock(i) for i in range(17, 25))
    for name in q.NAMES:
        actual = q.prioritize(name, queue, held)
        assert symbols(actual) == (symbols(queue) if name == "immediate" else expected)
    assert q.prioritize("blend", queue, {}) == queue
    assert symbols(queue) == [stock(i) for i in range(1, 25)]


def test_scaling_uses_raw_z_only_on_prescribed_variant():
    pick = q.Pick(stock(1), "unknown", D(".625"), "low", Fraction(1, 9))
    assert all(q.scale(name, pick) == 1 for name in q.NAMES if name != "scaled")
    assert q.scale("scaled", pick) == D(".625")
    assert q.scale("scaled", q.Pick(FUND, "行业", D(9), "fund")) == 1
    for value in (None, D(0), D("NaN"), D("-.01"), 0.5):
        with pytest.raises(ValueError, match="strength"):
            q.scale("scaled", q.Pick(stock(1), "行业", value, "low"))


@pytest.mark.parametrize("row", [
    ["688001.SH", "行业", 1, "1"], ["300001.SZ", "行业", 1, "1"],
    ["000001.sz", "行业", 1, "1"], [FUND, "行业", 1, "1"],
    [stock(1), " 行业", 1, "1"], [stock(1), "", 1, "1"],
    [stock(1), "行业", True, "1"], [stock(1), "行业", 2, "1"],
    [stock(1), "行业", 1, "-1"], [stock(1), "行业", 0, "1"],
    [stock(1), "行业", None, "1"], [stock(1), "行业", 1, 0.1],
    [stock(1), "行业", 1, D("NaN")], [stock(1), "行业", 1, "Infinity"],
    [stock(1), "行业", 1, "1_0"], [stock(1), "行业", 1, " 0.2"],
    [stock(1), "行业", 1],
])
def test_stock_shape_board_flag_and_sign(row):
    with pytest.raises(ValueError):
        q.queues([row], groups(old=[0]), {})


@pytest.mark.parametrize("ids", [[True], [-1], [1], [0, 0], [], "0"])
def test_reject_noncanonical_compact_indices(ids):
    with pytest.raises(ValueError):
        q.queues([[stock(1), "行业", 1, "1"]], groups(old=ids), {})


def test_reject_duplicate_stock_unexpected_group_and_overlong_lists():
    rows = [(stock(i), "行业", 1, "1") for i in range(1, 26)]
    with pytest.raises(ValueError):
        q.queues([rows[0], rows[0]], groups(old=[0, 1]), {})
    with pytest.raises(ValueError):
        q.queues([], {**groups(), "fund": []}, {})
    with pytest.raises(ValueError):
        q.queues([], {}, {})
    with pytest.raises(ValueError):
        q.queues(rows[:17], groups(old=list(range(17))), {})
    with pytest.raises(ValueError):
        q.queues(rows, groups(low=list(range(25))), {})


@pytest.mark.parametrize("symbol,item", [
    (FUND, etf(CHIP)), (stock(1), etf(stock(1))), (FUND, etf(momentum="-1")),
    (FUND, etf(z="NaN")), (FUND, etf(momentum="Infinity")), (FUND, etf(industry=" ")),
    (FUND, SimpleNamespace(symbol=FUND)), (FUND, etf(z="-1", momentum="0")),
])
def test_fund_identity_and_observation_must_agree(symbol, item):
    with pytest.raises(ValueError):
        q.queues([], groups(), {symbol: item})


def test_unknown_variants_or_invalid_actual_quantities_are_not_retention_instructions():
    item = q.Pick(stock(1), "行业", D(".1"), "low")
    with pytest.raises(ValueError):
        q.scale("sized", item)
    with pytest.raises(ValueError):
        q.prioritize("sized", (item,), {})
    with pytest.raises(ValueError):
        q.prioritize("blend", (item, item), {})
    for quantity in (-1, True, 0.5, D(10)):
        with pytest.raises(ValueError):
            q.prioritize("low", (item,), {stock(1): quantity})
