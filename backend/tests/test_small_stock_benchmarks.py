from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from scripts.research import audit_small_stock_benchmarks as bench


def test_index_includes_its_first_closing_peak_and_keeps_cash_static():
    sequence = [D(100), D(120), D(90), D(130)]
    assert bench.passive(sequence) == dict(total=D("0.30"), drawdown=D("-0.25"))
    half = bench.passive(sequence, D("0.5"))
    assert half == dict(total=D("0.15"), drawdown=D(95)/110-1)
    assert bench.passive(sequence, D()) == dict(total=0, drawdown=0)
    for invalid in ([], [D(100)], [D(1), D(0)], [D("NaN"), D(1)]):
        with pytest.raises(ValueError):
            bench.passive(invalid)


def test_blocked_accounts_are_not_zero_and_no_fake_excess():
    blocked = {"blocked": "no fills"}
    assert bench.comparisons([blocked], {}) == dict(comparable=0, excluded=1)
    r = bench.comparisons(
        [blocked, {"total": "0.10", "drawdown": "-0.05"}],
        {"gross": {"total": D("0.02"), "drawdown": D("-0.20")}},
    )
    assert r["comparable"] == r["excluded"] == 1
    delta = r["comparisons"]["gross"]
    assert delta["median_delta"] == D("0.08") and delta["both"] == 1
    assert delta["median_drawdown_delta"] == D("0.15")


def test_comparison_retains_cash_prefix_and_excludes_extra_twenty_day_shift():
    grid = [date(2025, 1, 1)+timedelta(days=i) for i in range(22)]
    levels = {d: D(100+i) for i, d in enumerate(grid)}
    original = dict(start=str(grid[0]), end=str(grid[-1]), sessions=len(grid))
    phases = [
        dict(
            offset=i, first=str(d),
            accounts={"a": {"base": dict(total="0.99" if i == 20 else "0.21", drawdown="0")}},
        )
        for i, d in enumerate(grid[:21])
    ]
    result = bench.segment(levels, levels, grid, original, phases)
    assert result["groups"]["a"]["comparable"] == 20
    assert result["groups"]["a"]["comparisons"]["gross"]["higher"] == 0
    assert result["controls"]["price"]["total"] == D("0.21")
    phases[1]["first"] = str(grid[2])
    with pytest.raises(ValueError):
        bench.segment(levels, levels, grid, original, phases)


def test_unrecognized_files_stop_before_opening_market():
    with pytest.raises(ValueError, match="unrecognized"):
        bench.run(b"{}", b"{}")
