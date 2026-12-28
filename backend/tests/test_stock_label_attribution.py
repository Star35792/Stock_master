from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from app.backtest import TargetWeightSignal
from scripts.research import attribute_stock_label_changes as trial

DAYS = [date(2024, 1, 1) + timedelta(days=i) for i in range(3)]


def path(budget, offset):
    signals = []
    previous = set()
    for day, total, first in zip(DAYS, (1, budget, 1), (0, offset, 2), strict=True):
        chosen = {str(i) for i in range(first, first+20)}
        for symbol in sorted(chosen | previous):
            weight = D(total)/20 if symbol in chosen else D(0)
            signals.append(TargetWeightSignal(day, symbol, weight))
        previous = chosen
    return trial.SelectionPath(signals=signals)


def test_only_positive_weights_cross_and_exits_follow_source_names():
    a, d = path(1, 0), path("0.30", 5)
    crossed, changes = trial.cross({trial.CLOSE: a, trial.OPEN: d})
    assert changes == [dict(day=DAYS[1], budget=[1, D(".3")], replacements=5)]
    assert crossed[trial.CLOSE] is a and crossed[trial.OPEN] is d
    assert crossed["names_only"].signals == path(1, 5).signals
    assert crossed["budget_only"].signals == path(".3", 0).signals
    assert d.signals == path(".3", 5).signals


def test_exits_are_not_extra_slots_and_duplicate_targets_fail():
    a = path(1, 1)
    trial.schedule(a)
    a.signals.append(a.signals[-1])
    with pytest.raises(ValueError, match="duplicate"):
        trial.schedule(a)
    with pytest.raises(ValueError, match="budget"):
        trial.schedule(path(".35", 1))
    b = path(1, 0)
    b.signals = [s for s in b.signals if s.signal_date != DAYS[0]]
    with pytest.raises(ValueError, match="rebalance dates"):
        trial.cross({trial.CLOSE: path(1, 0), trial.OPEN: b})


def account(first, end):
    return dict(total=D(end)/100-1, periods=[
        dict(start=d, end=d, end_equity=D(x)) for d, x in zip(DAYS[:2], (first, end), strict=True)
    ])


def test_decompose_exact_net_interaction_and_uses_initial_cash_in_each_window():
    reports = dict(zip(trial.ARMS, (
        account(100, 110), account(121, 117), account(98, 105), account(97, 108),
    ), strict=True))
    result = trial.decompose(reports, D(100))
    assert result["names"] == D(".07") and result["budget"] == D("-.05")
    assert result["interaction"] == D("-.04") and result["total"] == D("-.02")
    assert result["names_at_open_budget"] == D(".03")
    assert result["budget_at_open_names"] == D("-.09")
    assert [w["total"] for w in result["windows"]] == [D("-.03"), D(".01")]
    reports[trial.CLOSE]["total"] = D(".12")
    with pytest.raises(ValueError, match="reconciliation"):
        trial.decompose(reports, D(100))
    reports[trial.OPEN]["periods"][1]["end"] = DAYS[2]
    with pytest.raises(ValueError, match="misaligned"):
        trial.decompose(reports, D(100))


def test_any_missing_account_blocks_all_effects():
    reports = {k: account(100, 110) for k in trial.ARMS}
    reports["budget_only"] = dict(blocked="no fills")
    assert trial.decompose(reports, D(100)) == dict(blocked={"budget_only": "no fills"})
    with pytest.raises(ValueError, match="four accounts"):
        trial.decompose({trial.CLOSE: account(100, 110)}, D(100))
