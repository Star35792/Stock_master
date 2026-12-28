from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as Row

import pytest

from scripts.research import replay_main_board as replay


class Clock:
    def __init__(self):
        self.days = []
        self.orders = []

    def apply(self, con, market, days, weights, guard):
        assert not guard
        self.days.extend(days)
        self.orders.extend(weights.items())


def test_cross_period_and_standalone_clocks_cover_all_phases_once():
    days = [date(2017, 11, 20) + timedelta(days=i) for i in range(2210)]
    tape = [(d, [("600001.SH", int(i % 2 == 1))]) for i, d in enumerate(days)]
    periods = [600, 600, 360, 410, 240]
    for source, blocks in ((tape, periods), (tape[-240:], [240])):
        times = [d for d, _ in source]
        plans = replay.prepare(source)
        states = {(n, i, "trend", "base"): Clock() for n in (20, 60) for i in range(n)}
        prior = 0
        for length in blocks:
            block = times[prior:prior+length]
            replay.advance(None, None, states, plans, times, block, prior)
            prior += length
        for (n, i, _, _), state in states.items():
            assert state.days == times
            assert [d for d, _ in state.orders] == times[i::n]
            assert [w for d, w in state.orders] == [plans[n][d]["trend"] for d in times[i::n]]
            if i < 20:
                assert state.orders[0] == states[20, i, "trend", "base"].orders[0]
        for n in (20, 60):
            actual = [d for i in range(n) for d, _ in states[n, i, "trend", "base"].orders]
            assert sorted(actual) == times
        with pytest.raises(ValueError, match="clock"):
            replay.advance(None, None, states, plans, times, times[1:], 0)


def test_first_batch_cannot_change_quantities_or_dates():
    first, second = date(2025, 1, 2), date(2025, 1, 3)
    orders = [Row(decision=first, quantity=100), Row(decision=second, quantity=200)]
    trades = [Row(signal_date=first, trade_date=second, quantity=100)]
    state = Row(book=Row(orders=orders, trades=trades))
    assert replay.first_batch(state, first) == (orders[:1], trades)
    assert replay.first_batch(state, second) == (orders[1:], [])


def test_report_compresses_only_checked_unaffected_settlements():
    class Account:
        def __init__(self, total):
            self.total = total

        def summary(self, days, grid, ends):
            return dict(adjustments=[], total=self.total)

    d = date(2025, 1, 2)
    states = {(20, 0, "trend", m): Account(D()) for m in replay.account.MODES}
    combined = replay.report(states, [d], {})
    assert combined["accounts"][2]["row"] == {"same_as": "base"}
    states[20, 0, "trend", "decline_floor"].total = D(1)
    with pytest.raises(ValueError, match="unchanged settlement"):
        replay.report(states, [d], {})
