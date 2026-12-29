"""Fixed-point examples for trailing stock observations, with no performance labels."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D, Inexact, localcontext

import pytest

from scripts.research.stock_path_indicators import Distribution, Observation, indicators


def sample(n=120):
    start = date(2025, 1, 1)
    return [
        Observation(start + timedelta(days=i), D(10), D(15), D(150), D(2), D(1000))
        for i in range(n)
    ]


def test_contiguous_windows_are_independent_and_zero_is_not_missing():
    rows = sample()
    assert not any(indicators(rows[1:])["convergence_120"].values())
    assert None not in indicators(rows)["convergence_120"].values()
    assert indicators(rows[60:])["momentum_60"] is None
    assert indicators(rows[59:])["momentum_60"]["flat"] == 60
    assert indicators(rows[-20:])["max_daily_change_20"] is None
    assert indicators(rows[-21:])["max_daily_change_20"] == 0
    assert indicators(rows[-59:])["turnover_std_60"]["native_turnover"] is None
    assert indicators(rows[-60:])["turnover_std_60"]["native_turnover"] == 0
    zero = indicators([replace(x, turnover_pct=D(0)) for x in rows])
    assert zero["turnover_std_60"]["native_turnover"] == 0
    assert zero["convergence_120"]["native_turnover"] is None
    assert zero["gaps"] == {"zero_turnover_scale": [rows[-1].day]}


def test_relative_convergence_is_unit_invariant_and_has_a_known_value():
    rows = sample()
    rows[-1] = replace(rows[-1], close=D(22), amount=D(330))
    # Means are 22, 12.4, 11.2, 10.6, 10.2 and 10.1, in price units.
    means = list(map(D, ("22", "12.4", "11.2", "10.6", "10.2", "10.1")))
    cv = ((6 * sum(x*x for x in means) / sum(means)**2 - 1) * 6 / 5).sqrt()
    expected = (-(1 + cv).ln()).quantize(D("1e-12"))
    assert expected < 0
    reference = indicators(rows)
    assert reference["convergence_120"] == {
        "adjusted_close": expected, "volume": 0, "amount": expected,
        "native_turnover": 0, "turnover_proxy": 0,
    }
    scaled = [replace(x, close=x.close*17, amount=x.amount*17) for x in rows]
    with localcontext(prec=3) as ctx:
        ctx.traps[Inexact] = True
        assert indicators(scaled) == reference


@pytest.mark.parametrize("move", [1, -1])
def test_path_direction_and_information_discreteness_are_distinct(move):
    rows = sample(61)
    for i, row in enumerate(rows):
        rows[i] = replace(row, close=D(100+move*i))
    result = indicators(rows)
    m = result["momentum_60"]
    assert m["change_60"] == D("0.6") * move
    assert m["information_discreteness"] == -1
    assert m["flat"] == 0
    assert (m["up"], m["down"]) == ((60, 0) if move == 1 else (0, 60))
    assert result["max_daily_change_20"] == (D(move) / (100+move*40)).quantize(D("1e-12"))
    rows[-1] = replace(rows[-1], close=rows[0].close)
    assert indicators(rows)["momentum_60"]["information_discreteness"] == 0


def test_missing_or_incompatible_turnover_does_not_poison_prices_or_use_the_proxy():
    rows = sample()
    rows[-60] = replace(rows[-60], turnover_pct=None)
    result = indicators(rows)
    assert result["turnover_std_60"] == {"native_turnover": None, "turnover_proxy": 0}
    assert result["momentum_60"]["flat"] == 60
    assert result["gaps"] == {"missing_turnover_pct": [rows[-60].day]}
    rows[-60] = replace(rows[-60], turnover_pct=D("0"), matched_shares=None)
    result = indicators(rows)
    assert result["turnover_std_60"]["native_turnover"] == (D("0.02") / D(60).sqrt()).quantize(
        D("1e-12")
    )
    assert result["turnover_std_60"]["turnover_proxy"] is None
    assert result["convergence_120"]["native_turnover"] < 0
    for value in (D(-1), D("100.1"), D("NaN"), D("Inf"), 1.5):
        rows[-1] = replace(rows[-1], turnover_pct=value, matched_shares=D(10))
        result = indicators(rows)
        assert result["gaps"]["invalid_turnover_pct"] == [rows[-1].day]
        assert result["gaps"]["volume_above_matched_shares"] == [rows[-1].day]
        assert result["contiguous_sessions"]["adjusted_close"] == 120


@pytest.mark.parametrize(("kind", "fields", "after"), [
    ("cash_dividend", dict(cash=D(1)), "9"),
    ("bonus_share", dict(bonus=D(1)), "5"),
    ("transfer_share", dict(transfer=D(1)), "5"),
    ("rights_issue", dict(rights=D(1), price=D(2)), "6"),
    ("mixed", dict(cash=D(2), bonus=D(1)), "4"),
])
def test_one_ex_date_is_economically_flat(kind, fields, after):
    rows = sample()
    event = Distribution(kind, **fields, source="s")
    rows[-1] = replace(rows[-1], close=D(after), distributions=(event,))
    result = indicators(rows)
    assert result["momentum_60"]["flat"] == 60
    assert result["convergence_120"]["adjusted_close"] == 0
    assert not result["gaps"]


@pytest.mark.parametrize("event", [
    Distribution("cash_dividend", cash=D(1), source=" "),
    Distribution("cash_dividend", cash=D(1), bonus=D("0.1"), source="s"),
    Distribution("cash_dividend", cash=D(1), record_date=date(2026, 1, 1), source="s"),
    Distribution("mixed", cash=D(1), source="s"),
    Distribution("bonus_share", transfer=D(1), source="s"),
    Distribution("cash_dividend", cash=D(10), source="s"),
    Distribution("rights_issue", rights=D("0.1"), source="s"),
    Distribution("split", split=D(2), source="s"),
    Distribution("transfer_share", transfer=D("NaN"), source="s"),
])
def test_ambiguous_or_invalid_action_blocks_crossing_only_that_boundary(event):
    rows = sample()
    rows[-1] = replace(rows[-1], close=D(9), distributions=(event,))
    result = indicators(rows)
    assert result["momentum_60"] is None
    assert result["gaps"] == {"ambiguous_distribution": [rows[-1].day]}
    assert result["contiguous_sessions"]["adjusted_close"] == 1
    assert result["convergence_120"]["volume"] == 0
    rows = sample()
    dividend = Distribution("cash_dividend", cash=D(1), source="s")
    rows[-61] = replace(rows[-61], distributions=(dividend, dividend))
    result = indicators(rows)
    assert result["momentum_60"]["flat"] == 60
    assert result["convergence_120"]["adjusted_close"] is None


@pytest.mark.parametrize("field", ["volume", "amount", "close"])
@pytest.mark.parametrize("bad", [None, D("NaN"), D(0), D(-1), 15.0])
def test_invalid_stock_bar_breaks_all_windows(field, bad):
    rows = sample()
    rows[-1] = replace(rows[-1], **{field: bad})
    result = indicators(rows)
    assert result["momentum_60"] is None
    assert set(result["turnover_std_60"].values()) == {None}
    assert set(result["contiguous_sessions"].values()) == {0}


def test_no_stitching_across_missing_days_or_duplicate_sessions():
    rows = sample()
    rows[-61] = Observation(rows[-61].day, blocked="suspended")
    result = indicators(rows)
    assert set(result["contiguous_sessions"].values()) == {60}
    assert result["momentum_60"] is None
    assert result["turnover_std_60"]["native_turnover"] == 0
    for invalid in ([], sample(121), rows[::-1], [rows[0], rows[0]]):
        with pytest.raises(ValueError):
            indicators(invalid)
