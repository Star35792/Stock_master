"""Tests use one eligible cross-section or one account clock at a time."""

import json
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_UP, Decimal as D, localcontext
from types import SimpleNamespace

import pytest

from scripts.research.mixed_timing_policy import Decision, Signal, decide, observe

DAY = date(2026, 1, 12)
FULL = Signal(DAY, 4, 2, 2, 4, 2, 2)
EMPTY = Signal(DAY, 0, 0, 0, 0, 0, 0)


def stock(symbol, fast, slow, prior, liquid=True):
    return SimpleNamespace(
        symbol=symbol, liquid=liquid, momentum_20=fast, momentum_60=slow, lagged_60=prior,
    )


def check(signal, *, mode="breadth", elapsed=0, interval=60, previous=None):
    return decide(
        signal, mode=mode, elapsed=elapsed, interval=interval, previous=previous,
    )


def width(n, up, other=0):
    return Signal(DAY, n, up, other, 0, 0, 0)


def test_same_day_intersections_and_signs_are_order_independent():
    rows = [
        stock("A", D("0"), D(".1"), D("-1")),
        stock("B", D("-.2"), D("0"), D(".2")),
        stock("C", D(".1"), D(".01"), None),
        stock("D", None, D(".4"), None),
        stock("E", D(".2"), None, None),
        stock("F", D(".3"), D(".5"), D(".2"), False),
    ]
    s = observe(DAY, iter(rows))
    assert s == observe(DAY, reversed(rows)) == Signal(DAY, 3, 1, 2, 2, 1, 1)
    assert observe(DAY, ()) == EMPTY
    with pytest.raises(FrozenInstanceError):
        s.n = 1


@pytest.mark.parametrize("bad", [1, True, 0.1, "1", D("NaN"), D("-Infinity")])
def test_reject_invalid_return_types_and_values(bad):
    with pytest.raises(ValueError):
        observe(DAY, [stock("A", D(1), bad, None)])


def test_malformed_or_duplicate_stock_and_impossible_counts():
    x = stock("A", D(1), D(0), None)
    with pytest.raises(ValueError):
        observe(DAY, [x, x])
    with pytest.raises(ValueError):
        observe(DAY, [stock("A", D(0), None, D(1))])
    with pytest.raises(ValueError):
        observe(DAY, [stock("A", D(0), D(0), D(1), liquid=1)])
    with pytest.raises(ValueError):
        observe(datetime(2026, 1, 12), [])
    for kw in (dict(n=-1), dict(n=True), dict(up20=5), dict(paired=5), dict(prior_up=5),
               dict(current_up=3), dict(current_up=1)):
        with pytest.raises(ValueError):
            replace(FULL, **kw)


@pytest.mark.parametrize("mode", ["base", "turn", "breadth"])
def test_no_pre_start_positions_or_state_leakage(mode):
    waiting = check(EMPTY, mode=mode, elapsed=-1)
    assert waiting == Decision(False, None, "waiting", None, None)
    original = check(FULL, mode=mode)
    assert original == Decision(True, D(1), "scheduled", 1, 1)
    assert json.loads(json.dumps(asdict(original), default=str))["multiplier"] == "1"
    with pytest.raises(FrozenInstanceError):
        original.refresh = False
    for t in (-1, 0):
        with pytest.raises(ValueError):
            check(FULL, mode=mode, elapsed=t, previous=original)
    for previous in (
        None, waiting, replace(original, numerator=0), replace(original, denominator=0),
    ):
        with pytest.raises(ValueError):
            check(FULL, mode=mode, elapsed=1, previous=previous)


def test_only_needed_information_is_required_and_no_data_is_not_no_winners():
    full = check(FULL)
    with pytest.raises(ValueError, match="common"):
        check(EMPTY)
    with pytest.raises(ValueError, match="common"):
        check(EMPTY, elapsed=20, previous=full)
    assert not check(EMPTY, elapsed=19, previous=full).refresh
    assert check(EMPTY, mode="base") == full == check(EMPTY, mode="turn")
    assert not check(EMPTY, mode="base", elapsed=20, previous=full).refresh
    with pytest.raises(ValueError, match="paired"):
        check(width(2, 0), mode="turn", elapsed=40, previous=full)
    assert check(width(2, 0)).multiplier == 0


