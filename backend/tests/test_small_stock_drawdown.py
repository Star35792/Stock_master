from datetime import date, timedelta
from decimal import Decimal as D
from hashlib import sha256
from types import SimpleNamespace as Row

import pytest

from app.backtest import TargetWeightSignal
from scripts.research import challenge_small_stock_drawdown as study

DAYS = [date(2024, 11, 4)+timedelta(days=i) for i in range(5)]
NAMES = [f"60001{i}.SH" for i in range(8)]


def test_archive_and_full_signal_hash_even_if_held_nothing():
    frozen = b'{"seed":94}'
    assert study.read_archive(frozen, sha256(frozen).hexdigest()) == {"seed": 94}
    with pytest.raises(ValueError, match="unrecognized"):
        study.read_archive(frozen+b" ", sha256(frozen).hexdigest())
    row = {"blocked": "no fills", "exposure": D(0)}
    expected = {**row, "exposure": "0", "signals_sha256": "target"}
    study.verify_anchor(row, expected, "target")
    with pytest.raises(ValueError, match="account changed"):
        study.verify_anchor(row, expected, "drift")
    with pytest.raises(ValueError, match="account changed"):
        study.verify_anchor({**row, "exposure": D("0.01")}, expected, "target")
    assert "total" not in study.reduced(row)


def test_guarded_and_fixed_profiles_never_modify_the_candidate_set():
    signals = [TargetWeightSignal(DAYS[0], s, D("0.0375")) for s in NAMES]
    extra = [TargetWeightSignal(DAYS[0], "920000.BJ", D("0.05"))]
    paths = {"original20": Row(signals=signals+extra), "retain8": Row(signals=signals)}
    groups, plans, exclusions = study.schedules(paths, [DAYS[0]])
    assert groups["original20"] == groups["retain8"] == signals
    assert exclusions["original20"]["excluded_targets"] == 1
    assert plans["original20"] == plans["retain8"] == plans["fixed30"]
    assert study.GUARDED["adaptive"] == "fixed100"
    for key, amount in study.WEIGHTS.items():
        assert list(plans[key][DAYS[0]]) == NAMES
        assert sum(plans[key][DAYS[0]].values()) == amount
    paths["retain8"].signals = signals[:-1]
    with pytest.raises(ValueError, match="incomplete"):
        study.schedules(paths, [DAYS[0]])


def test_remove_three_largest_daily_relative_growth_factors_only():
    def curve(values):
        return Row(equity_curve=[
            Row(trade_date=d, total_equity=D(v)) for d, v in zip(DAYS, values, strict=True)
        ])

    left = curve([50, 50, 50, 50, 50])
    right = curve([100, 200, 100, 200, 200])
    delta = study.compare_daily(left, right)
    assert delta == {"relative": 3, "without_best_three": D("-0.5")}
    assert study.compare_daily(left, None) is None
    assert study.compare_daily(None, right) is None
    right.equity_curve.pop()
    with pytest.raises(ValueError, match="calendar"):
        study.compare_daily(left, right)


def test_lot_constraints_and_costs_retained_in_reduced_evidence():
    raw = dict(
        costs=dict(friction=D("12.10"), commission=10, minimum_count=2),
        reasons={"rounded_zero": 15}, decisions_sha256="one", orders_sha256="two",
        exposure=D("0.22"), trades=2, pending=1, all_cash=False, flat_days=10,
    )
    result = study.reduced(raw)
    assert result["commission"] == 10 and result["minimum_count"] == 2
    assert result["friction"] == D("12.10") and result["reasons"]["rounded_zero"] == 15
    assert result["exposure"] == D("0.22") and result["flat_days"] == 10
    assert result["pending"] == 1 and not result["all_cash"]
