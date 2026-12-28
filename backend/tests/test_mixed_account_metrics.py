"""Portfolio metrics from synthetic closes, including independent moment calculations."""

import json
from datetime import date, datetime, timedelta
from decimal import Decimal as D, localcontext
from math import prod
from statistics import mean, pstdev

import pytest

from scripts.research import (
    measure_main_board_risk as stock,
    mixed_account_metrics as metrics,
)

FIRST = date(2019, 1, 1)
CASH = D(50000)


def dates(n, first=FIRST):
    return [first + timedelta(days=i) for i in range(n)]


def path(values):
    levels = list(map(D, values))
    return metrics.summarize(dates(len(values)), levels, [D()]*len(values), initial=levels[0])


def close(left, right, tolerance=D("1e-22")):
    assert abs(left-right) <= tolerance * max(1, abs(right))


def test_cash_waiting_first_zero_and_unrealized_receivables_stay_in_equity():
    days = dates(5)
    levels = list(map(D, (50000, 50000, 55000, 49500, 49500)))
    held = list(map(D, (0, 0, 27500, 49500, 0)))
    item = metrics.summarize(days, levels, held)
    assert item["observations"] == 5 and item["calendar_days"] == 4
    assert item["total"] == D("-.01") and item["final"] == D(49500)
    assert item["drawdown"] == D("-.10")
    assert item["peak_date"] == str(days[2]) and item["trough_date"] == str(days[3])
    assert item["recovery_date"] is None
    assert item["longest_underwater_days"] == item["ongoing_underwater_days"] == 2
    assert item["exposure"] == D(".3") and item["flat_days"] == 3
    assert item["worst_day"] == D("-.1") and item["worst_day_date"] == str(days[3])
    assert item["annual_vol"] == (D(".02")*252/5).sqrt()
    assert item["downside_vol"] == (D(".01")*252/5).sqrt()
    assert item["sharpe"] == item["sortino"] == D()
    assert item["sharpe_2pct"] == D("-.02")/item["annual_vol"]
    assert item["calmar"] == item["cagr"]/D(".1") < 0
    encoded = json.dumps(item, default=str, allow_nan=False)
    assert json.loads(encoded)["peak_date"] == "2019-01-03"


def test_no_loss_has_no_sortino_or_calmar_and_worst_day_is_observed():
    item = path((100, 105, 126))
    assert item["drawdown"] == item["downside_vol"] == 0
    assert item["worst_day"] == D(".05") and item["worst_day_date"] == "2019-01-02"
    assert item["peak_date"] is item["trough_date"] is item["recovery_date"] is None
    assert item["sortino"] is item["calmar"] is None
    assert item["sharpe"] > item["sharpe_2pct"] > 0


def test_cash_only_and_empty_intervals_are_not_fabricated():
    one = path([50000])
    assert one["cagr"] is one["worst_day"] is one["worst_day_date"] is None
    assert one["excluded_edge_months"] == 1 and one["monthly_win_rate"] is None
    assert one["observations"] == one["flat_days"] == 1 and one["calendar_days"] == 0
    flat = path([50000]*100)
    assert flat["sharpe"] is flat["sharpe_2pct"] is flat["sortino"] is flat["calmar"] is None
    assert flat["cagr"] == flat["exposure"] == flat["annual_vol"] == 0
    assert flat["flat_days"] == 100 and flat["full_months"] == 2
    assert flat["monthly_win_rate"] == flat["winning_months"] == 0
    assert flat["longest_underwater_days"] == flat["ongoing_underwater_days"] == 0


def test_repeated_high_first_deepest_low_and_longer_unrepaired_tail():
    item = path((10, 10, 5, 5, 10, 9, 9, 9, 9))
    assert item["drawdown"] == D("-.5")
    assert item["peak_date"] == "2019-01-02" and item["trough_date"] == "2019-01-03"
    assert item["recovery_date"] == "2019-01-05"
    assert item["longest_underwater_days"] == item["ongoing_underwater_days"] == 4
    later = path((10, 10, 5, 5, 10, 9, 9, 9, 9, 20, 5, 10))
    assert later["drawdown"] == D("-.75") and later["recovery_date"] is None
    assert later["peak_date"] == "2019-01-10" and later["trough_date"] == "2019-01-11"
    assert later["longest_underwater_days"] == 4 and later["ongoing_underwater_days"] == 2