def test_double_weakness_uses_stronger_horizon_and_no_hard_floor():
    assert check(width(10, 4, 3)).multiplier == check(width(10, 3, 4)).multiplier == D(".8")
    assert check(width(10, 5)).multiplier == check(width(10, 1, 10)).multiplier == 1
    prior = check(width(100, 1))
    zero = check(width(10, 0), elapsed=20, previous=prior)
    assert zero == Decision(True, D(0), "zero", 0, 1)
    assert not check(width(10, 0), elapsed=40, previous=zero).refresh
    # Reaching the endpoints is special. Moving away by less than one seat is not.
    assert not check(width(100, 1), elapsed=40, previous=zero).refresh
    assert not check(width(100, 49), elapsed=40, previous=check(FULL)).refresh
    assert check(width(10, 1), elapsed=40, previous=zero).reason == "one_seat"
    partial = check(width(100, 49))
    assert check(FULL, elapsed=20, previous=partial).reason == "recovery"
    assert check(FULL, elapsed=60, previous=partial).reason == "scheduled"
    assert check(width(10, 1), interval=20, elapsed=20, previous=partial).multiplier == D(".2")


def test_exact_one_seat_comparison_in_both_directions_survives_decimal_rounding():
    # 11/24 minus 1/3 is exactly 1/8. The adjacent samples straddle the boundary.
    with localcontext(prec=4, rounding=ROUND_UP):
        low = check(width(6, 1))
        high = check(width(48, 11), elapsed=20, previous=low)
        assert low.multiplier == D("0.3333333333333333333333333333")
        assert high == Decision(True, D("0.4583333333333333333333333333"), "one_seat", 11, 24)
        back = check(width(6, 1), elapsed=40, previous=high)
        assert back == replace(low, reason="one_seat")
        almost = check(width(480, 109), elapsed=20, previous=low)
        assert almost == replace(low, refresh=False, reason="hold")
        assert check(width(480, 111), elapsed=20, previous=low).refresh


def test_turn_uses_paired_shares_and_strict_majority_not_change_in_count():
    # Five extra stocks have no lagged signal. The full panel majority is irrelevant.
    up = Signal(DAY, 9, 4, 3, 4, 2, 3)
    down = Signal(DAY, 9, 4, 7, 4, 3, 2)
    initial = check(up, mode="turn")
    for signal, expected in (
        (up, "turn_up"), (down, "turn_down"),
        (replace(up, prior_up=4), "hold"), (replace(down, prior_up=1), "hold"),
    ):
        r = check(signal, mode="turn", elapsed=20, previous=initial)
        assert r.reason == expected and r.refresh == (expected != "hold")
        assert r.multiplier == 1
        assert not check(signal, mode="turn", elapsed=19, previous=initial).refresh


@pytest.mark.parametrize("interval", [20, 60])
def test_early_refresh_preserves_original_clock_and_no_future_close_changes_prefix(interval):
    def replay(mode, series):
        last = None
        output = []
        for elapsed, signal in enumerate(series, -3):
            action = check(signal, mode=mode, elapsed=elapsed, previous=last, interval=interval)
            output.append(action)
            if action.refresh:
                last = action
        return output

    closes = [
        replace(FULL, day=DAY+timedelta(days=i), prior_up=3 if i == 23 else 2)
        for i in range(69)
    ]
    base = replay("base", closes)
    turn = replay("turn", closes)
    assert base[:24] == replay("base", closes[:24])
    assert turn[:24] == replay("turn", closes[:24])
    assert [i for i, d in enumerate(base, -3) if d.refresh] == list(range(0, 66, interval))
    if interval == 20:
        assert turn == base
    else:
        assert [i for i, d in enumerate(turn, -3) if d.refresh] == [0, 20, 60]


@pytest.mark.parametrize("bad", [dict(mode="other"), dict(elapsed=True), dict(interval=10)])
def test_reject_unregistered_modes_or_clocks(bad):
    with pytest.raises(ValueError):
        check(FULL, **bad)
