from datetime import date, timedelta
from decimal import Decimal as D
from math import prod
from statistics import mean
from types import SimpleNamespace

import pytest

from scripts.research import measure_main_board_risk as risk


@pytest.mark.parametrize("n", [239, 2209, 100])
def test_tail_uses_observed_intervals_and_fractional_boundary_not_initial_zero(n):
    series = [D(i-200)/10000 for i in range(n)]
    stats = risk.downside(series)
    target = D(n)/20
    tail = [x for i, x in enumerate(series) if i < target]
    loss = -sum(r * min(D(1), target-i) for i, r in enumerate(tail)) / target
    assert stats["es95"] == loss >= stats["var95"] == -tail[-1]
    deviation = (sum(min(D(), r)**2 for r in series)*252/(n+1)).sqrt()
    assert stats["downside_vol"] == deviation
    assert abs(stats["sortino"] - mean([D(), *series])*252/deviation) < D("1e-20")
    assert risk.downside([D()]*n)["sortino"] is None
    with pytest.raises(ValueError, match="short"):
        risk.downside(series[:19])


def test_longest_duration_is_distinct_from_depth_recovery_and_repeated_peaks():
    path = list(map(D, (10, 10, 5, 10, 9, 8, 10, 14, 11, 11, 12)))
    result = risk.underwater(path)
    assert result["maximum"] == D("0.5")
    assert result["peak"] == 1 and result["trough"] == 2 and result["recovered"] == 3
    assert result["longest"] == result["ongoing"] == 3
    assert result["share"] == D(6)/11
    assert risk.underwater(path[:-1]+[D(6)])["recovered"] is None
    steady = risk.underwater([D(9), D(9), D(10)])
    assert steady["peak"] is steady["trough"] is None and steady["longest"] == 0


def test_benchmark_regression_and_zero_return_denominators():
    series = [D("-0.1"), D("0.1"), D()]
    same = risk.relative(series, series)
    assert same["information"] is None and same["tracking"] == same["alpha"] == 0
    assert same["beta"] == same["correlation"] == 1
    target = risk.relative([2*v+D(".001") for v in series], series)
    assert target["beta"] == 2 and target["alpha"] == D(".252")
    flat = risk.relative(series, [D()]*3)
    assert flat["beta"] is flat["alpha"] is flat["correlation"] is None
    with pytest.raises(ValueError, match="clock"):
        risk.relative(series[:-1], series)
    sample = risk.frequencies([*series, D(".2")])
    assert sample["win"] == D(".5") and sample["active_win"] == D(2)/3
    assert sample["gain_loss"] == D("1.5")
    zero = risk.frequencies([D(), D()])
    assert zero["gain_loss"] is zero["active_win"] is None and zero["flat"] == 2


def test_partial_years_chain_and_monthly_excludes_both_stubs():
    days = [date(2022, 11, 15)+timedelta(days=i) for i in range(92)]
    levels = [risk.sharpe.CASH-D(i) for i in range(len(days))]
    result = risk.annual_sections(levels, days)
    assert len(result) == 2 and result[0]["sessions"] == 47
    assert abs(prod(1+r["total"] for r in result)-levels[-1]/levels[0]) < D("1e-22")
    assert result[-1]["total"] == levels[-1]/levels[46]-1
    source = dict(equity_sha256=risk.replay.digest(levels), **risk.attribution.describe(levels))
    item = risk.profile(days, levels, [D()]*91, source)
    assert item["month"]["negative"] == 2 and item["day"]["negative"] == 91
    assert item["worst20"] == levels[-1]/levels[-21]-1
    assert item["path"]["ongoing"] == 91
    assert item["calmar"] == item["cagr"]/item["path"]["maximum"]
    with pytest.raises(ValueError, match="unverified"):
        risk.profile(days, levels[:-1], [D()]*91, source)
    with pytest.raises(ValueError, match="drawdown"):
        risk.profile(days, levels, [D()]*91, source | {"total": D()})


def test_partial_account_is_never_treated_as_flat_cash():
    days = [date(2022, 11, 15)+timedelta(days=i) for i in range(100)]
    key = (20, 0, "trend", "base")
    item = dict(
        interval=20, offset=0, name="trend", mode="base", row_sha256="hash", blocked="unpriced",
    )
    reference = dict(calendar_sha256=risk.replay.digest(days), accounts=[item])
    totals = dict.fromkeys(days, D(1))
    table = risk.items(days, {key: SimpleNamespace(book=None)}, reference, totals)
    assert table["accounts"] == [dict(key=key, row_sha256="hash", stats={})]
    with pytest.raises(ValueError, match="duplicate"):
        risk.items(days, {key: SimpleNamespace(book=None), None: None},
                   reference | {"accounts": [item, item]}, totals)