def test_monthly_rate_excludes_both_edges_and_years_chain_over_new_year():
    days = dates(98, date(2022, 11, 28))
    levels = [D({11: 100, 12: 120, 1: 120, 2: 90, 3: 99}[d.month]) for d in days]
    item = metrics.summarize(days, levels, [D()]*len(days), initial=D(100))
    assert item["full_months"] == 3 and item["excluded_edge_months"] == 2
    assert item["winning_months"] == 1 and item["monthly_win_rate"] == D(1)/3
    assert item["years"] == [
        dict(year=2022, start="2022-11-28", end="2022-12-31", sessions=34, total=D(".2")),
        dict(year=2023, start="2023-01-01", end="2023-03-05", sessions=64, total=D("-.175")),
    ]
    assert prod(1+y["total"] for y in item["years"]) == 1+item["total"]


def test_compound_growth_uses_exact_calendar_elapsed_including_leap_day():
    levels = [D(10000)]*1461+[D(14641)]
    record = metrics.summarize(dates(1462), levels, [D()]*1462, initial=D(10000))
    assert record["cagr"] == D(".1") and record["calendar_days"] == 1461
    assert record["years"][-1]["sessions"] == 1
    assert record["years"][-1]["total"] == D(".4641")


@pytest.mark.parametrize("n", [240, 2210])
def test_matches_original_stock_path_and_independent_decimal_moments(n):
    days = dates(n, date(2017, 11, 20))
    levels = [CASH + D((i*937) % 4000 - 3*i)/100 for i in range(n)]
    held = [D() if i % 4 == 0 else D(17000+i) for i in range(n)]
    item = metrics.summarize(days, levels, held)
    original = stock.sharpe.metrics(levels, stock.carry.month_ends(days))
    for key in ("total", "drawdown", "annual_vol", "sharpe", "sharpe_2pct"):
        close(item[key], original[key], D("1e-13"))
    underwater = stock.underwater(levels)
    for field, key in (("peak", "peak"), ("trough", "trough"), ("recovery", "recovered")):
        index = underwater[key]
        assert item[field+"_date"] == (str(days[index]) if index is not None else None)
    assert item["longest_underwater_days"] == underwater["longest"]
    assert item["ongoing_underwater_days"] == underwater["ongoing"]
    with localcontext(prec=50):
        returns = [D(), *((b-a)/a for a, b in zip(levels[:-1], levels[1:], strict=True))]
        vol = pstdev(returns)*D(252).sqrt()
        downside = (mean(min(D(), x)**2 for x in returns)*252).sqrt()
        close(item["annual_vol"], vol)
        close(item["sharpe"], mean(returns)*252/vol)
        close(item["sharpe_2pct"], (mean(returns)*252-D(".02"))/vol)
        close(item["sortino"], mean(returns)*252/downside)
        close(item["downside_vol"], downside)
        close(item["worst_day"], min(returns[1:]))
        close(item["exposure"], mean(v/x for v, x in zip(held, levels, strict=True)))
        close(item["cagr"], ((levels[-1]/CASH).ln()*D("365.25")/(n-1)).exp()-1)
        close(prod(1+s["total"] for s in item["years"]), levels[-1]/CASH)
    assert item["flat_days"] == len(range(0, n, 4))


@pytest.mark.parametrize("invalid", [
    None, 1, 1.0, True, "12", D("NaN"), D("sNaN"), D("Infinity"), D("-1"),
])
def test_reject_nondecimal_nonfinite_and_negative_money(invalid):
    with pytest.raises(ValueError):
        metrics.summarize(dates(1), [CASH], [D()], initial=invalid)
    with pytest.raises(ValueError):
        metrics.summarize(dates(2), [CASH, invalid], [D(), D()])
    with pytest.raises(ValueError):
        metrics.summarize(dates(1), [CASH], [invalid])


@pytest.mark.parametrize("days,equity,invested", [
    ([], [], []), (None, [CASH], [D()]), (dates(2), [CASH], [D()]),
    (dates(1), [CASH], []), (dates(1), [CASH+1], [D()]), (dates(1), [CASH], [D(1)]),
    (dates(2), [CASH, D()], [D(), D()]), (dates(2), [CASH, CASH], [D(), CASH+1]),
    (dates(2)[::-1], [CASH, CASH], [D(), D()]),
    ([FIRST]*2, [CASH, CASH], [D(), D()]),
    ([[FIRST]], [CASH], [D()]), ([datetime(2019, 1, 1)], [CASH], [D()]),
])
def test_reject_misaligned_or_invalid_accounts(days, equity, invested):
    with pytest.raises(ValueError):
        metrics.summarize(days, equity, invested)
