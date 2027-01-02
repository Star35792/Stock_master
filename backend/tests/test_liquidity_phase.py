"""A phase gap must reconcile with both terminal medians and the actual calendar."""

from decimal import Decimal as D
from statistics import median
from types import SimpleNamespace

import pytest

from scripts.research import liquidity_phase as phase


def test_hold_median_members_fixed_even_if_their_returns_cross():
    ids = phase.run.OFFSETS
    changes = {i: {"a": D(i), "b": D(-i * 2)} for i in ids}
    for i in (0, 45):
        changes[i]["a"] += 100
    final = {i: phase.INITIAL + sum(v.values()) for i, v in changes.items()}
    groups = phase.centers(final)
    result = SimpleNamespace(
        groups=groups, changes=changes, final=final, dates=["a", "b"], weight=phase.weights(groups)
    )
    _, a, b = phase.calendar_rows(result)
    assert groups[0] == (15, 45)
    assert a[5] == D(80)
    assert a[5] != median(changes[i]["a"] for i in ids if i % 5 == 0)
    assert a[3] + b[3] == sum(final[i] * w for i, w in phase.weights(groups).items())
    assert b[4] == (a[3] + b[3]) * 100 / phase.INITIAL
    changes[15]["b"] += 1
    with pytest.raises(ValueError, match="bridge"):
        list(phase.calendar_rows(result))


def test_no_silent_offset_drop():
    with pytest.raises(ValueError, match="grid"):
        phase.centers({i: D(0) for i in phase.run.OFFSETS[1:]})


def test_sale_costs_belong_to_sale_day_across_month_end():
    steps = phase.portions([D("35.20"), D("-3")], D("7"), D("2"), D("3"), D("1.10"))
    assert steps == [D("33.20"), D("-3"), D("2.90")]
    nav = [("01-30", "50033.2"), ("01-31", "50030.2"), ("02-01", "50033.10")]
    phase.check_days(nav, dict(zip([d for d, _ in nav], steps, strict=True)))
    with pytest.raises(ValueError, match="unbalanced day"):
        phase.check_days(nav, {"01-30": D("33.20"), "01-31": D("-.10"), "02-01": D()})
